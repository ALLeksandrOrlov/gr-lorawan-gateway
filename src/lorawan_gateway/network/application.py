"""Application telemetry over MQTT and explicit downlink queue requests."""

import base64
import binascii
import json
import math
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .config import hex_identifier

EVENT_TOPIC = re.compile(r"application/([^/]+)/device/([0-9a-fA-F]{16})/event/([^/]+)")


def decode_event(topic: str, payload: bytes) -> dict:
    """Decode one application event, keeping radio TX acknowledgements distinct."""
    match = EVENT_TOPIC.fullmatch(topic)
    if match is None or not isinstance(payload, bytes) or len(payload) > 1_048_576:
        raise ValueError("Invalid application event topic or payload size")
    try:
        body = json.loads(payload)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("Application event is not valid JSON") from exc
    if not isinstance(body, dict):
        raise ValueError("Application event must be a JSON object")
    event = {
        "event": match[3],
        "application_id": match[1],
        "dev_eui": match[2].lower(),
        "received_at": datetime.now(timezone.utc).isoformat(),
        "body": body,
    }
    device_info = body.get("deviceInfo", {})
    if not isinstance(device_info, dict):
        raise ValueError("Application event deviceInfo must be an object")
    profile_name = device_info.get("deviceProfileName", "")
    sensor_profile = not profile_name or str(profile_name).startswith("RU864-LoRaWAN104-")
    if match[3] == "up" and body.get("fPort") == 10 and sensor_profile:
        from ..sensors.codec import decode_telemetry

        data = body.get("data")
        if not isinstance(data, str):
            raise ValueError("Uplink event requires a base64 data string")
        try:
            decoded = decode_telemetry(base64.b64decode(data, validate=True))
        except (binascii.Error, ValueError) as exc:
            raise ValueError("Invalid sensor telemetry payload") from exc
        event["telemetry"] = decoded
        if decoded["applied_command_id"]:
            event["applied_command_id"] = decoded["applied_command_id"]
    return event


def enqueue_interval(
    client, dev_eui: str, command_id: int, interval_seconds: int, *, confirmed=False, queue_item_id=""
):
    """Submit once to the server; an API response confirms queueing, not delivery."""
    from chirpstack_api import api

    from ..sensors.codec import COMMAND_PORT, encode_interval_command

    dev_eui = hex_identifier(dev_eui, 16, "DevEUI")
    payload = encode_interval_command(command_id, interval_seconds)
    response = client.call(
        "Device",
        "Enqueue",
        api.EnqueueDeviceQueueItemRequest(
            queue_item=api.DeviceQueueItem(
                id=queue_item_id,
                dev_eui=dev_eui,
                f_port=COMMAND_PORT,
                data=payload,
                confirmed=confirmed,
            ),
        ),
    )
    return {
        "event": "command_queued",
        "dev_eui": dev_eui,
        "command_id": command_id,
        "queue_item_id": response.id,
        "interval_seconds": interval_seconds,
        "delivery": "pending_device_application_receipt",
    }


def watch(
    application_id,
    output_path,
    *,
    host="127.0.0.1",
    port=1883,
    duration=None,
    ca_file=None,
    username=None,
    password=None,
    stop=None,
):
    """Journal MQTT application events until stopped; report a failed subscription.

    Credentials and TLS are optional for an existing remote broker. The bundled
    broker is restricted to localhost or an explicitly configured private VPN.
    """
    import paho.mqtt.client as mqtt

    if not isinstance(application_id, str) or re.fullmatch(r"[A-Za-z0-9_-]+", application_id) is None:
        raise ValueError("Application ID must be a single MQTT topic component")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("MQTT port must be between 1 and 65535")
    if duration is not None and (isinstance(duration, bool) or not math.isfinite(duration) or duration <= 0):
        raise ValueError("Watch duration must be finite and positive")
    stop = stop or threading.Event()
    subscribed, failures = threading.Event(), []
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    username = username or os.environ.get("LWG_MQTT_USERNAME")
    password = password if password is not None else os.environ.get("LWG_MQTT_PASSWORD")
    if username is not None:
        client.username_pw_set(username, password)
    if ca_file:
        client.tls_set(ca_certs=str(ca_file))

    def on_connect(peer, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            failures.append(f"MQTT connection rejected: {reason_code}")
            subscribed.set()
        else:
            peer.subscribe(f"application/{application_id}/device/+/event/+", qos=1)

    def on_subscribe(peer, userdata, mid, reason_codes, properties):
        if any(code.is_failure for code in reason_codes):
            failures.append("MQTT subscription rejected")
        subscribed.set()

    with path.open("a", encoding="utf-8", buffering=1) as journal:

        def on_message(peer, userdata, message):
            try:
                event = decode_event(message.topic, bytes(message.payload))
            except ValueError as exc:
                event = {"event": "invalid_application_event", "reason": str(exc), "topic": message.topic}
            line = json.dumps(event, ensure_ascii=False)
            journal.write(line + "\n")
            print(line, flush=True)

        client.on_connect, client.on_subscribe, client.on_message = on_connect, on_subscribe, on_message
        client.connect(host, port, keepalive=30)
        client.loop_start()
        try:
            if not subscribed.wait(10):
                raise TimeoutError("MQTT subscription was not acknowledged")
            if failures:
                raise ConnectionError(failures[0])
            ready = json.dumps({"event": "application_ready", "application_id": application_id})
            journal.write(ready + "\n")
            print(ready, flush=True)
            deadline = None if duration is None else time.monotonic() + duration
            while not stop.wait(0.2):
                if deadline is not None and time.monotonic() >= deadline:
                    break
        finally:
            client.disconnect()
            client.loop_stop()
