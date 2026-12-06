"""Finite hardware-rate downlinks remain valid for the common receiver."""

import numpy as np
import pytest

from lorawan_gateway.hardware.transport import resample_tx
from lorawan_gateway.phy import GNUradioPHY
from lorawan_gateway.radio import RU864


@pytest.mark.radio
@pytest.mark.parametrize("sf", [7, 12])
def test_hardware_rate_downlink_preserves_packet(sf):
    profile = RU864.rx1(RU864.uplink_profile(sf=sf))
    payload = b"hardware-rate\x00\xff" + bytes(range(12))
    waveform = resample_tx(payload, profile, sample_rate=8_000_000)
    assert waveform.dtype == np.complex64
    assert np.isfinite(waveform).all()
    # Decimate this isolated, already band-limited burst to the modem rate.
    # Testing the slowest SF also exercises the multi-million-sample TX path.
    received = GNUradioPHY().decode(waveform[::16].copy(), profile)
    assert received == [payload]
