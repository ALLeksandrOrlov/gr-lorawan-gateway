# Third-party components

Project-owned code is GPL-3.0-or-later; see [LICENSE](LICENSE). Each dependency
retains its own license and copyright notices. The Python wheel contains this
project's modules and Companion resources. Dependencies are installed separately;
container images additionally contain the software supplied by their base images.

## Network server and application transport

| Component | Selected version | Upstream license and role |
|---|---|---|
| ChirpStack | 4.20.2 | [MIT](https://github.com/chirpstack/chirpstack/blob/v4.20.2/LICENSE); LoRaWAN network/application server |
| ChirpStack Gateway Bridge | 4.1.2 | [MIT](https://github.com/chirpstack/chirpstack-gateway-bridge/blob/v4.1.2/LICENSE); Semtech UDP to gateway MQTT interface |
| Eclipse Mosquitto | 2.0.20 | [EPL-2.0 or EDL-1.0](https://github.com/eclipse-mosquitto/mosquitto/blob/v2.0.20/LICENSE.txt); MQTT broker |
| PostgreSQL | 16.6 | [PostgreSQL License](https://github.com/postgres/postgres/blob/REL_16_6/COPYRIGHT); persistent server data |
| Redis | 7.4.2 | [RSALv2 or SSPLv1](https://github.com/redis/redis/blob/7.4.2/LICENSE.txt); server state/cache |

Redis 7.4.2 uses the upstream source-available dual license shown above; it is
not distributed under the older Redis BSD license. The server deployment follows
the public [ChirpStack Docker example](https://github.com/chirpstack/chirpstack-docker)
with project-specific RU864 configuration mounted into the official images.
No ChirpStack server source is copied into this Python package.

## Signal processing

**GNU Radio** is [GPL-3.0-or-later](https://github.com/gnuradio/gnuradio).
It supplies the signal-processing runtime and GNU Radio Companion. The published
gateway image uses Debian's package (3.10.5.1-3 in the verified image); the local
development environment uses 3.10.11.

**gr-lora_sdr**, EPFL / Joachim Tapparel and contributors, provides the LoRa PHY.
The project pins upstream commit `fbbf6ea6684d00363096929c7ef015cabcfaeb6d` from
[tapparelj/gr-lora_sdr](https://github.com/tapparelj/gr-lora_sdr). Its license is
GPL-3.0; individual generated files identify GPL-3.0-or-later. The local patches
in `native/phy/patches/` are GPL-3.0-or-later modifications of that source. Source downloads
retain the upstream license. The gateway container keeps the source and patches
under `/usr/local/share/gr-lora-sdr/`.

**SoapySDR 0.8.1** uses the [Boost Software License 1.0](https://github.com/pothosware/SoapySDR).
The Python adapters call its public stream APIs. Device-specific Soapy modules,
libhackrf and firmware are separate dependencies with their own notices in the
installed environment or Linux distribution packages.

## Development tools

NumPy supplies IQ arrays. pytest, Ruff and build support verification and
packaging; CMake and Ninja build the patched LoRa PHY. Their license notices
remain in the installed distributions.

## Gateway scheduling reference

The Python JIT scheduler follows the timestamped-packet admission and Class C
free-slot scheduling model of **sx1302_hal 2.1.0**, Semtech S.A., commit
`4b42025d1751e04632c0b04160e0d29dbbb222a5`.
The reference sources are
[jitqueue.c](https://github.com/Lora-net/sx1302_hal/blob/4b42025d1751e04632c0b04160e0d29dbbb222a5/packet_forwarder/src/jitqueue.c)
and
[lora_pkt_fwd.c](https://github.com/Lora-net/sx1302_hal/blob/4b42025d1751e04632c0b04160e0d29dbbb222a5/packet_forwarder/src/lora_pkt_fwd.c).
The upstream BSD-3-Clause notice is retained in
`LICENSES/BSD-3-Clause-Semtech.txt`. SDR scheduling uses configurable turnaround
guards and waveform memory limits. Python adapter and application code use the
project's GPL-3.0-or-later license.
