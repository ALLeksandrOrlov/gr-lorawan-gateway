"""Companion resources and lightweight wrappers around the shared PHY.

Import runtime explicitly when constructing a GNU Radio graph. Resource discovery
and launching Companion do not import GNU Radio.
"""

from pathlib import Path


def resource_directory():
    return Path(__file__).resolve().parent
