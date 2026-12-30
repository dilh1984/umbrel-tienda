#!/bin/bash
# Empareja el parlante, conserva el emparejamiento entre reinicios y lo mantiene conectado.
set -u
HOST=/host-bluetooth
COPIA=/data/bluetooth
log() { echo "[parlante] $*"; }
bt() { bluetoothctl "$@" 2>/dev/null | sed 's/\x1b\[[0-9;]*m//g'; }

mkdir -p "$COPIA" /data/mpd/listas "$XDG_RUNTIME_DIR"
chmod 700 "$COPIA" "$XDG_RUNTIME_DIR"

adaptador() { bt list | grep -oE '([0-9A-F]{2}:){5}[0-9A-F]{2}' | head -1; }

# MAC guardada (nombre de la carpeta de respaldo), si existe
guardada() { ls "$COPIA/$AD" 2>/dev/null | grep -E '^([0-9A-F]{2}:){5}[0-9A-F]{2}$' | head -1; }

respaldar() {
  [ -f "$HOST/$AD/$1/info" ] || return 0
  if ! cmp -s "$HOST/$AD/$1/info" "$COPIA/$AD/$1/info"; then
    mkdir -p "$COPIA/$AD/$1"
    cp -p "$HOST/$AD/$1/info" "$COPIA/$AD/$1/info" && log "Emparejamiento respaldado"
  fi
}

restaurar() {
  local mac; mac=$(guardada)
  [ -n "$mac" ] && [ -f "$COPIA/$AD/$mac/info" ] || return 0
  grep -q '^\[LinkKey\]' "$HOST/$AD/$mac/info" 2>/dev/null && return 0
  log "Restaurando el emparejamiento de $mac"
  mkdir -p "$HOST/$AD/$mac"
  chmod 700 "$HOST/$AD" "$HOST/$AD/$mac"
  cp -p "$COPIA/$AD/$mac/info" "$HOST/$AD/$mac/info"
  # bluetoothd solo lee las claves al arrancar
  dbus-send --system --print-reply --dest=org.freedesktop.systemd1 /org/freedesktop/systemd1 \
    org.freedesktop.systemd1.Manager.RestartUnit string:bluetooth.service string:replace >/dev/null \
    || log "No se pudo reiniciar el servicio Bluetooth"
  sleep 6
}

# Los anuncios BLE del parlante ("LE-Bose...") no transportan audio: se descartan.
buscar() {
  bt --timeout 12 scan bredr >/dev/null
  bt devices | sed -n 's/^Device \([0-9A-F:]\{17\}\) \(.*\)$/\1 \2/p' \
    | grep -v ' LE-' | grep -F " $PARLANTE" | head -1 | cut -d' ' -f1
}

emparejar() {
  local mac; mac=$(buscar)
  [ -n "$mac" ] || return 0
  log "Encontrado $mac, emparejando"
  bt --agent NoInputNoOutput --timeout 25 pair "$mac" >/dev/null
  if bt info "$mac" | grep -q 'Paired: yes'; then
    bt trust "$mac" >/dev/null
    log "Emparejado $mac"
    sleep 2
    respaldar "$mac"
  else
    log "No se pudo emparejar; se reintentara"
  fi
}

AD=""
until AD=$(adaptador) && [ -n "$AD" ]; do log "Esperando el adaptador Bluetooth"; sleep 5; done
log "Adaptador $AD"
restaurar

pulseaudio -n -F /etc/parlante/pulse.pa --daemonize=no --exit-idle-time=-1 --disallow-exit --log-target=stderr &
PULSE=$!
for _ in $(seq 20); do [ -S /run/parlante/pulse.sock ] && break; sleep 0.5; done
mpd --no-daemon --stderr /etc/parlante/mpd.conf &
MPD=$!
trap 'kill $MPD $PULSE 2>/dev/null; exit 0' TERM INT

ESTADO=""
while kill -0 $PULSE 2>/dev/null && kill -0 $MPD 2>/dev/null; do
  mac=$(guardada)
  if [ -z "$mac" ]; then
    [ "$ESTADO" = buscando ] || log "Sin emparejar: pon el parlante en modo emparejamiento"
    ESTADO=buscando
    emparejar
  elif bt info "$mac" | grep -q 'Connected: yes'; then
    [ "$ESTADO" = conectado ] || log "Conectado a $mac"
    ESTADO=conectado
    respaldar "$mac"
  else
    [ "$ESTADO" = desconectado ] || log "Desconectado; intentando conectar a $mac"
    ESTADO=desconectado
    bt --timeout 15 connect "$mac" >/dev/null
  fi
  sleep 15 & wait $!
done
log "PulseAudio o MPD se detuvo; reiniciando"
exit 1
