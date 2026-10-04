"""Capture-source registry, extendable through Python package entry points."""

from importlib.metadata import entry_points

from .base import BackendError

ENTRY_POINT_GROUP = "lorawan_gateway.iq_sources"
BUILTINS = {
    "file": "Replay a saved IQ recording",
    "soapy": "Receive IQ through an installed SoapySDR driver (optional)",
}


def plugins():
    result = {}
    for entry in entry_points(group=ENTRY_POINT_GROUP):
        if entry.name in BUILTINS or entry.name in result:
            raise BackendError(f"Duplicate IQ source name: {entry.name}")
        result[entry.name] = entry
    return result


def available_sources():
    return {**BUILTINS, **{name: f"Plugin: {entry.value}" for name, entry in plugins().items()}}


def create_source(config):
    extra = plugins()
    if config.backend == "file":
        from .file import FileSource

        return FileSource(config)
    if config.backend == "soapy":
        from .soapy import SoapySource

        return SoapySource(config)
    if config.backend in extra:
        return extra[config.backend].load()(config)
    raise BackendError(f"Unknown IQ source {config.backend!r}; available: {', '.join(available_sources())}")
