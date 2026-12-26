#!/usr/bin/env bash
# Notificación puntual de Telegram para el progreso de extracción de discos Blu-ray.
# Reutiliza el bot/chat ya usado por el flujo tdarr-confirm.
set -a
eval "$(sops --decrypt "${TELEGRAM_SOPS_ENV:?ruta del .env cifrado con TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID}")"
set +a

curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
     -d chat_id="${TELEGRAM_CHAT_ID}" \
     -d text="$1" \
     -d parse_mode="HTML" > /dev/null
