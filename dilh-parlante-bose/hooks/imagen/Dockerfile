FROM debian:trixie-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates gir1.2-glib-2.0 mpd pulseaudio pulseaudio-module-bluetooth pulseaudio-utils python3 python3-gi tini \
 && rm -rf /var/lib/apt/lists/*
COPY pulse.pa mpd.conf /etc/parlante/
COPY app.py index.html /app/
ENV XDG_RUNTIME_DIR=/run/parlante HOME=/root PYTHONUNBUFFERED=1
ENTRYPOINT ["/usr/bin/tini", "--", "python3", "/app/app.py"]
