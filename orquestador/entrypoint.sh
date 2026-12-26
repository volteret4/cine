#!/bin/bash
set -euo pipefail

# El descifrado de secretos ahora lo hace el propio tdarr_orchestrator.py al arrancar
# (ver load_secret_env), para que funcione igual vía `docker exec` (Ofelia, pruebas
# manuales) que vía este entrypoint -- aquí solo dejamos listo lo que sops necesita.
export SOPS_AGE_KEY_FILE="/root/.config/age/keys.txt"

: "${RETENTION_DAYS:=30}"
export RETENTION_DAYS

exec "$@"
