"""Small, versioned application messages carried inside LoRaWAN frames.

All integers use network byte order. This codec contains no LoRaWAN framing,
keys or counters. ``sequence`` identifies an application sample, whereas the
RadioLib independently maintains the LoRaWAN frame counter on the computer.
"""

import struct

TELEMETRY_PORT = 10
COMMAND_PORT = 11
VERSION = 1
MIN_INTERVAL = 10
MAX_INTERVAL = 86400
MODELS = {"temperature": 1, "counter": 2, "contact": 3}
UNITS = {"temperature": "°C", "counter": "count", "contact": "state"}
_TELEMETRY = struct.Struct(">BBIiI")
_COMMAND = struct.Struct(">BBII")


def integer(value, name, minimum, maximum):
    """Reject ambiguous JSON/TOML booleans and out-of-range wire values."""
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
    return value


def encode_telemetry(model, sequence, value_raw, applied_command_id=0):
    """Encode one observation and the last command applied by the application."""
    if model not in MODELS:
        raise ValueError(f"Unknown sensor model: {model}")
    integer(sequence, "sequence", 0, 2**32 - 1)
    integer(value_raw, "value_raw", -(2**31), 2**31 - 1)
    integer(applied_command_id, "applied_command_id", 0, 2**32 - 1)
    if model == "contact" and value_raw not in (0, 1):
        raise ValueError("Contact value must be zero or one")
    if model == "counter" and value_raw < 0:
        raise ValueError("Counter value must be nonnegative")
    return _TELEMETRY.pack(VERSION, MODELS[model], sequence, value_raw, applied_command_id)


def decode_telemetry(payload):
    """Return a JSON-ready reading; temperature values are hundredths of °C."""
    if not isinstance(payload, bytes) or len(payload) != _TELEMETRY.size:
        raise ValueError("Telemetry must contain exactly 14 bytes")
    version, model_id, sequence, raw, command_id = _TELEMETRY.unpack(payload)
    model = next((name for name, identifier in MODELS.items() if identifier == model_id), None)
    if version != VERSION or model is None:
        raise ValueError("Unsupported telemetry version or sensor model")
    encode_telemetry(model, sequence, raw, command_id)
    return {
        "version": version,
        "model": model,
        "sequence": sequence,
        "value_raw": raw,
        "value": raw / 100 if model == "temperature" else raw,
        "unit": UNITS[model],
        "applied_command_id": command_id,
    }


def encode_interval_command(command_id, interval_seconds):
    """Request an interval; a later telemetry receipt proves application."""
    integer(command_id, "command_id", 1, 2**32 - 1)
    integer(interval_seconds, "interval_seconds", MIN_INTERVAL, MAX_INTERVAL)
    return _COMMAND.pack(VERSION, 1, command_id, interval_seconds)


def decode_command(payload):
    """Validate an entire downlink before the application changes its state."""
    if not isinstance(payload, bytes) or len(payload) != _COMMAND.size:
        raise ValueError("Application command must contain exactly 10 bytes")
    version, opcode, identifier, interval = _COMMAND.unpack(payload)
    if version != VERSION or opcode != 1:
        raise ValueError("Unsupported command version or opcode")
    encode_interval_command(identifier, interval)
    return {
        "version": version,
        "command": "set_interval",
        "command_id": identifier,
        "interval_seconds": interval,
    }
