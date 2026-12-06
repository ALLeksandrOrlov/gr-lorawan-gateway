"""Optional SoapySDR RX adapter. No implicit TX or timed-TX claims."""

import importlib

import numpy as np

from .base import BackendError
from .iq import IQCapture


def soapy_module():
    try:
        return importlib.import_module("SoapySDR")
    except ImportError as exc:
        raise BackendError(
            "Install SoapySDR Python bindings and your device driver in this environment"
        ) from exc


def native_kwargs(api, values):
    """Build an explicit SWIG map; some bindings cannot convert a Python dict.

    An unsupported implicit conversion can select a different overload instead
    of reporting the offending argument. Keep device selection unambiguous.
    """
    constructor = getattr(api, "SoapySDRKwargs", None)
    if constructor is None:
        return values
    result = constructor()
    for key, value in values.items():
        result[key] = value
    return result


def enumerate_devices(device_args=None):
    api = soapy_module()
    return [dict(item) for item in api.Device.enumerate(native_kwargs(api, device_args or {}))]


class SoapySource:
    """Collect a finite, contiguous IQ interval from one explicitly chosen SDR."""

    def __init__(self, config):
        # Construction/registration never opens hardware.
        self.config = config

    def capture(self, samples):
        if type(samples) is not int or samples <= 0:
            raise ValueError("Sample count must be a positive integer")
        api = soapy_module()
        cfg = self.config
        if not cfg.device_args:
            raise BackendError("Select an SDR explicitly with sdr.device_args")
        device = api.Device(native_kwargs(api, cfg.device_args))
        stream = None
        active = False
        try:
            if cfg.channel >= device.getNumChannels(api.SOAPY_SDR_RX):
                raise BackendError("Requested RX channel is unavailable")
            device.setSampleRate(api.SOAPY_SDR_RX, cfg.channel, cfg.sample_rate)
            device.setFrequency(api.SOAPY_SDR_RX, cfg.channel, cfg.center_frequency)
            if cfg.gain is not None:
                device.setGain(api.SOAPY_SDR_RX, cfg.channel, cfg.gain)
            rate = device.getSampleRate(api.SOAPY_SDR_RX, cfg.channel)
            center = device.getFrequency(api.SOAPY_SDR_RX, cfg.channel)
            if not np.isfinite(rate) or rate <= 0 or not np.isfinite(center) or center <= 0:
                raise BackendError("Driver returned invalid RF settings")
            stream = device.setupStream(api.SOAPY_SDR_RX, api.SOAPY_SDR_CF32, [cfg.channel])
            result = device.activateStream(stream)
            if result != 0:
                raise BackendError(f"activateStream failed: {result}")
            active = True
            output = np.empty(samples, dtype=np.complex64)
            offset, start = 0, None
            time_anchor = None
            while offset < samples:
                count = min(16384, samples - offset)
                result = device.readStream(
                    stream, [output[offset : offset + count]], count, timeoutUs=1_000_000
                )
                if result.ret <= 0 or result.ret > count:
                    raise BackendError(
                        f"RX stream failed at sample {offset}: {result.ret}; recording discarded"
                    )
                if result.flags & getattr(api, "SOAPY_SDR_END_ABRUPT", 0):
                    raise BackendError("Abrupt RX stream termination; recording discarded")
                if result.flags & api.SOAPY_SDR_HAS_TIME:
                    current_time = int(result.timeNs)
                    if offset == 0:
                        start = current_time
                    if time_anchor is not None:
                        anchor_offset, anchor_time = time_anchor
                        expected = anchor_time + round((offset - anchor_offset) * 1e9 / rate)
                        # timeNs is integer nanoseconds. Allow rounding, but do
                        # not silently bridge missing samples in a recording.
                        if abs(current_time - expected) > 2:
                            raise BackendError("Discontinuous RX timestamps; recording discarded")
                    else:
                        # Later timestamps still expose gaps when the first
                        # read was untimed. They do not invent a start timestamp.
                        time_anchor = (offset, current_time)
                offset += result.ret
                if offset < samples and result.flags & getattr(api, "SOAPY_SDR_END_BURST", 0):
                    raise BackendError(
                        "RX burst ended before the requested sample count; recording discarded"
                    )
            return IQCapture(output, rate, center, start)
        finally:
            if stream is not None:
                try:
                    if active:
                        device.deactivateStream(stream)
                finally:
                    device.closeStream(stream)
