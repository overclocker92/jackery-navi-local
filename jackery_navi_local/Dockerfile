ARG BUILD_FROM=ghcr.io/home-assistant/base-python:3.13-alpine3.24
FROM ${BUILD_FROM}

RUN apk add --no-cache \
        iproute2 \
        openssl \
    && apk add --no-cache --virtual .build-deps \
        gcc \
        musl-dev \
        python3-dev \
    && pip3 install --no-cache-dir \
        "paho-mqtt>=2.1.0,<3.0.0" \
        "aiohttp>=3.10.0,<4.0.0" \
    && apk del .build-deps

WORKDIR /opt/jackery

COPY app/ /opt/jackery/app/
COPY rootfs/run.sh /run.sh
RUN chmod a+x /run.sh

CMD [ "/run.sh" ]
