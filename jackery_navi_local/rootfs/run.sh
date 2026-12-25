#!/command/with-contenv bashio
# ==============================================================================
# Jackery Navi 2000 Local — Home Assistant App Entrypoint
# ==============================================================================
set -euo pipefail

if bashio::services.available "mqtt"; then
    MQTT_HOST="$(bashio::services mqtt "host")"
    MQTT_PORT="$(bashio::services mqtt "port")"
    MQTT_USER="$(bashio::services mqtt "username")"
    MQTT_PASSWORD="$(bashio::services mqtt "password")"
    if ! getent hosts "${MQTT_HOST}" >/dev/null 2>&1; then
        bashio::log.info "Host '${MQTT_HOST}' unter host_network nicht auflösbar — nutze 127.0.0.1"
        MQTT_HOST="127.0.0.1"
    fi
    export MQTT_HOST MQTT_PORT MQTT_USER MQTT_PASSWORD
    bashio::log.info "HA MQTT-Service erkannt: ${MQTT_HOST}:${MQTT_PORT} (User: ${MQTT_USER})"
else
    bashio::log.warning "Kein HA MQTT-Service gemeldet — nutze Fallback 127.0.0.1:1883"
    export MQTT_HOST="127.0.0.1"
    export MQTT_PORT="1883"
fi

export PYTHONPATH="/opt/jackery"
export JACKERY_DATA_DIR="/data"

exec python3 -m app.main
