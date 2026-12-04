# AmneziaWG is built from source (no prebuilt Linux binaries); it is updated together with the bot.
FROM golang:1.26-bookworm AS awg
RUN git clone --depth 1 https://github.com/amnezia-vpn/amneziawg-go.git /src/go \
    && cd /src/go && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/amneziawg-go . \
    && git clone --depth 1 https://github.com/amnezia-vpn/amneziawg-tools.git /src/tools \
    && make -C /src/tools/src -j"$(nproc)" && cp /src/tools/src/wg /out/awg

FROM python:3.12-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl unzip wget procps iputils-ping tzdata iproute2 iptables \
    && rm -rf /var/lib/apt/lists/*

# Latest Xray at build time. Later updates are installed from the bot into /data/bin.
RUN set -eux; \
    case "$(uname -m)" in \
        x86_64) XARCH=64 ;; \
        aarch64) XARCH=arm64-v8a ;; \
        *) echo "unsupported arch $(uname -m)"; exit 1 ;; \
    esac; \
    mkdir -p /opt/bin; \
    curl -fsSL -o /tmp/xray.zip "https://github.com/XTLS/Xray-core/releases/latest/download/Xray-linux-${XARCH}.zip"; \
    unzip -q /tmp/xray.zip xray geoip.dat geosite.dat -d /opt/bin; \
    rm /tmp/xray.zip; \
    chmod +x /opt/bin/xray; \
    /opt/bin/xray version

COPY --from=awg /out/ /opt/bin/

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY VERSION CHANGELOG.md ./
COPY app ./app
COPY scripts/bench.sh scripts/migration_preview.py ./scripts/

ENV PYTHONUNBUFFERED=1 DATA_DIR=/data
VOLUME /data
CMD ["python", "-m", "app"]
