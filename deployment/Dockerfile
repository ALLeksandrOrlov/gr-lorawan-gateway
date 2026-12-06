# syntax=docker/dockerfile:1

ARG PYTHON_IMAGE=python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1

# Build the desktop LoRaWAN stack independently of GNU Radio.
FROM ${PYTHON_IMAGE} AS modem-build
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates cmake make g++ \
    && rm -rf /var/lib/apt/lists/*
COPY native/modem ./native/modem
COPY scripts/build_modem.sh ./scripts/build_modem.sh
RUN sh scripts/build_modem.sh

# The application image manages serial endpoints and network-server APIs.
# It deliberately has no GNU Radio dependency and can run without an SDR.
FROM ${PYTHON_IMAGE} AS app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    LWG_RADIOLIB_LIBRARY=/usr/local/lib/liblorawan_modem.so
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libstdc++6 \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml README.md LICENSE THIRD_PARTY.md ./
COPY LICENSES ./LICENSES
COPY --from=modem-build /app/.tools/modem-build/liblorawan_modem.so /usr/local/lib/liblorawan_modem.so
COPY --from=modem-build /app/.tools/RadioLib-7.8.1/license.txt /usr/local/share/radiolib/license.txt
COPY src ./src
COPY configs ./configs
COPY deployment/chirpstack ./deployment/chirpstack
COPY scripts/container-smoke.py ./scripts/container-smoke.py
# GNU Radio's Debian Python bindings are built against NumPy 1.x. Keep the
# shared image on that ABI so adding the radio layer changes no Python APIs.
RUN python -m pip install --no-cache-dir "numpy==1.26.4" ".[system]" \
    && python -c "from lorawan_gateway.modem.radiolib import load_library; load_library()"
ENTRYPOINT ["lorawan-system"]
CMD ["--help"]

# Build the pinned LoRa implementation and the same patches used on the host.
FROM ${PYTHON_IMAGE} AS phy-build
ARG LORA_REVISION=fbbf6ea6684d00363096929c7ef015cabcfaeb6d
ARG LORA_SHA256=3ad1a919197de59b9bf675cbcd44044f021a3b24ec414ef9794742b6be9b4f95
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONPATH=/usr/lib/python3/dist-packages
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl patch cmake ninja-build g++ pkg-config \
    gnuradio-dev python3-numpy python3-packaging python3-pygccxml \
    && rm -rf /var/lib/apt/lists/*
COPY native/phy/patches ./patches
RUN curl --fail --location --retry 3 \
      "https://github.com/tapparelj/gr-lora_sdr/archive/${LORA_REVISION}.tar.gz" \
      --output /tmp/lora.tar.gz \
    && echo "${LORA_SHA256}  /tmp/lora.tar.gz" | sha256sum --check - \
    && mkdir -p /src/lora \
    && tar -xzf /tmp/lora.tar.gz -C /src/lora --strip-components=1 \
    && for patch_file in /app/patches/gr-lora_sdr-*.patch; do patch -p1 -d /src/lora < "$patch_file"; done \
    && cmake -S /src/lora -B /tmp/lora-build -G Ninja \
       -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/opt/lora-sdr \
       -DPYTHON_EXECUTABLE=/usr/bin/python3 \
       -DGR_PYTHON_DIR=lib/python3.11/site-packages \
       -DENABLE_PYTHON=ON -DENABLE_DOXYGEN=OFF \
    && cmake --build /tmp/lora-build -j 2 \
    && cmake --install /tmp/lora-build

# The gateway package needs the radio runtime and packet-forwarding code.
FROM ${PYTHON_IMAGE} AS gateway-app
WORKDIR /app
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
COPY pyproject.toml README.md LICENSE THIRD_PARTY.md ./
COPY LICENSES ./LICENSES
COPY src ./src
COPY configs ./configs
COPY scripts/container-smoke.py ./scripts/container-smoke.py
RUN python -m pip install --no-cache-dir "numpy==1.26.4" .

# Linux hosts pass the selected HackRF USB device to the gateway container.
FROM ${PYTHON_IMAGE} AS radio-runtime
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONPATH=/opt/lora-sdr/lib/python3.11/site-packages:/usr/lib/python3/dist-packages \
    GRC_BLOCKS_PATH=/opt/lora-sdr/share/gnuradio/grc/blocks \
    LD_LIBRARY_PATH=/opt/lora-sdr/lib
RUN apt-get update && apt-get install -y --no-install-recommends \
    gnuradio python3-soapysdr soapysdr-module-hackrf soapysdr-tools hackrf \
    && rm -rf /var/lib/apt/lists/*

FROM radio-runtime AS gateway
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/opt/lora-sdr/lib/python3.11/site-packages:/usr/local/lib/python3.11/site-packages:/usr/lib/python3/dist-packages
WORKDIR /app
COPY --from=gateway-app /usr/local /usr/local
COPY --from=gateway-app /app /app
COPY --from=phy-build /opt/lora-sdr /opt/lora-sdr
COPY --from=phy-build /src/lora /usr/local/share/gr-lora-sdr/source
COPY native/phy/patches /usr/local/share/gr-lora-sdr/patches
RUN find /opt/lora-sdr/lib -name 'libgnuradio-lora_sdr.so' -printf '%h\n' \
      > /etc/ld.so.conf.d/gr-lora-sdr.conf \
    && ldconfig \
    && python /app/scripts/container-smoke.py
ENTRYPOINT ["lorawan-system"]
CMD ["gateway", "--config", "/app/configs/gateway.toml"]
