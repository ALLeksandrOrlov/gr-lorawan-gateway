"""Python facade over ChirpStack's pinned lrwn codec, not another LoRaWAN codec.

The local helper accepts JSON over stdin, so keys never appear in command lines.
This lab deliberately exposes a small LoRaWAN 1.0.x subset of lrwn's capabilities.
"""

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


def codec_path():
    """Resolve an explicit helper, a PATH install, or the source checkout build."""
    if override := os.environ.get("LORAWAN_CODEC"):
        return Path(override).expanduser()
    if installed := shutil.which("lorawan-codec"):
        return Path(installed)
    checkout = Path(__file__).resolve().parents[2]
    return checkout / "native/codec/target/release/lorawan-codec"


def call(op, **kwargs):
    binary = codec_path()
    if not binary.is_file():
        raise RuntimeError(
            "LoRaWAN codec not found. Build scripts/build_codec.sh, install lorawan-codec on PATH, or set LORAWAN_CODEC."
        )
    request = {k: v.hex() if isinstance(v, bytes) else v for k, v in kwargs.items()}
    result = subprocess.run(
        [str(binary)], input=json.dumps({"op": op, **request}), text=True, capture_output=True, timeout=10
    )
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("lrwn codec helper failed") from exc
    if result.returncode or "error" in value:
        raise ValueError(value.get("error", "Codec error"))
    return value


@dataclass(frozen=True)
class Session:
    address: int
    nwk_skey: bytes
    app_skey: bytes

    def fields(self):
        return dict(address=self.address, nwk_skey=self.nwk_skey, app_skey=self.app_skey)


def _session(value):
    return Session(value["address"], bytes.fromhex(value["nwk_skey"]), bytes.fromhex(value["app_skey"]))


def derive_session(key, app_nonce, net_id, dev_nonce, address):
    return _session(
        call("derive", key=key, app_nonce=app_nonce, net_id=net_id, dev_nonce=dev_nonce, address=address)
    )


def join_request(key, app_eui, dev_eui, dev_nonce):
    return bytes.fromhex(
        call("join_request", key=key, app_eui=app_eui, dev_eui=dev_eui, dev_nonce=dev_nonce)["packet"]
    )


def read_join_request(key, packet):
    value = call("read_join_request", key=key, packet=packet)
    return value["app_eui"], value["dev_eui"], value["dev_nonce"]


def validate_receive_delay(value):
    """Validate the negotiated Class A RX1 delay, in whole seconds."""
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 15:
        raise ValueError("receive_delay must be an integer from 1 to 15 seconds")
    return value


def join_accept(key, app_nonce, net_id, address, *, receive_delay=1):
    """Encode RXDelay for data uplinks; join windows always remain at 5/6 s."""
    validate_receive_delay(receive_delay)
    return bytes.fromhex(
        call(
            "join_accept",
            key=key,
            app_nonce=app_nonce,
            net_id=net_id,
            address=address,
            receive_delay=receive_delay,
        )["packet"]
    )


@dataclass(frozen=True)
class JoinAccept:
    """Authenticated session and receive settings from an OTAA response."""

    session: Session
    nonce: int
    receive_delay: int


def read_join_accept_settings(key, packet, dev_nonce):
    """Read supported receive settings; a wire RXDelay of zero means one second."""
    value = call("read_join_accept", key=key, packet=packet, dev_nonce=dev_nonce)
    return JoinAccept(_session(value), value["nonce"], validate_receive_delay(value["receive_delay"]))


def read_join_accept(key, packet, dev_nonce):
    """Read the session and nonce for callers that do not model RX windows."""
    answer = read_join_accept_settings(key, packet, dev_nonce)
    return answer.session, answer.nonce


@dataclass(frozen=True)
class DataFrame:
    """Authenticated content; ``class_b`` is the uplink readiness indication."""

    counter: int
    port: int | None
    payload: bytes
    options: bytes
    class_b: bool = False


def data_frame(session, counter, payload=b"", *, downlink=False, port=1, options=b"", class_b=False):
    if port is not None and not 1 <= port <= 223:
        raise ValueError("Lab supports application FPort 1..223")
    return bytes.fromhex(
        call(
            "data_frame",
            **session.fields(),
            counter=counter,
            payload=payload,
            downlink=downlink,
            port=port,
            options=options,
            class_b=class_b,
        )["packet"]
    )


def read_data(session, packet, last_counter, *, downlink=False):
    """Validate/decrypt without changing the caller's receive-counter state."""
    value = call("read_data", **session.fields(), packet=packet, last_counter=last_counter, downlink=downlink)
    return DataFrame(
        value["counter"],
        value["port"],
        bytes.fromhex(value["payload"]),
        bytes.fromhex(value["options"]),
        value["class_b"],
    )
