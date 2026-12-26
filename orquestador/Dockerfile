FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    openssh-client \
    rsync \
    sqlite3 \
    curl \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# misma versión de sops que ya usa pepecono (3.13.2)
RUN curl -fsSL -o /usr/local/bin/sops \
    https://github.com/getsops/sops/releases/download/v3.13.2/sops-v3.13.2.linux.amd64 \
    && chmod +x /usr/local/bin/sops

RUN pip install --no-cache-dir requests

# ENV (no entrypoint.sh) para que también esté disponible en sesiones `docker exec`
# (usadas tanto por el job-exec de Ofelia como por pruebas manuales), que no pasan
# por el entrypoint del contenedor.
ENV SOPS_AGE_KEY_FILE=/root/.config/age/keys.txt
ENV PYTHONUNBUFFERED=1

WORKDIR /app
COPY tdarr_orchestrator.py catalogo.py biblioteca.py gestion.py tras_visto.py qbittorrent_api.py web.py entrypoint.sh ssh_config_juegos /app/
COPY web /app/web
RUN chmod +x /app/entrypoint.sh

ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["python3", "tdarr_orchestrator.py"]
