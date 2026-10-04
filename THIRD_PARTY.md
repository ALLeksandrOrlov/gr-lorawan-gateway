# Third-party components

Project code is distributed under GPL-3.0-or-later; see LICENSE. Third-party
components retain their own licenses. Native dependencies and SDR drivers are
installed separately, not bundled into the Python wheel.

- **GNU Radio 3.10.11**: https://github.com/gnuradio/gnuradio — GPL-3.0-or-later.
- **gr-lora_sdr**, EPFL / Joachim Tapparel and contributors:
  https://github.com/tapparelj/gr-lora_sdr — GPL-3.0; individual generated files
  identify GPL-3.0-or-later. Pinned upstream commit:
  `fbbf6ea6684d00363096929c7ef015cabcfaeb6d`.
  TX/RX block composition follows its public APIs and upstream examples. The local
  patch in `patches/gr-lora_sdr-sync-bounds.patch` modifies its GPL-licensed source
  and is provided under GPL-3.0-or-later. Original license stays in the downloaded
  source tree under `.tools`.
- **lrwn**, ChirpStack / Orne Brocaar and contributors:
  https://github.com/chirpstack/chirpstack/tree/v4.19.2/lrwn — MIT.
  Pinned commit `9cebc094436f6bb532656c515db15777b3ca8d23`. Used as a Cargo
  dependency, not a copied or reimplemented protocol codec. Published JoinRequest
  and JoinAccept examples provide known-answer regression values.
- **cryptography** supplies AES for the Class B slot calculation;
  **NumPy** supplies IQ arrays; **pytest** is used for tests.
  These packages retain their upstream licenses in the local environment.

- **SoapySDR** (optional): https://github.com/pothosware/SoapySDR — Boost Software
  License 1.0. The Python RX adapter uses its public device and stream APIs.
  Device-specific Soapy drivers are separate optional dependencies.

The proprietary radio format of Ebyte E32 is not implemented or assumed compatible.
