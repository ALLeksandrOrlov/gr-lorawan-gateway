# gr-lorawan-gateway

## 1. About the project

A software implementation of a LoRaWAN gateway using HackRF One. The project
lets you build a learning setup with a computer and a HackRF instead of buying
a dedicated gateway. It receives sensor messages, forwards them to a network
server, and transmits the server's responses back over the air.

HackRF supplies digital radio samples to GNU Radio, where `gr-lora_sdr` blocks
demodulate LoRa packets. The radio processing chain is generated at startup
from GNU Radio Companion (GRC) flowgraphs. Python forwards packets using
Semtech UDP and schedules downlinks. ChirpStack Gateway Bridge connects the
gateway to the network server.

**The gateway receives only two frequency channels: 868.9 and 869.1 MHz,
with 125 kHz bandwidth, in the RU864 region.** Each channel supports spreading
factors SF7–SF12.

The instructions below build a setup with one gateway and two sensors: deploy
the gateway in Docker, start ChirpStack, register both devices, and connect them
to the network. Then verify message exchange and view each sensor's temperature
chart in ChirpStack.

## 2. Deploying the gateway

You need a computer with **Linux, Git, Docker Engine, and Docker Compose**, plus
a **HackRF One with an antenna for 868–869 MHz**. The commands below assume your
user account can access Docker. Check this first:

```sh
docker info
docker compose version
```

Prebuilt images for `linux/amd64` and `linux/arm64` include all gateway
dependencies. No registry login or local build is required.

Attach the antenna and connect HackRF directly to the Linux host over USB.
Close any other software using HackRF, then run:

```sh
git clone https://github.com/ALLeksandrOrlov/gr-lorawan-gateway.git
cd gr-lorawan-gateway
docker compose -f deployment/gateway/compose.yaml pull
docker compose -f deployment/gateway/compose.yaml up -d
docker compose -f deployment/gateway/compose.yaml logs -f gateway
```

Wait for `gateway_ready`, then press Ctrl+C to stop following the log.
The container keeps running. Until ChirpStack is started, `network_unavailable`
and `ack_timeout` messages are expected.

**Run all remaining commands from the `gr-lorawan-gateway` directory.**
The defaults are ready for the first run. They are defined in
[configs/gateway.toml](configs/gateway.toml): gateway ID `a84041ffff000001`
and server address `127.0.0.1:1700`. After editing this file, apply the settings
with:

```sh
docker compose -f deployment/gateway/compose.yaml restart gateway
```

<details>
<summary>If the gateway does not start</summary>

Stop the gateway and check access to HackRF using the utility in the image:

```sh
docker compose -f deployment/gateway/compose.yaml stop gateway
docker compose -f deployment/gateway/compose.yaml run --rm --no-deps \
  --entrypoint hackrf_info gateway
```

If the device is busy, close other SDR applications. Also check
`lsmod | grep '^hackrf'`: the Linux `hackrf` kernel module may be holding the
USB interface. If it is loaded, run `sudo modprobe -r hackrf` and check again.

After resolving the problem or reconnecting USB, recreate the container:

```sh
docker compose -f deployment/gateway/compose.yaml up -d --force-recreate gateway
```

</details>

## 3. Testing the gateway

Deploy ChirpStack on the same computer, then connect two temperature sensors
and verify their messages and charts.

### 3.1. Deploying ChirpStack

First, create a file containing the database password and the secret used
to sign API tokens:

```sh
mkdir -p results/network
docker run --rm --user "$(id -u):$(id -g)" \
  -v "$PWD/results/network:/state" \
  ghcr.io/alleksandrorlov/gr-lorawan-gateway:latest \
  network --state-directory /state init
```

Keep the generated `results/network/stack.env` file for subsequent runs.
Now start the server:

```sh
docker compose --env-file results/network/stack.env \
  -f deployment/chirpstack/compose.yaml up -d

docker compose --env-file results/network/stack.env \
  -f deployment/chirpstack/compose.yaml ps
```

Compose downloads the official images and starts five services: ChirpStack,
Gateway Bridge, PostgreSQL, Redis, and the Mosquitto MQTT broker. Wait until
all containers are running and PostgreSQL and Redis report `healthy`.
Data is stored in Docker volumes and survives restarts.

On the same computer, open [http://127.0.0.1:18080](http://127.0.0.1:18080).
The initial username and password are `admin` / `admin`; change the password
in your user profile. Then use the web interface:

1. Under **Network Server → Tenants → Add tenant**, create a tenant named
   `lab`, for example. Enable **Tenant can have gateways** and click **Submit**.
2. Within that tenant, open **Gateways** and add a gateway named `hackrf`
   with Gateway ID `a84041ffff000001`. Leave the other fields at their defaults.
3. Wait for gateway statistics to arrive. The gateway should become **Online**,
   with region **RU864** and region configuration **ru864** shown in the list.

### 3.2. Connecting two sensors

Use **two Class A LoRaWAN temperature sensors for RU864 with OTAA activation**.
For each sensor, obtain its DevEUI (device identifier), AppKey, LoRaWAN version,
and regional parameters revision from the manufacturer's documentation.
The setup has been tested with LoRaWAN 1.0.4; a device using another version
needs a matching profile. LoRaWAN 1.1 also requires an NwkKey and separate
compatibility testing.

For a commercial sensor, obtain a ChirpStack-compatible payload decoder from
its manufacturer and add it under **Payload codec** in the device profile.
The decoder turns payload bytes into measurements; section 3.3 covers its
installation. **No changes to the gateway code or radio processing chain are
needed for a compatible sensor.**

Within the tenant you created:

1. Under **Tenant → Device Profiles**, create a profile with a name of your
   choice. Set **Region: RU864**, **Region configuration: RU864 educational
   network** (configuration `ru864`), and the LoRaWAN version and regional
   parameters revision specified by the sensor manufacturer. On the
   **Join (OTAA / ABP)** tab, enable **Device supports OTAA**. Leave Class B
   and Class C support disabled. Keep **RX1 Delay** at `0` to use the server
   setting. Leave **Payload codec** set to **None** and click **Submit**.
2. Under **Applications**, create one application named `sensors` for both
   devices. Click **Add device**, enter `temperature` as the name and the first
   sensor's DevEUI. For **Device profile**, select **Tenant → your profile name**.
   If you fill in **Join EUI**, use the value configured on the sensor.
3. On the device's **OTAA keys** tab, enter its AppKey in **Application key**
   and click **Submit**. DevEUI has 16 hexadecimal characters; AppKey has 32.
   Copy them from the sensor's settings or documentation.
4. Using the sensor's own application, USB interface, or menu, select RU864
   and **only the 868.9 and 869.1 MHz channels with 125 kHz bandwidth**.
   If the data rate can be selected, use **DR5 / SF7** for the first test.
   If the sensor previously belonged to another network, reset its network
   settings following the manufacturer's instructions so it performs a new
   OTAA activation.
5. In the same `sensors` application, click **Add device** again and register
   the second sensor as `temperature-2`. Enter its DevEUI and profile, then
   configure its key and radio channels as in steps 3–4. The two devices must
   have different DevEUIs, and each device's key must match the key stored
   on that sensor. If both sensors use the same LoRaWAN version, regional
   parameters, and payload format, select the same profile. Otherwise, create
   a separate profile for the second sensor as in step 1.

You should now see `temperature` and `temperature-2` under
**Applications → sensors → Devices**. Each device uses both supported frequency
channels; do not assign a separate frequency to each sensor.

If the sensor requires a configurable JoinEUI (AppEUI), you can use
`0000000000000000` for this local setup. If you enter **Join EUI** in ChirpStack,
it must match the sensor.

The server sets RX1, the first receive window, to a five-second delay.
Leave receive-window settings at their defaults on the sensors.

### 3.3. Checking message exchange and charts

Open the gateway's **LoRaWAN frames** page and each device's **Events** page
in separate browser tabs. Start both sensors following their instructions,
then trigger a measurement or wait for their next transmissions. Check that
`up` events appear for both devices.

The **LoRaWAN frames** page should show `JoinRequest`, `JoinAccept`, and then
sensor data packets. On the **Events** page, an `up` event confirms that a
message reached the server application through the gateway. The `data` field
contains the payload in Base64. After configuring the decoder as described
below, measurements appear in the `object` field.

![Gateway hackrf: successful packet reception at 869.1 MHz with SF7](assets/gateway-frames.jpg)

Once reception is working, configure the built-in temperature charts:

1. Open **Payload codec** in the device profile and install the manufacturer's
   decoder. For the test payload shown below, select **JavaScript functions** and
   replace the entire example in the editor with
   [temperature-codec.js](deployment/chirpstack/temperature-codec.js), then click **Submit**.
   This file supports only the payload format used in the illustrated test.
2. Wait for a new message. For this test format, **Events → up → object** will
   contain `temperature` and `unit`. A manufacturer's decoder may use different
   field names; identify the numeric temperature field and its unit.
3. Return to the profile's **Measurements** tab. With **Automatically detect
   measurement keys** enabled, the decoder's fields will appear in the list.
   For the temperature field (`temperature` for the test format), select **Gauge**.
   Set **Measurement name: Temperature, °C** if the value is in degrees Celsius,
   then click **Submit**. Leave other fields as **Unknown / unset** if you do
   not need charts for them.
4. If both sensors share a profile, the decoder and **Measurements** settings
   apply to both. For separate profiles, repeat the configuration for the
   second device using its payload format.
5. Wait for new transmissions from both sensors. Under **Applications → sensors**,
   open `temperature` and `temperature-2` in separate tabs. For each device,
   select **Dashboard → Device metrics → 24h** and click the chart refresh
   button.

In **24h** mode, each point is an hourly average. Allow several hours for a
curve to form. The charts below show a three-hour test using two Heltec V3
boards running DongLoRa with external temperature emulators.

![Sensor temperature: temperature chart in ChirpStack](assets/device-temperature.jpg)

![Sensor temperature-2: temperature chart in ChirpStack](assets/device-temperature-2.jpg)

If the sensor supports commands, test the downlink through its **Queue** tab.
Set **FPort**, enter the command bytes on the **HEX** tab, leave **Is encrypted**
disabled, and click **Enqueue**. Use the manufacturer's documentation for the
port, command payload, and how to verify the result. Class A devices receive
responses after their own transmissions, so wait for the sensor's next message.
Check that the device applies the command or sends a response.

<details>
<summary>If message exchange does not work</summary>

If the gateway does not become active, check its Gateway ID and the server logs:

```sh
docker compose --env-file results/network/stack.env \
  -f deployment/chirpstack/compose.yaml logs --tail 100 chirpstack gateway-bridge
```

If the gateway is active but a sensor cannot join, compare the region, both
frequencies, DevEUI, AppKey, and LoRaWAN version. If `up` events arrive without
measurements, check the decoder. If downlinks are not delivered, inspect the
queue and transmission events:

```sh
docker compose -f deployment/gateway/compose.yaml logs --tail 100 gateway
```

</details>

### 3.4. Stopping and restarting

After testing, stop both components:

```sh
docker compose -f deployment/gateway/compose.yaml stop
docker compose --env-file results/network/stack.env \
  -f deployment/chirpstack/compose.yaml stop
```

To start them again, run the same two commands with `up -d` instead of `stop`.
Gateway and device registrations and keys are preserved. To update the gateway
image, first run `docker compose -f deployment/gateway/compose.yaml pull`,
then start it with `up -d`.

<details>
<summary>Running the server on another computer</summary>

Deploy the server as described in section 3.1 on another Linux host with a copy
of the repository. Before starting it, run `export LWG_BIND_IP=<server_ip>`,
replacing the placeholder with the IP address of its private network interface.
On the gateway computer, set `gateway.server_host` in `configs/gateway.toml`
to that address and restart the gateway.
UDP port 1700 must be reachable between the two computers. The web interface
will be available at the server's address on port 18080. By default, ports
are bound to loopback and are accessible only locally.

</details>

License: [GPL-3.0-or-later](LICENSE). Third-party components and their licenses
are listed in [THIRD_PARTY.md](THIRD_PARTY.md).
