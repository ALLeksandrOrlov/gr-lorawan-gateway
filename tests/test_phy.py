import numpy as np
import pytest

from lorawan_gateway.backends.iq import IQCapture
from lorawan_gateway.beacon import encode_beacon
from lorawan_gateway.phy import GNUradioPHY
from lorawan_gateway.radio import BEACON, EU433_CHANNELS, RadioProfile
from lorawan_gateway.simulation import run_demo

pytestmark = pytest.mark.radio


@pytest.mark.parametrize("sf", range(7, 13))
@pytest.mark.parametrize("downlink", [False, True])
def test_binary_radio_roundtrip(sf, downlink):
    phy = GNUradioPHY()
    profile = RadioProfile(sf=sf, downlink=downlink)
    payload = bytes([0, 255, 128, 0, 44, 10, 13]) + bytes(range(30))
    iq = phy.encode(payload, profile)
    assert iq.dtype == np.complex64 and np.any(iq)
    assert phy.decode(iq, profile) == [payload]
    # Exclude simulator-only tail padding from measured on-air duration.
    actual_samples = len(iq) - 20 * 2**sf * 4
    assert actual_samples / profile.sample_rate == pytest.approx(profile.airtime(len(payload)))


def test_actual_beacon_waveform():
    phy = GNUradioPHY()
    payload = encode_beacon(128)
    iq = phy.encode(payload, BEACON)
    assert phy.decode(iq, BEACON) == [payload]
    assert (len(iq) - 20 * 2**9 * 4) / 500000 == pytest.approx(BEACON.airtime(17))


def test_noise_and_frequency_offset():
    phy = GNUradioPHY()
    profile = RadioProfile()
    payload = b"channel impairments\x00\xff"
    iq = phy.encode(payload, profile)
    assert phy.decode(iq, profile, noise_voltage=0.15, frequency_offset_hz=500, seed=42) == [payload]
    assert phy.decode(np.zeros_like(iq), profile) == []


def test_all_three_classes_through_iq():
    result = run_demo()
    assert result["status"] == "passed"
    assert [d["class"] for d in result["devices"]] == ["A", "B", "C"]
    assert result["gateway_uplinks"] == 9
    assert all(d["joined"] for d in result["devices"])


def test_simultaneous_three_channel_gateway_without_tx_hints():
    phy = GNUradioPHY()
    signals = []
    expected = set()
    for index, sf in enumerate([7, 9, 12]):
        profile = RadioProfile(frequency=EU433_CHANNELS[index], sf=sf)
        payload = f"concurrent-{sf}".encode() + b"\x00\xff"
        signals.append(phy.wideband(phy.encode(payload, profile), profile.frequency))
        expected.add((payload, profile))
    combined = np.zeros(max(map(len, signals)), dtype=np.complex64)
    for signal in signals:
        combined[: len(signal)] += signal
    actual = phy.decode_gateway(combined, noise_voltage=0.1, frequency_offset_hz=250, seed=7)
    assert set(actual) == expected


def test_recording_resampled_to_common_gateway_input(tmp_path):
    from gnuradio import blocks, filter, gr

    from lorawan_gateway.phy import WIDEBAND_CENTER, finish_graph

    phy = GNUradioPHY()
    profile = RadioProfile()
    payload = b"from-an-independent-IQ-source\x00\xff"
    wideband = phy.wideband(phy.encode(payload, profile), profile.frequency)
    graph = gr.top_block()
    source = blocks.vector_source_c(wideband.tolist(), False)
    interpolate = filter.rational_resampler_ccc(interpolation=4, decimation=1)
    sink = blocks.vector_sink_c()
    graph.connect(source, interpolate, sink)
    graph.start()
    finish_graph(graph)
    path = tmp_path / "8msps.npz"
    IQCapture(np.asarray(sink.data(), dtype=np.complex64), 8e6, WIDEBAND_CENTER).save(path)
    assert phy.decode_capture(IQCapture.load(path)) == [(payload, profile)]


def test_common_channel_multi_sf_and_same_sf_collision():
    from lorawan_gateway.lab.medium import RadioMedium
    from lorawan_gateway.radio import Transmission

    phy = GNUradioPHY()
    for second_sf in (9, 7):
        medium = RadioMedium(phy)
        txs = [
            Transmission(b"a" * 35, RadioProfile(sf=7), 1),
            Transmission(b"b" * 35, RadioProfile(sf=second_sf), 1),
        ]
        for tx in txs:
            medium.add(tx)
        iq = medium.render(1, max(tx.end_time for tx in txs) + medium.filter_tail)
        decoded = set(phy.decode_gateway(iq))
        expected = {(t.payload, t.profile) for t in txs}
        if second_sf == 9:
            assert decoded == expected
        else:
            # This deterministic equal-power waveform collides at the actual DSP;
            # no abstract "all equal SF packets are lost" rule is used.
            assert decoded == set()


def test_eight_channel_receiver_plan():
    from lorawan_gateway.lab.medium import RadioMedium
    from lorawan_gateway.radio import Transmission

    phy = GNUradioPHY()
    medium = RadioMedium(phy)
    frequencies = tuple(433_175_000 + n * 200_000 for n in range(8))
    txs = [Transmission(bytes([i]) * 16, RadioProfile(frequency=f), 1) for i, f in enumerate(frequencies)]
    for tx in txs:
        medium.add(tx)
    iq = medium.render(1, max(tx.end_time for tx in txs) + medium.filter_tail)
    # Exercise all 48 search branches, not a receiver informed of the transmitted SF.
    assert set(phy.decode_gateway(iq, frequencies=frequencies)) == {(t.payload, t.profile) for t in txs}


def test_concurrent_uplinks_and_gateway_tx_capacity():
    from lorawan_gateway.lab.simulation import run_concurrent_demo

    result = run_concurrent_demo()
    assert result["concurrent_uplinks"] == 3
    assert result["downlinks_delivered"] == 2
    assert result["downlinks_rejected"] == 1
    assert any(e["kind"] == "shared_uplink_iq" and e["transmissions"] == 3 for e in result["events"])


def test_downlink_during_long_uplink_drops_gateway_reception():
    from lorawan_gateway.lab.devices import Device
    from lorawan_gateway.lab.simulation import Simulation
    from lorawan_gateway.lorawan import Session
    from lorawan_gateway.radio import RX2, Transmission

    nodes = [
        Device(f"node{i}", "C", i + 1, 1, bytes(16), profile=RadioProfile(sf=sf))
        for i, sf in enumerate((7, 12))
    ]
    sim = Simulation(nodes)
    for node in nodes:
        node.session = Session(0x02000000 + node.dev_eui, bytes(16), bytes(16))
    received = []

    def on_uplink(packet):
        received.append(packet)
        sim.gateway.schedule(Transmission(bytes(17), RX2, packet.end_time + 0.1))

    sim.gateway.on_uplink = on_uplink
    sim.uplinks([(node, node.uplink(b"simultaneous", 1)) for node in nodes])
    assert len(received) == 1
    assert sim.gateway.dropped_during_tx == 1
    assert nodes[1].received == []


def test_device_demodulates_shared_medium_with_same_channel_interference():
    from lorawan_gateway.lab.medium import RadioMedium
    from lorawan_gateway.radio import RX2, Transmission

    phy = GNUradioPHY()
    medium = RadioMedium(phy)
    wanted = Transmission(b"a" * 35, RX2, 1)
    interferer = Transmission(b"b" * 35, RX2, 1)
    medium.add(wanted)
    clean = medium.device_iq(1, wanted.end_time, RX2)
    assert phy.decode(clean, RX2) == [wanted.payload]
    medium.add(interferer)
    mixed = medium.device_iq(1, wanted.end_time, RX2)
    # Downlinks lack PHY CRC; corrupted bytes may emerge, but the desired frame
    # must not be delivered intact as if it had been decoded in isolation.
    assert wanted.payload not in phy.decode(mixed, RX2)


def test_multi_device_experiment_cli_records_real_delivery_and_expected_losses(tmp_path):
    import json

    from lorawan_gateway.cli import main

    output, report = tmp_path / "multi.json", tmp_path / "multi.md"
    main(
        [
            "simulate",
            "--scenario",
            "multi-device",
            "--noise-voltage",
            "0.1",
            "--frequency-offset-hz",
            "250",
            "--seed",
            "7",
            "--output",
            str(output),
            "--report",
            str(report),
        ]
    )
    result = json.loads(output.read_text())
    assert result["setup"]["otaa_devices"] == 33
    cases = {c["id"]: c for c in result["cases"]}
    assert {key: c["counts"]["server_accepted"] for key, c in cases.items()} == {
        "eight_channels": 8,
        "six_sf": 6,
        "collision": 0,
        "separated": 2,
        "near_far": 1,
        "tx_capacity": 3,
        "half_duplex_control": 2,
        "half_duplex": 1,
        "mixed_classes": 6,
    }
    assert cases["tx_capacity"]["counts"]["downlinks_delivered"] == 2
    assert cases["tx_capacity"]["counts"]["reply_rejected"] == 1
    assert all(d["joined"] for c in cases.values() for d in c["devices"])
    half = cases["half_duplex"]
    blocked = next(e for e in half["events"] if e.get("outcome") == "gateway_tx_blocked")
    downlink = next(e for e in half["events"] if e["kind"] == "downlink_iq")
    assert blocked["decoded"] == 1 and not blocked["gateway_received"]
    assert blocked["at"] < downlink["at"] < blocked["end"]
    mixed = cases["mixed_classes"]
    assert [len(d["received"]) for d in mixed["devices"]] == [0, 0, 1, 1, 1, 1]
    assert [d["received"][0]["slot"] for d in mixed["devices"][2:]] == ["PING", "PING", "RXC", "RXC"]
    # Both C receivers hear an addressed frame, but the other one rejects it at MAC.
    assert any(a["outcome"] == "mac_rejected" for e in mixed["events"] for a in e.get("attempts", []))
    assert all(c["status"] == "passed" and all(c["checks"].values()) for c in cases.values())
    assert "gateway_tx_blocked" in report.read_text()
