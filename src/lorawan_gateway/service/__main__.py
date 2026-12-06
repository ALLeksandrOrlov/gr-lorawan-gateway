"""Run the packet gateway; --help and --dry-run never open USB or import DSP."""

import argparse
import asyncio
import json
import math
import signal
import threading
import time
from dataclasses import asdict, replace
from pathlib import Path

from .config import load_config
from .worker import RadioWorker


def main(argv=None):
    parser = argparse.ArgumentParser(description="GNU Radio gateway connected to ChirpStack")
    parser.add_argument("--config", type=Path, default=Path("configs/gateway.toml"))
    parser.add_argument(
        "--duration", type=float, help="Stop after this many seconds; otherwise serve continuously"
    )
    parser.add_argument("--server", help="Override the packet server as host:port")
    parser.add_argument(
        "--record-iq", type=Path, help="Record raw HackRF ci8 samples and USB read observations"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Validate configuration without opening hardware"
    )
    args = parser.parse_args(argv)
    if args.duration is not None and (not math.isfinite(args.duration) or args.duration <= 0):
        parser.error("--duration must be a finite positive number")
    try:
        config = load_config(args.config)
        if args.record_iq:
            config = replace(config, iq_directory=args.record_iq)
        if args.server:
            host, port = args.server.rsplit(":", 1)
            config = replace(config, server_host=host, server_port=int(port))
        if args.dry_run:
            print(json.dumps(asdict(config), default=str, indent=2))
            return 0
        from ..forwarder import SemtechUDP
        from .runtime import GatewayService
        from .sdr import SDREncoder, SDRPort

        stopped = threading.Event()
        previous = {}
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous[signum] = signal.signal(signum, lambda *_: stopped.set())
        try:
            config.log.parent.mkdir(parents=True, exist_ok=True)
            with config.log.open("a", buffering=1) as journal:
                log_lock = threading.Lock()

                def emit(kind, **fields):
                    record = {"kind": kind, "host_time": time.monotonic(), **fields}
                    line = json.dumps(record, allow_nan=False)
                    with log_lock:
                        journal.write(line + "\n")
                        print(line, flush=True)

                async def serve():
                    with SemtechUDP(
                        (config.server_host, config.server_port), config.gateway_id, emit=emit
                    ) as peer:
                        async with RadioWorker(lambda: SDRPort(config, emit, stopped)) as worker:
                            # The reservation covers setup before the calibrated
                            # host activation target, which precedes RF start.
                            limits = replace(
                                config.limits, rx_to_tx=config.limits.rx_to_tx + max(0, config.tx_advance)
                            )
                            service = GatewayService(
                                worker.radio, peer, emit, limits, encoder=SDREncoder(config.sample_rate)
                            )
                            await service.run_async(worker, stopped, args.duration)

                asyncio.run(serve())
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
        return 0
    except (ValueError, RuntimeError, OSError) as exc:
        parser.exit(2, f"error: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
