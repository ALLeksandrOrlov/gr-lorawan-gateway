"""Replay an IQ recording through the same capture interface as an SDR."""

from .iq import IQCapture


class FileSource:
    def __init__(self, config):
        self.path = config.path

    def capture(self, samples):
        if type(samples) is not int or samples <= 0:
            raise ValueError("Sample count must be a positive integer")
        capture = IQCapture.load(self.path)
        if not 0 < samples <= len(capture.samples):
            raise ValueError("Requested sample count is outside the recording")
        return IQCapture(
            capture.samples[:samples].copy(),
            capture.sample_rate,
            capture.center_frequency,
            capture.start_time_ns,
        )
