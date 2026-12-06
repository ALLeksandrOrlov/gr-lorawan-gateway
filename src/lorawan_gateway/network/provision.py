"""Idempotent provisioning through ChirpStack's official gRPC API.

Existing identities, root keys and device sessions are never replaced. A
configuration mismatch is reported for the operator to resolve deliberately.
"""

import json
import os
from pathlib import Path

import grpc
from chirpstack_api import api, common

from .config import DeviceRegistration, hex_identifier
from .stack import private_json

DEFAULT_GATEWAY_ID = "a84041ffff000001"
DEFAULT_ENDPOINT = "127.0.0.1:18080"

# The network service and the MCU use the same compact sensor wire format.
# This decoder makes values readable in ChirpStack without teaching the gateway
# any application payload semantics.
PAYLOAD_DECODER = """
function decodeUplink(input) {
  var b = input.bytes;
  if (input.fPort !== 10) return {data: {raw: b}};
  if (b.length !== 14 || b[0] !== 1 || b[1] < 1 || b[1] > 3)
    return {errors: ["Invalid sensor telemetry"]};
  function u32(i) { return b[i]*16777216 + b[i+1]*65536 + b[i+2]*256 + b[i+3]; }
  var raw = u32(6); if (raw >= 2147483648) raw -= 4294967296;
  return {data: {version: 1, model: ["", "temperature", "counter", "contact"][b[1]],
    sequence: u32(2), value_raw: raw, value: b[1] === 1 ? raw/100 : raw,
    unit: ["", "°C", "count", "state"][b[1]], applied_command_id: u32(10)}};
}
""".strip()


class ChirpStackClient:
    """Bounded authenticated API calls; mutations are not automatically retried."""

    def __init__(self, endpoint=DEFAULT_ENDPOINT, token=None, *, ca_file=None, timeout=10):
        if ca_file:
            credentials = grpc.ssl_channel_credentials(Path(ca_file).read_bytes())
            self.channel = grpc.secure_channel(endpoint, credentials)
        else:
            self.channel = grpc.insecure_channel(endpoint)
        self.metadata = [] if token is None else [("authorization", f"Bearer {token}")]
        self.clients = {}
        self.timeout = timeout

    def call(self, service, method, request):
        if service not in self.clients:
            self.clients[service] = getattr(api, f"{service}ServiceStub")(self.channel)
        return getattr(self.clients[service], method)(request, metadata=self.metadata, timeout=self.timeout)

    def close(self):
        self.channel.close()


def authenticated_client(
    state_directory, endpoint=DEFAULT_ENDPOINT, *, ca_file=None, create_api_key=True, timeout=10
):
    """Load a private API token, or bootstrap one using the local admin account.

    A deployment can supply CHIRPSTACK_API_TOKEN instead. Existing token files
    are bound to their endpoint, preventing accidental use on another server.
    """
    directory = Path(state_directory)
    token = os.environ.get("CHIRPSTACK_API_TOKEN")
    if token:
        return ChirpStackClient(endpoint, token, ca_file=ca_file, timeout=timeout)
    token_path = directory / "api-token.json"
    if token_path.exists():
        saved = json.loads(token_path.read_text())
        if saved["endpoint"] != endpoint:
            raise ValueError("API token belongs to a different endpoint; use a separate state directory")
        return ChirpStackClient(endpoint, saved["token"], ca_file=ca_file, timeout=timeout)
    client = ChirpStackClient(endpoint, ca_file=ca_file, timeout=timeout)
    try:
        login = client.call(
            "Internal",
            "Login",
            api.LoginRequest(
                email=os.environ.get("CHIRPSTACK_ADMIN_EMAIL", "admin"),
                password=os.environ.get("CHIRPSTACK_ADMIN_PASSWORD", "admin"),
            ),
        )
        client.metadata = [("authorization", f"Bearer {login.jwt}")]
        if not create_api_key:
            return client
        key = client.call(
            "Internal",
            "CreateApiKey",
            api.CreateApiKeyRequest(
                api_key=api.ApiKey(name="gr-lorawan-local", is_admin=True),
            ),
        )
        private_json(token_path, {"endpoint": endpoint, "id": key.id, "token": key.token})
        client.metadata = [("authorization", f"Bearer {key.token}")]
        return client
    except BaseException:
        client.close()
        raise


def _missing(exc):
    return isinstance(exc, grpc.RpcError) and exc.code() == grpc.StatusCode.NOT_FOUND


class Provisioner:
    """Create a network application once; subsequent runs only validate it."""

    def __init__(self, client):
        self.client = client

    def _named(self, service, name, request, resource, field):
        """Find by exact name within a parent, including all result pages."""
        matches = []
        while True:
            response = self.client.call(service, "List", request)
            matches.extend(item for item in response.result if item.name == name)
            if not response.result or request.offset + len(response.result) >= response.total_count:
                break
            request.offset += len(response.result)
        if len(matches) > 1:
            raise ValueError(f"More than one {service} named {name}; select unique names")
        if matches:
            return matches[0].id
        create = getattr(api, f"Create{service}Request")(**{field: resource})
        return self.client.call(service, "Create", create).id

    def _tenant(self):
        name = "gr-lorawan"
        return self._named(
            "Tenant",
            name,
            api.ListTenantsRequest(limit=100),
            api.Tenant(name=name, description="Educational LoRaWAN network", can_have_gateways=True),
            "tenant",
        )

    def _application(self, tenant_id):
        name = "sensor-laboratory"
        return self._named(
            "Application",
            name,
            api.ListApplicationsRequest(limit=100, tenant_id=tenant_id),
            api.Application(name=name, tenant_id=tenant_id),
            "application",
        )

    def _profile(self, tenant_id, device_class):
        # ChirpStack can enable C automatically when the profile supports it.
        # A single combined A/C profile therefore cannot describe an A-only
        # experiment: the chosen endpoint mode needs a matching server profile.
        if device_class not in ("A", "C"):
            raise ValueError("Select Class A or C")
        name = f"RU864-LoRaWAN104-{device_class}"
        profile_id = self._named(
            "DeviceProfile",
            name,
            api.ListDeviceProfilesRequest(limit=100, tenant_id=tenant_id),
            api.DeviceProfile(
                name=name,
                tenant_id=tenant_id,
                region=common.RU864,
                mac_version=common.LORAWAN_1_0_4,
                reg_params_revision=common.RP002_1_0_5,
                region_config_id="ru864",
                supports_otaa=True,
                supports_class_c=device_class == "C",
                class_c_timeout=60,
                uplink_interval=30,
                rx1_delay=5,
                adr_algorithm_id="default",
                flush_queue_on_activate=False,
                payload_codec_runtime=api.JS,
                payload_codec_script=PAYLOAD_DECODER,
            ),
            "device_profile",
        )
        profile = self.client.call(
            "DeviceProfile", "Get", api.GetDeviceProfileRequest(id=profile_id)
        ).device_profile
        if (
            profile.region != common.RU864
            or profile.mac_version != common.LORAWAN_1_0_4
            or not profile.supports_otaa
            or profile.supports_class_c != (device_class == "C")
            or profile.rx1_delay != 5
        ):
            raise ValueError("Existing device profile differs from the requested RU864 class profile")
        return profile_id

    def set_device_class(self, dev_eui, device_class):
        """Select the server profile explicitly, retaining the device's other fields.

        LoRaWAN 1.0.x class selection takes effect in ChirpStack at OTAA join.
        The caller must join again when ``requires_join`` is true and switch
        the endpoint to the same class. This operation does not open USB.
        """
        dev_eui = hex_identifier(dev_eui, 16, "DevEUI")
        if device_class not in ("A", "C"):
            raise ValueError("Select Class A or C")
        response = self.client.call("Device", "Get", api.GetDeviceRequest(dev_eui=dev_eui))
        device = api.Device()
        device.CopyFrom(response.device)
        profile = self.client.call(
            "DeviceProfile", "Get", api.GetDeviceProfileRequest(id=device.device_profile_id)
        ).device_profile
        if profile.region != common.RU864 or profile.mac_version != common.LORAWAN_1_0_4:
            raise ValueError("Class selection requires the educational RU864 LoRaWAN 1.0.4 profile")
        profile_id = self._profile(profile.tenant_id, device_class)
        changed = device.device_profile_id != profile_id
        if changed:
            device.device_profile_id = profile_id
            self.client.call("Device", "Update", api.UpdateDeviceRequest(device=device))
        desired = common.CLASS_C if device_class == "C" else common.CLASS_A
        requires_join = changed or getattr(response, "class_enabled", common.CLASS_A) != desired
        return {
            "dev_eui": dev_eui,
            "device_class": device_class,
            "device_profile_id": profile_id,
            "changed": changed,
            "requires_join": requires_join,
        }

    def _gateway(self, tenant_id, gateway_id):
        try:
            gateway = self.client.call("Gateway", "Get", api.GetGatewayRequest(gateway_id=gateway_id)).gateway
        except grpc.RpcError as exc:
            if not _missing(exc):
                raise
            self.client.call(
                "Gateway",
                "Create",
                api.CreateGatewayRequest(
                    gateway=api.Gateway(
                        gateway_id=gateway_id,
                        name="GNU Radio SDR gateway",
                        tenant_id=tenant_id,
                        stats_interval=30,
                    )
                ),
            )
        else:
            if gateway.tenant_id != tenant_id:
                raise ValueError("Gateway belongs to another tenant")

    def _device(self, registration, application_id, profile_id):
        device = api.Device(
            dev_eui=registration.dev_eui,
            join_eui=registration.join_eui,
            name=registration.name,
            application_id=application_id,
            device_profile_id=profile_id,
        )
        try:
            existing = self.client.call("Device", "Get", api.GetDeviceRequest(dev_eui=device.dev_eui)).device
        except grpc.RpcError as exc:
            if not _missing(exc):
                raise
            self.client.call("Device", "Create", api.CreateDeviceRequest(device=device))
        else:
            if (
                existing.application_id != application_id
                or existing.device_profile_id != profile_id
                or existing.join_eui != registration.join_eui
            ):
                raise ValueError(f"Device {device.dev_eui} belongs to a different application or profile")
        self._keys(registration)

    def _keys(self, registration):
        try:
            keys = self.client.call(
                "Device", "GetKeys", api.GetDeviceKeysRequest(dev_eui=registration.dev_eui)
            ).device_keys
        except grpc.RpcError as exc:
            if not _missing(exc):
                raise
            # For LoRaWAN 1.0.x ChirpStack calls the root AppKey 'nwk_key'.
            self.client.call(
                "Device",
                "CreateKeys",
                api.CreateDeviceKeysRequest(
                    device_keys=api.DeviceKeys(
                        dev_eui=registration.dev_eui,
                        nwk_key=registration.app_key,
                        app_key=registration.app_key,
                    )
                ),
            )
        else:
            if keys.nwk_key.lower() != registration.app_key:
                raise ValueError(
                    f"Device {registration.dev_eui} root key differs; existing key was preserved"
                )

    def provision(self, registrations, gateway_id=DEFAULT_GATEWAY_ID):
        registrations = tuple(registrations)
        if not registrations or any(not isinstance(row, DeviceRegistration) for row in registrations):
            raise ValueError("Provision at least one validated device identity")
        if len({row.dev_eui for row in registrations}) != len(registrations):
            raise ValueError("Each DevEUI must occur once")
        gateway_id = hex_identifier(gateway_id, 16, "Gateway ID")
        tenant_id = self._tenant()
        application_id = self._application(tenant_id)
        profiles = {
            kind: self._profile(tenant_id, kind) for kind in sorted({r.device_class for r in registrations})
        }
        self._gateway(tenant_id, gateway_id)
        for registration in registrations:
            self._device(registration, application_id, profiles[registration.device_class])
        return {
            "tenant_id": tenant_id,
            "application_id": application_id,
            "device_profile_ids": profiles,
            "gateway_id": gateway_id,
            "devices": [
                {"name": d.name, "dev_eui": d.dev_eui, "device_class": d.device_class} for d in registrations
            ],
        }
