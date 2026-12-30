FROM debian:trixie-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      bluez ca-certificates dbus-bin mpd pulseaudio pulseaudio-module-bluetooth pulseaudio-utils tini \
 && rm -rf /var/lib/apt/lists/*
COPY pulse.pa mpd.conf /etc/parlante/
COPY iniciar.sh /iniciar.sh
ENV XDG_RUNTIME_DIR=/run/parlante HOME=/root
ENTRYPOINT ["/usr/bin/tini", "--", "bash", "/iniciar.sh"]
