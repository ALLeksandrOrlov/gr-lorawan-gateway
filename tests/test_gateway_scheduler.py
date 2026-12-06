"""Deterministic scheduling cases derived from the Semtech JIT rules."""

from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from lorawan_gateway.forwarder import Downlink, DownlinkRejected, GatewayClock
from lorawan_gateway.radio import RadioProfile
from lorawan_gateway.service.scheduler import JITQueue, ServiceLimits

PROFILE = RadioProfile(frequency=868900000, sf=7, downlink=True)


def request(start=102.0, payload=b"abc"):
    return Downlink(b"ab", payload, PROFILE, start, 2, 100.0)


def ready(queue, start):
    item = queue.reserve(request(start), 100.0)
    queue.mark_ready(item, SimpleNamespace(nbytes=32), 100.0)
    return item


def test_timestamped_order_and_collision_are_independent_of_enqueue_order():
    queue = JITQueue(ServiceLimits())
    ready(queue, 105)
    first = ready(queue, 102)
    with pytest.raises(DownlinkRejected) as error:
        queue.reserve(request(102.01), 100)
    assert error.value.error == "COLLISION_PACKET"
    assert queue.take_due(101.9) is first


@pytest.mark.parametrize(("start", "error"), [(100.01, "TOO_LATE"), (120, "TOO_EARLY")])
def test_timestamped_admission_checks_the_programming_horizon(start, error):
    with pytest.raises(DownlinkRejected) as rejected:
        JITQueue(ServiceLimits()).reserve(request(start), 100)
    assert rejected.value.error == error


def test_class_c_fills_a_free_gap_before_later_reservations():
    queue = JITQueue(ServiceLimits())
    ready(queue, 105)
    item = queue.reserve(request(None), 100)
    assert item.start == 101


def test_class_c_moves_past_conflicting_reservations_and_fills_the_first_gap():
    queue = JITQueue(ServiceLimits())
    first = ready(queue, 101)
    ready(queue, 104)
    item = queue.reserve(request(None), 100)
    guard = 0.1 + 0.3 + 0.001
    assert item.start == pytest.approx(first.transmission.end_time + guard)
    assert item.start < 104


def test_two_immediate_requests_get_distinct_free_slots():
    queue = JITQueue(ServiceLimits())
    first = queue.reserve(request(None), 100)
    second = queue.reserve(request(None), 100)
    assert second.start >= first.transmission.end_time + 0.401


def test_class_c_can_exhaust_the_horizon():
    queue = JITQueue(ServiceLimits(maximum_lead=1.0))
    ready(queue, 101)
    with pytest.raises(DownlinkRejected) as error:
        queue.reserve(request(None), 100)
    assert error.value.error == "TOO_EARLY"


def test_counter_rollover_resolves_before_entering_the_queue():
    clock = GatewayClock(origin=100, initial_tmst=2**32 - 100)
    start = clock.from_tmst(1_000_100, now=100)
    queue = JITQueue(ServiceLimits())
    item = queue.reserve(request(start), 100)
    assert item.start == pytest.approx(101.0002)


def test_uncancellable_encoder_retains_capacity_until_it_finishes():
    queue = JITQueue(ServiceLimits(max_pending=1))
    item = queue.reserve(request(), 100)
    item.future = Future()
    assert item.future.set_running_or_notify_cancel()
    queue.discard(item)
    assert not queue.preparing
    with pytest.raises(DownlinkRejected, match="full"):
        queue.reserve(request(105), 103)
    item.future.set_result(SimpleNamespace(nbytes=32))
    assert queue.reserve(request(105), 103).start == 105


def test_memory_and_capacity_include_an_active_transmission():
    queue = JITQueue(ServiceLimits(max_prepared_bytes=40))
    active = ready(queue, 101)
    assert queue.take_due(100.9) is active
    other = queue.reserve(request(104), 101)
    with pytest.raises(DownlinkRejected, match="memory"):
        queue.mark_ready(other, SimpleNamespace(nbytes=32), 101)
    queue.finish_transmission(active, 102)
    queue.mark_ready(other, SimpleNamespace(nbytes=32), 102)


def test_completed_radio_turnaround_blocks_a_fixed_time_but_moves_class_c():
    queue = JITQueue(ServiceLimits())
    active = ready(queue, 101)
    queue.take_due(100.9)
    queue.finish_transmission(active, 103)
    with pytest.raises(DownlinkRejected, match="turnaround"):
        queue.reserve(request(103.05), 102)
    assert queue.reserve(request(None), 102).start >= 103.1
