"""Model checks that distinguish RF evidence from scheduling assumptions."""

from types import SimpleNamespace

import numpy as np
import pytest

pytestmark = pytest.mark.radio


def test_shared_noise_is_independent_of_receiver_slicing_and_has_declared_power():
    from lorawan_gateway.lab.medium import RadioMedium

    medium = RadioMedium(None, noise_voltage=0.2, seed=7)
    whole = medium.render(0, 0.1)
    first, second = medium.render(0, 0.017), medium.render(0.017, 0.1)
    np.testing.assert_array_equal(whole, np.concatenate([first, second]))
    # Independent numerical check of complex RMS, not an invocation of a helper under test.
    assert np.mean(np.abs(whole) ** 2) == pytest.approx(0.04, rel=0.02)
    assert abs(whole.mean()) < 0.002
    assert not np.array_equal(whole, RadioMedium(None, noise_voltage=0.2, seed=8).render(0, 0.1))


def two_pending_uplinks():
    from lorawan_gateway.lab.devices import Device
    from lorawan_gateway.lab.simulation import Simulation

    devices = [Device(f"node-{index}", "A", index, 1, bytes([index]) * 16) for index in (1, 2)]
    simulation = Simulation(devices)
    return simulation, [(device, device.join(1)) for device in devices]


def test_invalid_batch_cannot_leave_a_ghost_transmitter():
    simulation, transmissions = two_pending_uplinks()
    with pytest.raises(ValueError, match="impairment"):
        simulation.uplinks(transmissions, amplitudes=[1.0, float("nan")])
    assert simulation.medium.bursts == []
    assert simulation.events == [] and simulation.now() == 0


def test_encoding_failure_does_not_publish_the_first_half_of_a_batch(monkeypatch):
    from lorawan_gateway.lab.medium import AirBurst

    simulation, transmissions = two_pending_uplinks()
    calls = []

    def prepare(transmission, **kwargs):
        calls.append(transmission)
        if len(calls) == 2:
            raise RuntimeError("encoding stopped")
        return AirBurst(transmission, np.ones(32, dtype=np.complex64))

    monkeypatch.setattr(simulation.medium, "prepare", prepare)
    with pytest.raises(RuntimeError, match="encoding stopped"):
        simulation.uplinks(transmissions)
    assert len(calls) == 2
    assert simulation.medium.bursts == [] and simulation.now() == 0


def test_packet_identity_cannot_be_assigned_outside_its_rf_group(monkeypatch):
    from lorawan_gateway.lab.medium import AirBurst, BurstGroup

    simulation, transmissions = two_pending_uplinks()
    first, other = [transmission for _, transmission in transmissions]
    monkeypatch.setattr(
        simulation.phy, "decode_gateway", lambda *args, **kwargs: [(other.payload, other.profile)]
    )
    group = BurstGroup(first.start_time, first.end_time, (AirBurst(first, np.ones(8, dtype=np.complex64)),))
    assert simulation._decode_uplink_groups([group]) == set()


def test_callback_exception_is_not_evidence_of_server_mac_acceptance():
    from lorawan_gateway.gateway import ScheduleError
    from lorawan_gateway.lab.simulation import UplinkCompletion

    simulation, transmissions = two_pending_uplinks()

    def reject(packet):
        raise ScheduleError("callback refused before MAC validation")

    simulation.gateway.on_uplink = reject
    device, transmission = transmissions[0]
    simulation._complete_uplink(UplinkCompletion(device, transmission, True))
    event = simulation.events[0]
    assert event["gateway_received"] and not event["server_accepted"]
    assert event["outcome"] == "server_rejected"


def test_preempted_reception_is_not_reported_as_a_demodulation_failure(monkeypatch):
    from lorawan_gateway.lab.devices import Device
    from lorawan_gateway.lab.simulation import Simulation
    from lorawan_gateway.lorawan import Session
    from lorawan_gateway.radio import RX2, Transmission

    device = Device("node", "C", 1, 1, bytes(16))
    device.session = Session(0x02000001, bytes(16), bytes(16))
    simulation = Simulation([device])
    uplink = device.uplink(b"request", 1)
    tx = Transmission(bytes(20), RX2, uplink.end_time + 0.5)
    operation = device.begin_receive(tx.profile, tx.start_time, tx.end_time)
    assert operation.interrupted

    def unexpected_decode(*args, **kwargs):
        pytest.fail("An interrupted frame must not be presented to the MAC")

    monkeypatch.setattr(simulation.phy, "decode", unexpected_decode)
    attempt, delivery = simulation._receive_downlink(device, operation, tx)
    assert attempt["outcome"] == "preempted" and delivery is None
    assert device.down_counter == -1


def test_experiment_expectations_do_not_follow_its_acceptance_flags():
    from lorawan_gateway.lab.experiments import ObservationStart, collect_observations
    from lorawan_gateway.radio import RadioProfile

    device = SimpleNamespace(
        name="node", device_class="A", session=SimpleNamespace(address=1), profile=RadioProfile(), received=[]
    )
    simulation = SimpleNamespace(
        events=[
            {
                "kind": "uplink_iq",
                "device": "node",
                "server_accepted": False,
                "gateway_received": False,
                "decoded": 0,
                "outcome": "phy_lost",
            }
        ],
        server=SimpleNamespace(events=[]),
    )
    sent = [{"device": "node", "address": 1, "counter": 0, "payload": "aa"}]
    observation = collect_observations(
        simulation,
        [device],
        ObservationStart(0, 0, {"node": 0}),
        "test",
        "test",
        sent,
        (0,),
        "Expected receiver is fixed in advance",
    )
    assert not observation["checks"]["exact_application_frames"]
    assert not observation["checks"]["acceptance_labels_match_expectation"]
