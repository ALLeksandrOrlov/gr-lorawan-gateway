# gr-lorawan-gateway

## 1. About the project

A software implementation of a LoRaWAN gateway using HackRF One. The project
lets you build a learning setup with a computer and a HackRF instead of buying
a dedicated gateway. It receives sensor messages, forwards them to a network
server, and transmits the server's responses back over the air.

HackRF converts the radio signal into digital samples. GNU Radio separates
these samples into frequency channels, and blocks from `gr-lora_sdr` demodulate
the LoRa packets. The radio processing chain is defined in GNU Radio Companion
(GRC) flowgraphs, which are compiled into executable code at startup. The Python
control layer forwards packets using the Semtech UDP protocol and schedules
responses. ChirpStack Gateway Bridge connects this protocol to the ChirpStack
network server. Responses follow the reverse path through GNU Radio and HackRF.

**The gateway receives only two frequency channels: 868.9 and 869.1 MHz,
with 125 kHz bandwidth, in the RU864 region.** Each channel has six receive
branches for SF7–SF12. SF, or spreading factor, is a LoRa modulation parameter
that determines symbol duration.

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

The gateway is available as a prebuilt image for `linux/amd64` and `linux/arm64`.
No registry login or local build is required. GNU Radio, the HackRF driver, and
Python are included in the image. These instructions assume a direct USB
connection to Linux; Docker Desktop and USB/IP are outside their scope.

Attach the antenna and connect HackRF to the computer. Close any other software
using HackRF, then run:

```sh
git clone https://github.com/ALLeksandrOrlov/gr-lorawan-gateway.git
cd gr-lorawan-gateway
docker compose -f deployment/gateway/compose.yaml pull
docker compose -f deployment/gateway/compose.yaml up -d
docker compose -f deployment/gateway/compose.yaml logs -f gateway
```

Wait for `gateway_ready`, which means the radio processing chain is running.
Press Ctrl+C to stop following the log; the container will keep running.
Until the server is started, `network_unavailable` and `ack_timeout` messages
are expected: there is no server to respond yet. Connection acknowledgements
will appear after the server setup below.

**Run all remaining commands from the `gr-lorawan-gateway` directory.**
The defaults are ready for the first run. They are defined in
[configs/gateway.toml](configs/gateway.toml): gateway ID `a84041ffff000001`
and server address `127.0.0.1:1700`. After editing this file, apply the settings
with:

```sh
docker compose -f deployment/gateway/compose.yaml restart gateway
```

The container receives access to `/dev/bus/usb`, exposing all USB devices on
the host. The driver discovers HackRF automatically.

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

To test the gateway, you need a LoRaWAN network server and two temperature
sensors. The following steps deploy ChirpStack on the same computer, register
the gateway, and connect both sensors. ChirpStack handles device activation
and makes received data available to applications; the gateway transports
radio packets between the devices and the server.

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

This saves the settings in `results/network/stack.env`. Running the command
again does not change existing values. Keep this file for subsequent runs.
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
   You do not need to select a region in the gateway form. The `pull_ack` events
   in the gateway log confirm communication with Gateway Bridge.

### 3.2. Connecting two sensors

Use **two Class A LoRaWAN temperature sensors for RU864 with OTAA activation**.
OTAA connects a device to the network through a join request and response.
For each sensor, obtain its DevEUI (device identifier), AppKey, LoRaWAN version,
and regional parameters revision from the manufacturer's documentation.
The setup has been tested with LoRaWAN 1.0.4; a device using another version
needs a matching profile. LoRaWAN 1.1 also requires an NwkKey and separate
compatibility testing.

For a commercial sensor, obtain a ChirpStack-compatible payload decoder from
its manufacturer and add it under **Payload codec** in the device profile.
The decoder turns payload bytes into temperature and other measurements;
section 3.3 explains how to install it. **No changes to the gateway code or
radio processing chain are needed**: the gateway forwards LoRaWAN packets
regardless of a compatible sensor's payload format. Without a decoder, packets
can still be received, but measurements will not appear as readable values
or charts.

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

If the sensor requires a JoinEUI (AppEUI), you can use `0000000000000000` for
this local setup without an external Join Server. The **Join EUI** field in
the device form is optional; if filled in, it must match the sensor's setting.
See the ChirpStack documentation on
[connecting devices](https://www.chirpstack.io/docs/chirpstack/use/devices.html)
and [device profiles](https://www.chirpstack.io/docs/chirpstack/use/device-profiles.html).

The server does not add other frequencies and negotiates a five-second delay
for the first receive window (RX1). There is no need to change receive-window
settings manually. The gateway cannot receive sensors on other channels.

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

The screenshots below come from a setup with a separate ChirpStack database:
tenant `lab`, gateway `hackrf`, application `sensors`, and devices `temperature`
and `temperature-2`. The devices are two Heltec V3 boards running DongLoRa;
RadioLib and the temperature emulators run on the computer. Commercial sensors
have not been tested separately.

The **LoRaWAN frames** page shows activation and packet exchange. The received
packet details include `CRC_OK`, frequency `869100000` Hz, bandwidth
`125000` Hz, and SF7.

![Gateway hackrf: successful packet reception at 869.1 MHz with SF7](assets/gateway-frames.jpg)

Once reception is working, configure the built-in temperature charts:

1. Open **Payload codec** in the device profile and install the manufacturer's
   decoder. For this project's emulator, select **JavaScript functions** and
   replace the entire example in the editor with
   [temperature-codec.js](assets/temperature-codec.js), then click **Submit**.
   There must be only one `decodeUplink` function in the editor. This file
   supports only the emulator's payload format.
2. Wait for a new message. For the emulator, **Events → up → object** will
   contain `temperature` and `unit`. A manufacturer's decoder may use different
   field names; identify the numeric temperature field and its unit.
   Existing events are not decoded again.
3. Return to the profile's **Measurements** tab. With **Automatically detect
   measurement keys** enabled, the decoder's fields will appear in the list.
   For the temperature field (`temperature` for the emulator), select **Gauge**.
   Set **Measurement name: Temperature, °C** if the value is in degrees Celsius,
   then click **Submit**. Leave other fields as **Unknown / unset** if you do
   not need charts for them.
4. If both sensors share a profile, the decoder and **Measurements** settings
   apply to both. For separate profiles, repeat the configuration for the
   second device using its payload format.
5. Wait for new transmissions from both sensors. Under **Applications → sensors**,
   open `temperature` and `temperature-2` in separate tabs. For each device,
   select **Dashboard → Device metrics → 24h** and click the chart refresh
   button. The standard interface displays a separate chart for each device.

In **24h** mode, ChirpStack shows an average for each hour, rather than one point
per packet. The charts below were captured after the test on December 6, 2026:
the first sensor ran from 15:59 to 18:59 Moscow time (UTC+3), and the second from
16:08 to 18:59. Each transmitted once per minute. The emulator and ChirpStack
logs confirm reception of all 180 messages from the first sensor and all 171
from the second. Both emulators finished normally.

The charts cover the entire test. The first sensor's 15:00 point also includes
preliminary measurements from that hour. Temperature is simulated on the
computer, while messages travel over the actual radio link. The screenshots
retain the original Russian chart title, which means “Temperature, °C”.

![Sensor temperature: temperature chart in ChirpStack](assets/device-temperature.jpg)

![Sensor temperature-2: temperature chart in ChirpStack](assets/device-temperature-2.jpg)

If the sensor supports commands, test the downlink through its **Queue** tab.
Set **FPort**, enter the command bytes on the **HEX** tab, leave **Is encrypted**
disabled, and click **Enqueue**. Use the manufacturer's documentation for the
port, command payload, and how to verify the result. Class A devices receive
responses after their own transmissions, so wait for the sensor's next message.
A transmission entry in the gateway log alone does not confirm delivery:
check for a change in device state or a response from the device.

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
