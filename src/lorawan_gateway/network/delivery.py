"""Bounded application-command delivery, independent of LoRaWAN acknowledgements.

A new queue item is allowed only after an uninterrupted receipt observation and
confirmation that the previous item has left ChirpStack's queue. The command ID
and payload stay unchanged. An uncertain API mutation is never retried.
"""

import fcntl
import json
import math
import os
import queue
import re
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import grpc

from .application import decode_event, enqueue_interval
from .config import hex_identifier
from .stack import private_json


class ApplicationEvents:
    """A live MQTT subscription that fails closed on any observation gap.

    Retained events cannot prove a new delivery. Reconnection is deliberately
    disabled: a missing interval of application events forbids automatic retry.
    """

    def __init__(self, application_id, *, host, port, ca_file=None):
        import paho.mqtt.client as mqtt

        if not isinstance(application_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", application_id):
            raise ValueError("Application ID must be a single MQTT topic component")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("MQTT port must be between 1 and 65535")
        self.host, self.port = host, port
        self.ready = threading.Event()
        self.failure = None
        self.closing = False
        self.events = queue.Queue(maxsize=1024)
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, reconnect_on_failure=False)
        username = os.environ.get("LWG_MQTT_USERNAME")
        if username:
            self.client.username_pw_set(username, os.environ.get("LWG_MQTT_PASSWORD"))
        if ca_file:
            self.client.tls_set(ca_certs=str(ca_file))

        def on_connect(peer, userdata, flags, reason_code, properties):
            if reason_code.is_failure:
                self.failure = "MQTT connection rejected"
                self.ready.set()
                return
            result, _ = peer.subscribe(f"application/{application_id}/device/+/event/+", qos=1)
            if result != mqtt.MQTT_ERR_SUCCESS:
                self.failure = "MQTT subscription failed"
                self.ready.set()

        def on_subscribe(peer, userdata, mid, reason_codes, properties):
            if not reason_codes or any(code.is_failure for code in reason_codes):
                self.failure = "MQTT subscription rejected"
            self.ready.set()

        def on_disconnect(peer, userdata, flags, reason_code, properties):
            if not self.closing:
                self.failure = "MQTT disconnected while awaiting application receipt"
                self.ready.set()

        def on_message(peer, userdata, message):
            if message.retain:
                return
            try:
                event = decode_event(message.topic, bytes(message.payload))
            except ValueError:
                return
            try:
                self.events.put_nowait(event)
            except queue.Full:
                self.failure = "MQTT observation queue overflowed"

        self.client.on_connect = on_connect
        self.client.on_subscribe = on_subscribe
        self.client.on_disconnect = on_disconnect
        self.client.on_message = on_message

    def __enter__(self):
        try:
            self.client.connect(self.host, self.port, keepalive=15)
            self.client.loop_start()
            if not self.ready.wait(10):
                raise TimeoutError("MQTT subscription was not acknowledged")
            self.check()
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *args):
        self.closing = True
        self.client.disconnect()
        self.client.loop_stop()

    def check(self):
        if self.failure:
            raise ConnectionError(self.failure)

    def next(self, timeout):
        deadline = time.monotonic() + timeout
        while True:
            self.check()
            try:
                event = self.events.get(timeout=max(0, min(0.2, deadline - time.monotonic())))
            except queue.Empty:
                if time.monotonic() >= deadline:
                    return None
            else:
                self.check()
                return event


@contextmanager
def _command_record(directory, request):
    """Serialize one command ID and preserve uncertain mutations across restarts."""
    if directory is None:
        yield None, lambda value: None
        return
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{request['dev_eui']}-{request['command_id']}.json"
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = json.loads(path.read_text()) if path.exists() else None
        if previous and previous["request"] != request:
            raise ValueError("This command ID already has different delivery parameters")
        yield previous, lambda value: private_json(path, {"request": request, "result": value})


def _wait_receipt(events, dev_eui, command_id, timeout, emit):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        event = events.next(deadline - time.monotonic())
        if event is None:
            break
        emit(event)
        if event.get("event") != "up" or event.get("dev_eui") != dev_eui:
            continue
        applied = event.get("applied_command_id", 0)
        if applied == command_id:
            return event, "application_receipt"
        if applied > command_id:
            return None, "command_superseded"
    events.check()
    return None, "receipt_timeout"


def _deliver(client, events, request, attempts, receipt_timeout, emit, save, result):
    from chirpstack_api import api

    for number in range(1, attempts + 1):
        # Save the chosen UUID before making the non-idempotent API call. A
        # process crash or lost response leaves an inspectable uncertain item.
        item = {"attempt": number, "queue_item_id": str(uuid.uuid4()), "api_acknowledged": False}
        result["attempts"].append(item)
        result["reason"] = "enqueue_outcome_unknown"
        save(result)
        events.check()
        try:
            queued = enqueue_interval(
                client,
                request["dev_eui"],
                request["command_id"],
                request["interval_seconds"],
                confirmed=request["confirmed"],
                queue_item_id=item["queue_item_id"],
            )
        except grpc.RpcError as exc:
            item["api_error"] = exc.code().name
            return result
        item["api_acknowledged"] = True
        if queued["queue_item_id"] != item["queue_item_id"]:
            result["reason"] = "queue_identity_mismatch"
            return result
        save(result)
        emit({**queued, "attempt": number})
        receipt, reason = _wait_receipt(
            events, request["dev_eui"], request["command_id"], receipt_timeout, emit
        )
        result.update(receipt=receipt, reason=reason)
        if receipt:
            result["status"] = "applied"
            return result
        if reason != "receipt_timeout":
            return result
        # Absence from the queue does not prove delivery. It only establishes
        # that another identical application attempt will not pile up behind it.
        try:
            pending = client.call(
                "Device", "GetQueue", api.GetDeviceQueueItemsRequest(dev_eui=request["dev_eui"])
            )
        except grpc.RpcError as exc:
            result.update(reason="queue_observation_failed", api_error=exc.code().name)
            return result
        events.check()
        if any(entry.id == item["queue_item_id"] for entry in pending.result):
            result["reason"] = "queue_item_still_pending"
            return result
        # An event can arrive while GetQueue is in flight; process it before
        # deciding to create the next queue item.
        for _ in range(1024):
            event = events.next(0)
            if event is None:
                break
            emit(event)
            if event.get("event") == "up" and event.get("dev_eui") == request["dev_eui"]:
                applied = event.get("applied_command_id", 0)
                if applied == request["command_id"]:
                    result.update(status="applied", reason="application_receipt", receipt=event)
                    return result
                if applied > request["command_id"]:
                    result["reason"] = "command_superseded"
                    return result
        else:
            raise ConnectionError("Application event stream exceeded the bounded receipt check")
        item["receipt_timed_out"] = True
        emit({"event": "command_receipt_timeout", "command_id": request["command_id"], **item})
    return result


def deliver_interval(
    client,
    dev_eui,
    command_id,
    interval_seconds,
    *,
    application_id,
    attempts=1,
    receipt_timeout=120.0,
    confirmed=False,
    host="127.0.0.1",
    port=1883,
    ca_file=None,
    output_path=None,
    state_directory=None,
):
    """Send one idempotent command and await its application receipt.

    ``attempts`` bounds new queue items, not server/gateway transmissions.
    ``receipt_timeout`` applies to each acknowledged Enqueue and should cover
    at least two uplinks, their receive windows and scheduling margin. A queue
    item can remain live after this function returns ``unresolved``; it is never
    flushed. The caller must not equate timeout with a rejected command.

    A private state directory makes repeated calls with the same command ID
    return the recorded outcome instead of risking a duplicate uncertain API
    request. Without it, the caller owns persistence and command-ID allocation.
    """
    from ..sensors.codec import encode_interval_command

    dev_eui = hex_identifier(dev_eui, 16, "DevEUI")
    encode_interval_command(command_id, interval_seconds)
    if type(attempts) is not int or not 1 <= attempts <= 10:
        raise ValueError("Delivery attempts must be between 1 and 10")
    if isinstance(receipt_timeout, bool) or not math.isfinite(receipt_timeout) or receipt_timeout <= 0:
        raise ValueError("Receipt timeout must be finite and positive")
    request = {
        "application_id": application_id,
        "dev_eui": dev_eui,
        "command_id": command_id,
        "interval_seconds": interval_seconds,
        "confirmed": confirmed,
    }
    with _command_record(state_directory, request) as (previous, save):
        if previous:
            result = previous["result"]
            if result["status"] != "applied":
                result = {
                    **result,
                    "reason": "previous_delivery_unresolved",
                    "previous_reason": result["reason"],
                }
            return result
        path = Path(output_path) if output_path else None
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)

        def emit(event):
            if path:
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(event, ensure_ascii=False) + "\n")

        result = {
            "status": "unresolved",
            "reason": "observation_interrupted",
            "attempts": [],
            "receipt": None,
            **request,
        }
        try:
            with ApplicationEvents(application_id, host=host, port=port, ca_file=ca_file) as events:
                emit({"event": "application_ready", "application_id": application_id})
                result = _deliver(client, events, request, attempts, receipt_timeout, emit, save, result)
        except (ConnectionError, OSError, TimeoutError) as exc:
            # Preserve the last saved attempt when the observer fails inside
            # _deliver. In-memory callers still receive its queue UUID below.
            result.update(reason="observation_interrupted", detail=str(exc))
        save(result)
        emit({"event": "command_delivery_result", **result})
        return result
