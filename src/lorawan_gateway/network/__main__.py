"""Local network CLI; no command opens an SDR or a device USB port."""

import argparse
import json
import signal
import threading
from pathlib import Path

from .stack import DEFAULT_STATE_DIRECTORY, initialize, private_json, run_compose


def parser():
    root = argparse.ArgumentParser(description="ChirpStack server and sensor application")
    root.add_argument("--state-directory", type=Path, default=DEFAULT_STATE_DIRECTORY)
    root.add_argument("--endpoint", default="127.0.0.1:18080", help="ChirpStack gRPC host:port")
    root.add_argument("--api-ca", type=Path, help="Enable gRPC TLS with this CA certificate")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create private stack credentials once")
    commands.add_parser("up", help="Build and start the server containers")
    commands.add_parser("status", help="Show this stack's container status")
    commands.add_parser("stop", help="Stop this stack without deleting data")
    provision = commands.add_parser(
        "provision", help="Register gateway and devices without replacing sessions"
    )
    source = provision.add_mutually_exclusive_group(required=True)
    source.add_argument("--bench", action="store_true", help="Use the two public sensor identities")
    source.add_argument("--devices", type=Path, help="Private TOML device registrations")
    provision.add_argument("--gateway-id", default="a84041ffff000001")
    observe = commands.add_parser("watch", help="Read application events from MQTT")
    observe.add_argument("--application-id")
    observe.add_argument("--host", default="127.0.0.1")
    observe.add_argument("--port", type=int, default=1883)
    observe.add_argument("--mqtt-ca", type=Path)
    observe.add_argument("--duration", type=float)
    observe.add_argument("--output", type=Path, default=Path("results/network/application.jsonl"))
    downlink = commands.add_parser(
        "downlink", help="Queue a sensor period command and optionally await application receipt"
    )
    downlink.add_argument("--dev-eui", required=True)
    downlink.add_argument("--command-id", type=int, required=True)
    downlink.add_argument("--interval", type=int, required=True)
    downlink.add_argument("--confirmed", action="store_true")
    downlink.add_argument(
        "--wait", action="store_true", help="Wait for applied_command_id in sensor telemetry"
    )
    downlink.add_argument(
        "--attempts",
        type=int,
        default=1,
        help="Maximum queue items with the same command ID; requires --wait",
    )
    downlink.add_argument(
        "--receipt-timeout", type=float, default=120.0, help="Seconds to observe a receipt after each enqueue"
    )
    downlink.add_argument("--application-id")
    downlink.add_argument("--host", default="127.0.0.1", help="MQTT host for --wait")
    downlink.add_argument("--port", type=int, default=1883)
    downlink.add_argument("--mqtt-ca", type=Path)
    downlink.add_argument(
        "--output", type=Path, help="Delivery JSONL journal; defaults to the private command directory"
    )
    mode = commands.add_parser(
        "device-class", help="Select the matching server profile before a class experiment"
    )
    mode.add_argument("--dev-eui", required=True)
    mode.add_argument("--class", dest="device_class", choices=("A", "C"), required=True)
    return root


def main(argv=None):
    arguments = parser().parse_args(argv)
    state = arguments.state_directory
    if arguments.command == "downlink" and not arguments.wait and arguments.attempts != 1:
        raise ValueError("Multiple attempts require --wait and application-receipt observation")
    if arguments.command == "init":
        initialize(state)
        print(f"Stack credentials ready in {state}; existing credentials preserved.")
        return 0
    if arguments.command == "up":
        initialize(state)
        code = run_compose(["up", "-d"], state)
        if code:
            return code
        from .stack import wait_for_api

        wait_for_api(state, arguments.endpoint, ca_file=arguments.api_ca)
        print(json.dumps({"status": "ready", "endpoint": arguments.endpoint}))
        return 0
    if arguments.command in ("status", "stop"):
        return run_compose(["ps"] if arguments.command == "status" else ["stop"], state)
    if arguments.command == "watch":
        from .application import watch

        application_id = arguments.application_id
        if application_id is None:
            application_id = json.loads((state / "provisioned.json").read_text())["application_id"]
        # Python is PID 1 in the application container. Translate Docker's
        # SIGTERM into the watcher's normal disconnect and journal cleanup.
        stop = threading.Event()
        previous = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)}
        try:
            for number in previous:
                signal.signal(number, lambda *_: stop.set())
            watch(
                application_id,
                arguments.output,
                host=arguments.host,
                port=arguments.port,
                duration=arguments.duration,
                ca_file=arguments.mqtt_ca,
                stop=stop,
            )
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
        return 0

    from .provision import Provisioner, authenticated_client

    client = authenticated_client(state, arguments.endpoint, ca_file=arguments.api_ca)
    try:
        if arguments.command == "provision":
            from .config import load_registrations, public_bench_registrations

            registrations = (
                public_bench_registrations() if arguments.bench else load_registrations(arguments.devices)
            )
            result = Provisioner(client).provision(registrations, arguments.gateway_id)
            result["endpoint"] = arguments.endpoint
            private_json(state / "provisioned.json", result)
        elif arguments.command == "device-class":
            result = Provisioner(client).set_device_class(arguments.dev_eui, arguments.device_class)
        elif arguments.command == "downlink" and arguments.wait:
            from .delivery import deliver_interval

            application_id = arguments.application_id
            if application_id is None:
                application_id = json.loads((state / "provisioned.json").read_text())["application_id"]
            records = state / "commands"
            output = arguments.output or records / f"{arguments.dev_eui}-{arguments.command_id}.jsonl"
            result = deliver_interval(
                client,
                arguments.dev_eui,
                arguments.command_id,
                arguments.interval,
                application_id=application_id,
                attempts=arguments.attempts,
                receipt_timeout=arguments.receipt_timeout,
                confirmed=arguments.confirmed,
                host=arguments.host,
                port=arguments.port,
                ca_file=arguments.mqtt_ca,
                output_path=output,
                state_directory=records,
            )
        else:
            from .application import enqueue_interval

            result = enqueue_interval(
                client,
                arguments.dev_eui,
                arguments.command_id,
                arguments.interval,
                confirmed=arguments.confirmed,
            )
        print(json.dumps(result, indent=2))
        return 0 if result.get("status") != "unresolved" else 2
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
