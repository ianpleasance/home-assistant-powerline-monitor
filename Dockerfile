# Powerline toolbox: two tools, because TP-Link adapters use two different chip families.
#   open-plc-utils -> Qualcomm Atheros adapters
#   pla-util       -> Broadcom adapters (e.g. TL-PA9020, TL-PA7017)

# ---------------------------------------------------------------- open-plc-utils
FROM debian:13-slim AS build-plc
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
ARG PLC_REPO=https://github.com/qca/open-plc-utils.git
ARG PLC_REF=master
RUN git clone ${PLC_REPO} /src && cd /src && git checkout ${PLC_REF}
WORKDIR /src
# EXTRA_CFLAGS is the Makefile's own hook; -fcommon avoids duplicate-symbol errors on modern GCC.
RUN make -j"$(nproc)" EXTRA_CFLAGS="-fcommon -w" \
    && make install DESTDIR=/out EXTRA_CFLAGS="-fcommon -w"

# ---------------------------------------------------------------- pla-util
FROM debian:13-slim AS build-pla
# Same packages as upstream's own Dockerfile (no --no-install-recommends: GNAT needs them).
RUN apt-get update && apt-get install -y \
        gprbuild gnat git ca-certificates libpcap-dev \
    && rm -rf /var/lib/apt/lists/*
ARG PLA_REPO=https://github.com/serock/pla-util.git
ARG PLA_REF=main
RUN git clone ${PLA_REPO} /pla-util && cd /pla-util && git checkout ${PLA_REF}
WORKDIR /pla-util
RUN gprbuild -p -P pla_util.gpr

# ---------------------------------------------------------------- runtime
FROM debian:13-slim
# Runtime libraries for pla-util (same set as upstream's Dockerfile) plus iproute2 for `ip`.
RUN apt-get update && apt-get install -y --no-install-recommends \
        iproute2 python3 python3-paho-mqtt \
        libgnat-14 libgpg-error0 liblz4-1 libzstd1 liblzma5 libgcrypt20 \
        libcap2 libsystemd0 libpcap0.8t64 libdbus-1-3 libgcc-s1 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build-plc /out/usr/local/bin/ /usr/local/bin/
COPY --from=build-pla /pla-util/bin/pla-util /usr/local/bin/pla-util
COPY probe.sh /usr/local/bin/probe.sh
COPY app/ /app/
RUN chmod +x /usr/local/bin/probe.sh \
    && ldd /usr/local/bin/pla-util | (! grep "not found")

# Runs the monitor. `docker exec powerline-monitor probe.sh br0` still works alongside it.
CMD ["python3", "/app/powerline_monitor.py"]
