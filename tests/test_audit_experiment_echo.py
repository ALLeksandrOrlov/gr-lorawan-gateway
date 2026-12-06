"""A valid MIC and a delivery count do not prove the requested application reply."""

from copy import deepcopy

import pytest


@pytest.mark.parametrize("fault", ["payload", "counter", "recipient", "duplicate", "missing"])
def test_echo_experiment_rejects_incorrect_application_delivery(fault):
    pytest.importorskip("gnuradio")
    from lorawan_gateway.lab.experiments import echo_frames_match

    # Both senders have the same application bytes. Swapping the destination
    # must still fail, so payload equality cannot mask an addressing error.
    result = {
        "sent_applications": [
            {"device": "first", "address": 1, "payload": "61"},
            {"device": "second", "address": 2, "payload": "61"},
        ],
        "devices": [
            {
                "name": "first",
                "address": 1,
                "received": [{"counter": 0, "payload": "6563686f3a61"}],
            },
            {"name": "second", "address": 2, "received": []},
        ],
    }
    assert echo_frames_match(result, (0,))
    first, second = result["devices"]
    frame = first["received"][0]
    if fault == "payload":
        frame["payload"] = "6563686f3a62"
    elif fault == "counter":
        frame["counter"] = 1
    elif fault == "recipient":
        second["received"].append(first["received"].pop())
    elif fault == "duplicate":
        first["received"].append(deepcopy(frame))
    else:
        first["received"].clear()
    assert not echo_frames_match(result, (0,))
