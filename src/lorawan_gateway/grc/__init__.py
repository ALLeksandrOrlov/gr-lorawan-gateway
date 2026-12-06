"""Locate packaged block definitions and the working GRC receiver hierarchy."""

from pathlib import Path


def resource_directory():
    return Path(__file__).resolve().parent
