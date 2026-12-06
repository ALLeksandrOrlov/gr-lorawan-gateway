"""Network boundary checks use public schemas without needing Docker or radio."""

import base64
import json
from pathlib import Path
from types import SimpleNamespace

import grpc
import pytest
from chirpstack_api import api

from lorawan_gateway.network.config import DeviceRegistration, load_registrations
from lorawan_gateway.network.provision import Provisioner
from lorawan_gateway.network.stack import initialize


@pytest.mark.parametrize("termination", ["SIGINT", "SIGTERM"])
def test_watch_cli_stops_cleanly_and_restores_signal_handlers(monkeypatch, tmp_path, termination):
    import signal

    from lorawan_gateway.network import __main__, application

    number = getattr(signal, termination)
    previous = signal.getsignal(number)

    def observe(*args, stop, **kwargs):
        assert not stop.is_set()
        signal.raise_signal(number)
        assert stop.is_set()

    monkeypatch.setattr(application, "watch", observe)
    assert (
        __main__.main(["watch", "--application-id", "example", "--output", str(tmp_path / "events.jsonl")])
        == 0
    )
    assert signal.getsignal(number) == previous


def test_installed_package_finds_checkout_from_working_directory(tmp_path, monkeypatch):
    from lorawan_gateway.network import stack

    checkout = tmp_path / "checkout"
    deployment = checkout / "deployment/chirpstack"
    deployment.mkdir(parents=True)
    (deployment / "compose.yaml").write_text("name: gr-lorawan\n")
    (checkout / "pyproject.toml").write_text('[project]\nname="gnuradio-lorawan-gateway"\n')
    child = checkout / "subdirectory"
    child.mkdir()
    monkeypatch.chdir(child)
    monkeypatch.delenv("LWG_PROJECT_ROOT", raising=False)
    monkeypatch.setattr(
        stack,
        "__file__",
        str(tmp_path / "venv/lib/python3.11/site-packages/lorawan_gateway/network/stack.py"),
    )
    state = tmp_path / "state"
    initialize(state)
    command = stack.compose_command(state)
    assert Path(command[-1]) == deployment / "compose.yaml"


def test_explicit_project_root_does_not_fall_back_to_unrelated_checkout(tmp_path, monkeypatch):
    from lorawan_gateway.network import stack

    monkeypatch.setenv("LWG_PROJECT_ROOT", str(tmp_path))
    with pytest.raises(FileNotFoundError, match="LWG_PROJECT_ROOT"):
        stack.project_root()


class Missing(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.NOT_FOUND


class Starting(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.UNAVAILABLE


def test_readiness_retries_only_observation_until_api_answers(monkeypatch, tmp_path):
    from lorawan_gateway.network import stack

    attempts = []

    def probe(*args, **kwargs):
        attempts.append(True)
        if len(attempts) == 1:
            raise Starting()

    monkeypatch.setattr(stack, "_probe_api", probe)
    monkeypatch.setattr(stack.time, "sleep", lambda seconds: None)
    stack.wait_for_api(tmp_path, timeout=1)
    assert len(attempts) == 2


def test_readiness_has_a_bounded_deadline(monkeypatch, tmp_path):
    from lorawan_gateway.network import stack

    clock = [0.0]
    monkeypatch.setattr(stack.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(stack.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    def unavailable(*args, **kwargs):
        raise Starting()

    monkeypatch.setattr(stack, "_probe_api", unavailable)
    with pytest.raises(TimeoutError, match="ready"):
        stack.wait_for_api(tmp_path, timeout=2)
    assert clock[0] == 2


class MemoryApi:
    """Store official protobuf resources and record mutations like a remote server."""

    def __init__(self):
        self.resources = {
            name: {} for name in ("Tenant", "Application", "DeviceProfile", "Gateway", "Device")
        }
        self.keys = {}
        self.mutations = []

    def call(self, service, method, request):
        resources = self.resources[service]
        if method == "List":
            return SimpleNamespace(result=list(resources.values()), total_count=len(resources))
        if method == "Get":
            identifier = getattr(request, "id", None) or getattr(request, "gateway_id", None)
            identifier = identifier or getattr(request, "dev_eui", None)
            if identifier not in resources:
                raise Missing()
            field = {"DeviceProfile": "device_profile"}.get(service, service.lower())
            return SimpleNamespace(**{field: resources[identifier]})
        if method == "GetKeys":
            if request.dev_eui not in self.keys:
                raise Missing()
            return api.GetDeviceKeysResponse(device_keys=self.keys[request.dev_eui])
        if method == "CreateKeys":
            self.keys[request.device_keys.dev_eui] = request.device_keys
            self.mutations.append((service, method))
            return SimpleNamespace()
        if method in ("Create", "Update"):
            field = {"DeviceProfile": "device_profile"}.get(service, service.lower())
            resource = getattr(request, field)
            identifier = getattr(resource, "id", None) or getattr(resource, "gateway_id", None)
            identifier = identifier or getattr(resource, "dev_eui", None)
            if not identifier:
                identifier = f"id-{service}-{len(resources)}"
                resource.id = identifier
            resources[identifier] = resource
            self.mutations.append((service, method))
            return SimpleNamespace(id=identifier)
        raise AssertionError((service, method))


def registration():
    return DeviceRegistration("test", "0011223344556677", "0000000000000001", "12" * 16)


def test_provisioning_repeated_does_not_mutate_keys_or_resources():
    remote = MemoryApi()
    manager = Provisioner(remote)
    first = manager.provision([registration()])
    mutations = list(remote.mutations)
    second = manager.provision([registration()])
    assert first == second
    assert remote.mutations == mutations
    assert remote.keys[registration().dev_eui].nwk_key == registration().app_key


def test_provisioning_never_overwrites_different_existing_root_key():
    remote = MemoryApi()
    manager = Provisioner(remote)
    manager.provision([registration()])
    remote.keys[registration().dev_eui].nwk_key = "34" * 16
    mutations = list(remote.mutations)
    with pytest.raises(ValueError, match="key differs"):
        manager.provision([registration()])
    assert remote.mutations == mutations


def test_provisioning_repairs_interrupted_creation_without_resetting_device():
    remote = MemoryApi()
    manager = Provisioner(remote)
    manager.provision([registration()])
    del remote.keys[registration().dev_eui]
    remote.mutations.clear()
    manager.provision([registration()])
    assert remote.mutations == [("Device", "CreateKeys")]


def test_configuration_rejects_duplicate_devices_and_redacts_key(tmp_path):
    device = registration()
    assert device.app_key not in repr(device)
    path = tmp_path / "devices.toml"
    row = (
        '\n[[devices]]\nname="test"\ndev_eui="0011223344556677"\njoin_eui="0000000000000001"\napp_key="'
        + "12" * 16
        + '"\n'
    )
    path.write_text(row + row)
    with pytest.raises(ValueError, match="once"):
        load_registrations(path)


def test_stack_secrets_survive_initialization_twice(tmp_path):
    path = initialize(tmp_path)
    before = path.read_bytes()
    assert initialize(tmp_path) == path
    assert before == path.read_bytes()
    assert path.stat().st_mode & 0o777 == 0o600


def test_class_a_and_c_have_separate_profiles():
    from dataclasses import replace

    remote = MemoryApi()
    manager = Provisioner(remote)
    result = manager.provision(
        [registration(), replace(registration(), dev_eui="0011223344556688", device_class="C")]
    )
    assert result["device_profile_ids"]["A"] != result["device_profile_ids"]["C"]
    assert not remote.resources["DeviceProfile"][result["device_profile_ids"]["A"]].supports_class_c
    assert remote.resources["DeviceProfile"][result["device_profile_ids"]["C"]].supports_class_c


def test_class_selection_retains_device_metadata_and_root_keys():
    remote = MemoryApi()
    manager = Provisioner(remote)
    manager.provision([registration()])
    device = remote.resources["Device"][registration().dev_eui]
    device.description = "user description"
    device.tags["room"] = "kitchen"
    before = remote.keys[device.dev_eui].SerializeToString()
    result = manager.set_device_class(device.dev_eui, "C")
    assert result["requires_join"] and result["changed"]
    updated = remote.resources["Device"][device.dev_eui]
    assert updated.description == "user description" and updated.tags["room"] == "kitchen"
    assert remote.keys[device.dev_eui].SerializeToString() == before


def test_application_event_distinguishes_applied_command_from_transport_ack():
    from lorawan_gateway.network.application import decode_event
    from lorawan_gateway.sensors.codec import encode_telemetry

    payload = encode_telemetry("temperature", 3, 2150, 7)
    body = {
        "deviceInfo": {"devEui": "0011223344556677"},
        "fPort": 10,
        "data": base64.b64encode(payload).decode(),
        "fCnt": 12,
    }
    topic = "application/app/device/0011223344556677/event/up"
    event = decode_event(topic, json.dumps(body).encode())
    assert event["telemetry"]["value"] == 21.5
    assert event["applied_command_id"] == 7
    ack = decode_event(topic[:-2] + "txack", b'{"fCntDown":4}')
    assert "applied_command_id" not in ack


def test_application_event_rejects_invalid_payload_without_claiming_receipt():
    from lorawan_gateway.network.application import decode_event

    with pytest.raises(ValueError):
        decode_event("application/app/device/0011223344556677/event/up", b'{"fPort":10,"data":"?"}')


def test_manufacturer_profile_keeps_its_own_payload_and_decoder():
    from lorawan_gateway.network.application import decode_event

    body = {
        "deviceInfo": {"deviceProfileName": "Commercial-temperature"},
        "fPort": 10,
        "data": "AQI=",
        "object": {"temperature": 23.5},
    }
    event = decode_event("application/app/device/0011223344556677/event/up", json.dumps(body).encode())
    assert event["body"]["object"]["temperature"] == 23.5
    assert "telemetry" not in event and "applied_command_id" not in event


class DeliveryApi:
    """Expose only the two queue operations used by application delivery."""

    def __init__(self, pending=False, enqueue_error=False, queue_error=False):
        self.pending = pending
        self.enqueue_error = enqueue_error
        self.queue_error = queue_error
        self.enqueued = []

    def call(self, service, method, request):
        assert service == "Device"
        if method == "Enqueue":
            self.enqueued.append(request.queue_item)
            if self.enqueue_error:
                raise Starting()
            return SimpleNamespace(id=request.queue_item.id)
        assert method == "GetQueue"
        if self.queue_error:
            raise Starting()
        return SimpleNamespace(result=self.enqueued if self.pending else [])


def delivery_stream(monkeypatch, remote, events):
    """Events are released by enqueue count; missing observations consume time."""
    from lorawan_gateway.network import delivery

    clock = [0.0]
    monkeypatch.setattr(delivery.time, "monotonic", lambda: clock[0])

    class Stream:
        def __init__(self, *args, **kwargs):
            self.closed = False

        def __enter__(self):
            assert not remote.enqueued  # Subscription must precede the API mutation.
            return self

        def __exit__(self, *args):
            self.closed = True

        def check(self):
            pass

        def next(self, timeout):
            available = events.get(len(remote.enqueued), [])
            if available:
                event = available.pop(0)
                if isinstance(event, Exception):
                    raise event
                return event
            clock[0] += timeout
            return None

    monkeypatch.setattr(delivery, "ApplicationEvents", Stream)
    return delivery


def receipt(command_id=7, dev_eui="0011223344556677"):
    return {"event": "up", "dev_eui": dev_eui, "applied_command_id": command_id}


def test_delivery_retries_lost_packet_with_same_command_and_distinct_queue_id(monkeypatch):
    remote = DeliveryApi()
    delivery = delivery_stream(monkeypatch, remote, {2: [receipt()]})
    result = delivery.deliver_interval(
        remote, registration().dev_eui, 7, 60, application_id="app", attempts=2, receipt_timeout=10
    )
    assert result["status"] == "applied"
    assert len(result["attempts"]) == len(remote.enqueued) == 2
    first, second = remote.enqueued
    assert first.data == second.data and first.id != second.id
    assert result["receipt"]["applied_command_id"] == 7


def test_delivery_does_not_mistake_transport_ack_or_another_device_for_receipt(monkeypatch):
    remote = DeliveryApi()
    events = [
        {"event": "txack", "dev_eui": registration().dev_eui},
        {"event": "ack", "dev_eui": registration().dev_eui, "body": {"acknowledged": True}},
        receipt(dev_eui="0000000000000001"),
    ]
    delivery = delivery_stream(monkeypatch, remote, {1: events})
    result = delivery.deliver_interval(
        remote, registration().dev_eui, 7, 60, application_id="app", receipt_timeout=10
    )
    assert result["status"] == "unresolved" and result["reason"] == "receipt_timeout"
    assert result["receipt"] is None and len(remote.enqueued) == 1


@pytest.mark.parametrize(
    "remote,events,reason",
    [
        (DeliveryApi(pending=True), {}, "queue_item_still_pending"),
        (DeliveryApi(enqueue_error=True), {}, "enqueue_outcome_unknown"),
        (DeliveryApi(queue_error=True), {}, "queue_observation_failed"),
        (DeliveryApi(), {1: [ConnectionError("MQTT disconnected")]}, "observation_interrupted"),
        (DeliveryApi(), {1: [receipt(8)]}, "command_superseded"),
    ],
)
def test_delivery_stops_instead_of_blindly_repeating(monkeypatch, remote, events, reason):
    delivery = delivery_stream(monkeypatch, remote, events)
    result = delivery.deliver_interval(
        remote, registration().dev_eui, 7, 60, application_id="app", attempts=3, receipt_timeout=10
    )
    assert result["status"] == "unresolved" and result["reason"] == reason
    assert len(remote.enqueued) == 1
    assert len(result["attempts"]) == 1
    assert result["attempts"][0]["queue_item_id"] == remote.enqueued[0].id


def test_delivery_ledger_prevents_retry_after_uncertain_enqueue(monkeypatch, tmp_path):
    remote = DeliveryApi(enqueue_error=True)
    delivery = delivery_stream(monkeypatch, remote, {})
    kwargs = {"application_id": "app", "state_directory": tmp_path, "receipt_timeout": 10}
    first = delivery.deliver_interval(remote, registration().dev_eui, 7, 60, **kwargs)
    second = delivery.deliver_interval(remote, registration().dev_eui, 7, 60, **kwargs)
    assert first["reason"] == "enqueue_outcome_unknown"
    assert second["reason"] == "previous_delivery_unresolved"
    assert len(remote.enqueued) == 1
    with pytest.raises(ValueError, match="different"):
        delivery.deliver_interval(remote, registration().dev_eui, 7, 120, **kwargs)


def test_delivery_observes_receipt_arriving_during_queue_read(monkeypatch):
    events = {1: []}

    class Remote(DeliveryApi):
        def call(self, service, method, request):
            if method == "GetQueue":
                events[1].append(receipt())
            return super().call(service, method, request)

    remote = Remote()
    delivery = delivery_stream(monkeypatch, remote, events)
    result = delivery.deliver_interval(
        remote, registration().dev_eui, 7, 60, application_id="app", attempts=2, receipt_timeout=10
    )
    assert result["status"] == "applied" and len(remote.enqueued) == 1


def test_delivery_stops_at_attempt_limit_without_claiming_rejection(monkeypatch):
    remote = DeliveryApi()
    delivery = delivery_stream(monkeypatch, remote, {})
    result = delivery.deliver_interval(
        remote, registration().dev_eui, 7, 60, application_id="app", attempts=2, receipt_timeout=10
    )
    assert result["status"] == "unresolved" and result["reason"] == "receipt_timeout"
    assert len(remote.enqueued) == 2


def test_recorded_application_receipt_is_returned_without_requeue(monkeypatch, tmp_path):
    remote = DeliveryApi()
    delivery = delivery_stream(monkeypatch, remote, {1: [receipt()]})
    kwargs = {"application_id": "app", "state_directory": tmp_path, "receipt_timeout": 10}
    first = delivery.deliver_interval(remote, registration().dev_eui, 7, 60, **kwargs)
    second = delivery.deliver_interval(remote, registration().dev_eui, 7, 60, **kwargs)
    assert first == second and len(remote.enqueued) == 1


def test_mqtt_delivery_ignores_retained_receipts_and_fails_on_disconnect(monkeypatch):
    import paho.mqtt.client as mqtt

    from lorawan_gateway.network.delivery import ApplicationEvents
    from lorawan_gateway.sensors.codec import encode_telemetry

    class Client:
        def __init__(self, *args, **kwargs):
            assert kwargs["reconnect_on_failure"] is False

        def connect(self, host, port, keepalive):
            self.on_connect(self, None, None, SimpleNamespace(is_failure=False), None)

        def subscribe(self, topic, qos):
            self.on_subscribe(self, None, 1, [SimpleNamespace(is_failure=False)], None)
            return mqtt.MQTT_ERR_SUCCESS, 1

        def loop_start(self):
            pass

        def loop_stop(self):
            pass

        def disconnect(self):
            self.on_disconnect(self, None, None, None, None)

    monkeypatch.setattr(mqtt, "Client", Client)
    monkeypatch.delenv("LWG_MQTT_USERNAME", raising=False)
    payload = encode_telemetry("temperature", 1, 2000, 7)
    message = SimpleNamespace(
        topic="application/app/device/0011223344556677/event/up",
        payload=json.dumps({"fPort": 10, "data": base64.b64encode(payload).decode()}).encode(),
        retain=True,
    )
    with ApplicationEvents("app", host="localhost", port=1883) as events:
        events.client.on_message(None, None, message)
        assert events.next(0) is None
        message.retain = False
        events.client.on_message(None, None, message)
        assert events.next(0)["applied_command_id"] == 7
        events.client.on_disconnect(None, None, None, None, None)
        with pytest.raises(ConnectionError, match="disconnected"):
            events.next(0)
