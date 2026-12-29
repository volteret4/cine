#!/usr/bin/env python3
"""Orquestador: qBittorrent -> Telegram (categoría/tipo) -> Tdarr -> copia de vuelta -> borrado diferido.


Responsabilidades, todas en el mismo bucle (un solo proceso/contenedor):
  1. Vigilar el fichero "entrante" que escribe telegram-cine-pollo.sh (dentro del contenedor de
     qBittorrent) y, por cada línea nueva, insertar la fila en SQLite + mandar el primer mensaje
     de Telegram con los botones de categoría.
  2. Long-polling de Telegram (getUpdates) para gestionar los callbacks en dos pasos
     (categoría -> tipo) y avanzar el estado.
  3. Copiar a Proxmox (rsync) los archivos ya confirmados, cuando Proxmox esté alcanzable.
  4. Detectar conversiones terminadas en Tdarr (a nivel de filesystem, fichero a fichero,
     así que también terminan los packs) y copiar el resultado a la biblioteca de pepecono
     (pelis/, series/ o documentales/, o Enanos/<tipo>/; con el sufijo « [convertido]»).
     Al elegir Enanos, el original también pasa a Enanos/<tipo>/ (categoría de qBittorrent).
  5. Copiar el convertido a doctrina por Tailscale (Enanos/<tipo>/ o <tipo>/), si DOCTRINA_SSH.
  6. Avisar a Kodi (pepecono) para que actualice su biblioteca cuando cambian los vídeos.

El tipo de contenido sale de la categoría de qBittorrent; Telegram solo pregunta
Enanos/Adultos (y el tipo únicamente si el torrent no tenía categoría conocida). El tipo
deducido se enseña con botones «↪️» para cambiarlo (p. ej. un documental bajado como
pelis/radarr), en el mensaje inicial, en la pregunta de doctrina y en /pendientes.

Notifica por Telegram cada paso del pipeline: descargado (mensaje inicial con botones),
copiado a Proxmox, convertido con Tdarr, copiado de vuelta a pepecono.

Subcomando aparte, disparado por el job-exec de Ofelia (no por este bucle):
  --deferred-delete-once : DELETE_WARN_DAYS antes de que se cumplan RETENTION_DAYS desde la
                            copia, pide confirmación por Telegram; el original solo se borra
                            si se confirma (al llegar la fecha, o en el momento con "Borrar ya").
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

import biblioteca
import tras_visto
import catalogo as cat
from qbittorrent_api import QBittorrentClient, QBittorrentError

# --- secretos: descifrados aquí mismo (no solo en entrypoint.sh), porque `docker exec`
#     (usado tanto para pruebas manuales como por el job-exec de Ofelia) NO pasa por el
#     entrypoint del contenedor y arrancaría con un entorno vacío si dependiéramos de eso ---

def load_secret_env(path: str) -> None:
    result = subprocess.run(
        ["sops", "--decrypt", "--output-type", "dotenv", path],
        capture_output=True, text=True, check=True,
    )
    for line in result.stdout.splitlines():
        if not line.strip() or line.strip().startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":  # como haría el shell
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


for _secret_file in (
    "/run/secrets/telegram.encrypted.env",
    "/run/secrets/qbittorrent.encrypted.env",
):
    if "TELEGRAM_BOT_TOKEN" not in os.environ or "QBIT_WEBUI_PASS" not in os.environ:
        load_secret_env(_secret_file)

if os.path.exists("/data/kodi.encrypted.env"):
    load_secret_env("/data/kodi.encrypted.env")
if os.path.exists("/data/hdo.encrypted.env"):  # HDO_URL y HDO_TOKEN (API key de la cuenta en HD-Olimpo)
    load_secret_env("/data/hdo.encrypted.env")

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
QBIT_WEBUI_USER = os.environ["QBIT_WEBUI_USER"]
QBIT_WEBUI_PASS = os.environ["QBIT_WEBUI_PASS"]
QBIT_WEBUI_URL = os.environ["QBIT_WEBUI_URL"]
RETENTION_DAYS = int(os.environ.get("RETENTION_DAYS", "30"))

DB_PATH = os.environ.get("DB_PATH", "/data/tdarr_queue.db")
INCOMING_FILE = os.environ.get("INCOMING_FILE", "/qbit-appdata/tdarr_incoming.tsv")
CONTAINER_DOWNLOADS_PREFIX = os.environ.get("CONTAINER_DOWNLOADS_PREFIX", "/downloads")
HOST_DOWNLOADS_PREFIX = os.environ.get("HOST_DOWNLOADS_PREFIX", "/mnt/NFS/Pelis")
# Segundo disco (opcional) para lo que no cabe en el primero: su ruta en el host y la misma carpeta vista desde
# qBittorrent. Sus categorías llevan DISCO2_SUFIJO (pelis-2, enanos-series-2...) y lo convertido se ve en la
# biblioteca del primero con un enlace simbólico en la misma ruta relativa: Kodi, Jellyfin y Plex no cambian.
DISCO2_HOST = os.environ.get("DISCO2_HOST", "").rstrip("/")
DISCO2_QBIT = os.environ.get("DISCO2_QBIT", "").rstrip("/")
DISCO2_SUFIJO = "-2"

SSH_HOST = os.environ.get("PROXMOX_SSH_HOST", "juegos")
# ver ssh_config_juegos: /root/.ssh/config (montado desde el host) pertenece a pepe (uid 1000),
# no a root, y ssh se niega a leerlo ("Bad owner...") -- por eso todas las llamadas ssh/rsync
# de aquí usan explícitamente esta config propia, horneada en la imagen y por tanto de root.
SSH_CONFIG = os.environ.get("SSH_CONFIG_PATH", "/app/ssh_config_juegos")
PROXMOX_SRC_DIR = os.environ.get("PROXMOX_SRC_DIR", "/mnt/nas/tdarr/incoming_general")
# Cada motor tiene su carpeta y su biblioteca de Tdarr. PROXMOX_SRC_DIR es la carpeta antigua
# (biblioteca «Pelis», desactivada): de ahí solo se sale eligiendo motor en /pendientes.
PROXMOX_MOTOR_DIR = {
    "cpu": os.environ.get("PROXMOX_CPU_DIR", "/mnt/nas/tdarr/incoming_cpu"),
    "gpu": os.environ.get("PROXMOX_GPU_DIR", "/mnt/nas/tdarr/incoming_gpu"),
}
# Cuatro colas (máquina de juegos, 2026-12-01): misma resolución o bajar a 1080p, cada una en CPU o gráfica.
# «cpu1080» es la biblioteca del 1080 a petición (lo visto en Kodi entra en la misma cola).
# Solo con MOTORES_1080=1: sin la variable, el bot se comporta como antes.
MOTORES_1080 = os.environ.get("MOTORES_1080") == "1"
if MOTORES_1080:
    PROXMOX_MOTOR_DIR["cpu1080"] = os.environ.get("PROXMOX_CPU1080_DIR", "/mnt/nas/tdarr/incoming_1080")
    PROXMOX_MOTOR_DIR["gpu1080"] = os.environ.get("PROXMOX_GPU1080_DIR", "/mnt/nas/tdarr/incoming_1080_gpu")
MOTOR_ETIQUETA = {"cpu": "CPU (x265)", "gpu": "Gráfica", "cpu1080": "CPU → 1080p", "gpu1080": "Gráfica → 1080p",
                  "iso": "ISO con HandBrake"}
# Los ISO de Blu-ray o DVD no se preguntan: ffmpeg no los lee, van solos a la biblioteca «Pollo ISO · HandBrake».
PROXMOX_MOTOR_DIR["iso"] = os.environ.get("PROXMOX_ISO_DIR", "/mnt/nas/tdarr/incoming_iso")
MOTORES_ELEGIBLES = [m for m in PROXMOX_MOTOR_DIR if m != "iso"]
PROXMOX_OUT_DIR = os.environ.get("PROXMOX_OUT_DIR", "/mnt/nas/tdarr/transcoded")

# API de Tdarr en juegos (docker; antes el LXC de Proxmox) -- alcanzable directamente por LAN desde este contenedor
# (sin auth: "auth": false en su config, confirmado al investigar el diseño original)
TDARR_API_URL = os.environ.get("TDARR_API_URL", "http://localhost:8265")

TYPE_DIR = {"serie": "series", "pelicula": "pelis", "documental": "documentales"}

# Categoría de qBittorrent -> tipo de contenido. La categoría ya decide la carpeta
# (pelis/, series/, documentales/), así que Telegram no vuelve a preguntar el tipo.
QBIT_CATEGORY_TYPE = {"pelis": "pelicula", "radarr": "pelicula", "series": "serie", "documentales": "documental"}
# Lo infantil va a Enanos/<tipo>/, con la misma estructura que en doctrina: categorías enanos-<tipo>.
ENANOS_DIR = "Enanos"
ENANOS_PREFIX = "enanos-"
QBIT_CATEGORY_TYPE.update({ENANOS_PREFIX + d: t for t, d in TYPE_DIR.items()})
if DISCO2_HOST:
    QBIT_CATEGORY_TYPE.update({c + DISCO2_SUFIJO: t for c, t in list(QBIT_CATEGORY_TYPE.items())})

# El convertido vuelve a la biblioteca (junto al original, con este sufijo) para que
# Kodi y Jellyfin lo vean ya; el original se borra cuando se confirma por Telegram.
HOST_LIBRARY_BASE = Path(os.environ.get("HOST_LIBRARY_BASE", "/mnt/NFS/Pelis"))
CONVERTED_SUFFIX = " [convertido]"


def library_dir(age: str | None, tipo: str | None, disco2: bool = False) -> Path:
    """Carpeta de la biblioteca: <base>/<tipo>/ o <base>/Enanos/<tipo>/ (base del segundo disco si disco2)."""
    raiz = Path(DISCO2_HOST) if disco2 and DISCO2_HOST else HOST_LIBRARY_BASE
    base = raiz / ENANOS_DIR if age == "enanos" else raiz
    return base / TYPE_DIR.get(tipo or "", "pelis")


def en_disco2(ruta) -> bool:
    return bool(DISCO2_HOST) and str(ruta or "").startswith(DISCO2_HOST + "/")


def enlazar_en_biblioteca(real: Path) -> Path:
    """Lo del segundo disco, visto desde la biblioteca de siempre: enlace simbólico en la misma ruta relativa.
    Da la ruta del enlace (o la misma si ya está en el primer disco)."""
    if not en_disco2(real):
        return real
    enlace = HOST_LIBRARY_BASE / Path(real).relative_to(DISCO2_HOST)
    enlace.parent.mkdir(parents=True, exist_ok=True)
    if enlace.is_symlink():
        enlace.unlink()
    if not enlace.exists():
        enlace.symlink_to(real)
    return enlace


def borrar_enlazado(ruta: Path) -> None:
    """Borra un fichero de la biblioteca; si es un enlace al segundo disco, también lo enlazado."""
    real = Path(os.path.realpath(ruta))
    ruta.unlink(missing_ok=True)
    if real != ruta and en_disco2(real):
        real.unlink(missing_ok=True)


def qbit_age(categoria: str | None) -> str | None:
    return "enanos" if (categoria or "").startswith(ENANOS_PREFIX) else None


DELETE_WARN_DAYS = int(os.environ.get("DELETE_WARN_DAYS", "3"))

# Copia extra a doctrina por Tailscale, con la estructura que ya tiene su disco:
# enanos -> <base>/Enanos/<tipo>/, adultos -> <base>/<tipo>/. Vacío = desactivado.
# El usuario es «familia»: el disco NTFS está montado con uid=1000 y solo él puede escribir.
DOCTRINA_SSH = os.environ.get("DOCTRINA_SSH", "")          # p. ej. usuario@100.x.y.z (Tailscale)
DOCTRINA_BASE = os.environ.get("DOCTRINA_BASE", "/mnt/NFS")
DOCTRINA_AGE_DIR = {"enanos": ENANOS_DIR, "adultos": ""}
# Puerto 22 = Tailscale SSH (autentica por nodo, según la política del tailnet).
# Otro puerto (p. ej. el OpenSSH de doctrina) = clave normal en DOCTRINA_KEY.
# -F /dev/null: el ~/.ssh/config montado es de pepe y ssh (como root) lo rechaza.
DOCTRINA_PORT = os.environ.get("DOCTRINA_PORT", "22")
DOCTRINA_KEY = os.environ.get("DOCTRINA_KEY", "")
DOCTRINA_SSH_OPTS = [
    "-F", "/dev/null", "-p", DOCTRINA_PORT,
    "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
    "-o", "StrictHostKeyChecking=accept-new",
    "-o", f"UserKnownHostsFile={os.path.dirname(DB_PATH)}/known_hosts_doctrina",
] + (["-i", DOCTRINA_KEY, "-o", "IdentitiesOnly=yes"] if DOCTRINA_KEY else [])

VIDEO_EXTS = ("mkv", "mp4", "avi", "m4v", "mov", "ts", "m2ts", "wmv", "mpg", "mpeg", "webm", "iso")
STUCK_DAYS = 7  # en Proxmox sin convertirse este tiempo -> aviso (una vez)

# etiqueta corta para /pendientes; solo cubre estados no terminales (quedan fuera
# 'declined' y 'deleted' a propósito, y 'converted' porque el código nunca lo usa:
# check_conversions salta directo a 'copied_back')
PENDING_STATUS_LABEL = {
    "pending_category": "🕐 esperando categoría (enanos/adultos) en Telegram",
    "pending_type": "🕐 esperando tipo (serie/película/documental) en Telegram",
    "queued_tdarr": None,  # se resuelve aparte, según tdarr_src_path
    "copied_back": None,  # se resuelve aparte, según delete_after
    "error": "⚠️ en error",
}

TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"

PROXMOX_SYNC_INTERVAL = 60  # cadencia del hilo de fondo: sync a Proxmox + check de conversiones


# --- sqlite ---

def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    biblioteca.tabla(conn)
    # columnas añadidas después del diseño original (migración idempotente)
    existing = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
    for column, ddl in (
        ("synced_at", "TIMESTAMP"),                       # cuándo se copió a juegos
        ("doctrina_synced", "INTEGER NOT NULL DEFAULT 0"),
        ("delete_warned", "INTEGER NOT NULL DEFAULT 0"),
        ("delete_confirmed", "INTEGER NOT NULL DEFAULT 0"),
        ("motor", "TEXT"),                                # cpu (x265) o gpu (gráfica); NULL = sin elegir
        ("motor_asked", "INTEGER NOT NULL DEFAULT 0"),
        ("doctrina_req", "INTEGER NOT NULL DEFAULT 0"),   # enviar a doctrina el original (sin convertir)
    ):
        if column not in existing:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {column} {ddl}")
    conn.commit()
    return conn


def get_meta(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()


def touch(conn: sqlite3.Connection, job_id: int, **fields) -> None:
    fields["updated_at"] = "datetime('now')"
    set_clause = ", ".join(
        f"{k}=datetime('now')" if v == "datetime('now')" else f"{k}=?"
        for k, v in fields.items()
    )
    values = [v for v in fields.values() if v != "datetime('now')"]
    conn.execute(f"UPDATE jobs SET {set_clause} WHERE id=?", (*values, job_id))
    conn.commit()


# --- /espacio: espacio libre en cada equipo ---

ESPACIO_PEPECONO = [  # (nombre, ruta vista desde el contenedor)
    ("sistema", "/data"), ("Pelis", "/mnt/NFS/Pelis"), ("moode", "/espacio/moode"), ("lidarr", "/espacio/lidarr"),
]
ESPACIO_DF = ("df -B1 --output=source,target,size,avail -x tmpfs -x devtmpfs -x overlay -x efivarfs "
              "-x squashfs -x fuse -x nfs -x nfs4 -x cifs 2>/dev/null")
AVISO_LLENO = 0.90


def espacio_linea(nombre: str, total: int, libre: int) -> str:
    usado = (total - libre) / total if total else 0
    aviso = " ⚠️" if usado >= AVISO_LLENO else ""
    return f"  • {nombre}: {fmt_size(libre) or '0 B'} libres de {fmt_size(total)} ({usado * 100:.0f} % lleno){aviso}"


def espacio_df(salida: str) -> list[str]:
    lineas, vistos = [], set()
    for fila in salida.splitlines()[1:]:
        partes = fila.rsplit(None, 2)
        if len(partes) != 3 or not (partes[1].isdigit() and partes[2].isdigit()):
            continue
        origen, _, destino = partes[0].strip().partition(" ")
        destino = destino.strip()
        if origen in vistos or destino.startswith(("/boot", "/efi", "/run", "/sys", "/etc")):
            continue
        vistos.add(origen)
        nombre = "sistema" if destino == "/" else destino.removeprefix("/mnt/")
        lineas.append(espacio_linea(nombre, int(partes[1]), int(partes[2])))
    return lineas


def espacio_remoto(cmd: list[str]) -> list[str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
    except subprocess.TimeoutExpired:
        return ["  (no responde)"]
    # df devuelve 1 si algún punto de montaje no se puede leer, pero da el resto
    return espacio_df(r.stdout) or ["  (no responde)"]


def build_space_report() -> str:
    texto = ["💾 Espacio libre", "", "pepecono"]
    for nombre, ruta in ESPACIO_PEPECONO:
        try:
            st = os.statvfs(ruta)
        except OSError:
            continue
        texto.append(espacio_linea(nombre, st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize))
    equipos = [("juegos", ["ssh", "-F", SSH_CONFIG, "-o", "ConnectTimeout=10", SSH_HOST, ESPACIO_DF])]
    if DOCTRINA_SSH:
        equipos.append(("doctrina", ["ssh", *DOCTRINA_SSH_OPTS, DOCTRINA_SSH, ESPACIO_DF]))
    with ThreadPoolExecutor(len(equipos)) as pool:
        for (nombre, _), lineas in zip(equipos, pool.map(lambda e: espacio_remoto(e[1]), equipos)):
            texto += ["", nombre, *lineas]
    return "\n".join(texto)


def cmd_espacio(conn: sqlite3.Connection) -> None:
    send_notification(build_space_report())


# --- tamaños ---

def fmt_size(n: int | float | None) -> str:
    """Bytes -> «4,3 GB» (vacío si no se sabe)."""
    if not n:
        return ""
    for unidad in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unidad == "TB":
            return (f"{n:.0f} {unidad}" if unidad in ("B", "KB", "MB") else f"{n:.1f} {unidad}").replace(".", ",")
        n /= 1024
    return ""


def path_size(path: str | os.PathLike | None) -> int | None:
    """Tamaño de un fichero o de una carpeta entera (packs). None si ya no existe."""
    if not path:
        return None
    p = Path(path)
    try:
        if p.is_file():
            return p.stat().st_size
        if p.is_dir():
            return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
    except OSError:
        pass
    return None


_qbit_sizes: dict = {"t": 0.0, "sizes": {}}


def qbit_size(info_hash: str) -> int | None:
    """Tamaño según qBittorrent (por si la ruta guardada ya no existe). Caché de 60 s."""
    if time.time() - _qbit_sizes["t"] > 60:
        try:
            client = QBittorrentClient(QBIT_WEBUI_URL, QBIT_WEBUI_USER, QBIT_WEBUI_PASS)
            _qbit_sizes["sizes"] = {t.get("hash"): t.get("size") for t in client.list_completed_torrents()}
        except Exception as exc:
            print(f"[tamaños] qBittorrent no responde: {exc}", file=sys.stderr)
        _qbit_sizes["t"] = time.time()
    return _qbit_sizes["sizes"].get(info_hash)


def job_size(row: sqlite3.Row) -> str:
    """Tamaño del original y, si ya existe, del convertido: «12,1 GB → 3,4 GB (−72 %)»."""
    orig = path_size(row["content_path"]) or qbit_size(row["info_hash"])
    conv = path_size(row["tdarr_out_path"]) if row["status"] in ("copied_back", "deleted") else None
    if orig and conv:
        return f"{fmt_size(orig)} → {fmt_size(conv)} ({(conv - orig) / orig * 100:+.0f} %)".replace("-", "−")
    return fmt_size(orig or conv)


def con_peso(nombre: str, peso: str) -> str:
    return f"{nombre} ({peso})" if peso else nombre


# --- telegram ---

def tg_call(method: str, **params) -> dict:
    try:
        resp = requests.post(f"{TELEGRAM_API}/{method}", data=params, timeout=30)
        resp.raise_for_status()
    except requests.RequestException as e:
        # El mensaje lleva la URL, y en ella va el token: que no llegue a los logs
        raise type(e)(str(e).replace(TELEGRAM_BOT_TOKEN, "<token>"), response=e.response) from None
    data = resp.json()
    if not data.get("ok"):
        print(f"[telegram] {method} error: {data}", file=sys.stderr)
    return data


TIPO_BOTON = {"serie": "📺 Serie", "pelicula": "🎬 Película", "documental": "📽️ Documental"}


def botones_cambiar_tipo(prefijo: str, actual: str | None) -> list[dict]:
    """Fila de botones para corregir el tipo que dio la categoría de qBittorrent
    (p. ej. un documental bajado como «pelis» o por Radarr). callback_data = <prefijo><tipo>."""
    return [{"text": f"↪️ {t}", "callback_data": f"{prefijo}{v}"} for v, t in TIPO_BOTON.items() if v != actual]


def category_prompt(job_id: int, torrent_name: str, peso: str = "", age: str | None = None,
                    tipo: str | None = None) -> tuple[str, dict]:
    edades = [("👶 Enanos", "enanos"), ("🧑 Adultos", "adultos")]
    if age:  # ya lo dijo la categoría de qBittorrent
        edades = [("✅ Convertir (Enanos)", age)]
    filas = [
        [{"text": t, "callback_data": f"tdarr:{job_id}:cat:{e}"} for t, e in edades],
        [{"text": "❌ No convertir", "callback_data": f"tdarr:{job_id}:no"}],
    ]
    texto = f"🎬 Completado: {con_peso(torrent_name, peso)}"
    if tipo in TYPE_DIR:  # el tipo no se vuelve a preguntar: se enseña y se puede cambiar
        texto += f"\nVa a {TYPE_DIR[tipo]}/ ({TIPO_BOTON[tipo]}). Si no es eso, cámbialo abajo."
        filas.append(botones_cambiar_tipo(f"tdarr:{job_id}:tipo:", tipo))
    return f"{texto}\n\n¿Convertir con Tdarr?", {"inline_keyboard": filas}


def send_category_prompt(job_id: int, torrent_name: str, peso: str = "", age: str | None = None,
                         tipo: str | None = None) -> tuple[int, int]:
    texto, keyboard = category_prompt(job_id, torrent_name, peso, age, tipo)
    resp = tg_call("sendMessage", chat_id=TELEGRAM_CHAT_ID, text=texto, reply_markup=json.dumps(keyboard))
    msg = resp["result"]
    return msg["chat"]["id"], msg["message_id"]


def edit_to_type_prompt(chat_id: int, message_id: int, job_id: int, category_age: str) -> None:
    keyboard = {
        "inline_keyboard": [[
            {"text": "📺 Serie", "callback_data": f"tdarr:{job_id}:type:serie"},
            {"text": "🎬 Película", "callback_data": f"tdarr:{job_id}:type:pelicula"},
            {"text": "📽️ Documental", "callback_data": f"tdarr:{job_id}:type:documental"},
        ]],
    }
    tg_call(
        "editMessageText",
        chat_id=chat_id,
        message_id=message_id,
        text=f"Categoría: {category_age}\n\n¿Tipo de contenido?",
        reply_markup=json.dumps(keyboard),
    )


def edit_to_final(chat_id: int, message_id: int, text: str) -> None:
    tg_call("editMessageText", chat_id=chat_id, message_id=message_id, text=text)


def send_notification(text: str) -> None:
    tg_call("sendMessage", chat_id=TELEGRAM_CHAT_ID, text=text)


def send_with_keyboard(text: str, keyboard: dict) -> None:
    tg_call("sendMessage", chat_id=TELEGRAM_CHAT_ID, text=text, reply_markup=json.dumps(keyboard))


def send_type_prompt(job_id: int, category_age: str) -> tuple[int, int]:
    """Como edit_to_type_prompt pero como mensaje nuevo (para /pendientes -> reenviar,
    donde no queremos depender de que el mensaje original siga editable)."""
    keyboard = {
        "inline_keyboard": [[
            {"text": "📺 Serie", "callback_data": f"tdarr:{job_id}:type:serie"},
            {"text": "🎬 Película", "callback_data": f"tdarr:{job_id}:type:pelicula"},
            {"text": "📽️ Documental", "callback_data": f"tdarr:{job_id}:type:documental"},
        ]],
    }
    resp = tg_call(
        "sendMessage",
        chat_id=TELEGRAM_CHAT_ID,
        text=f"Categoría: {category_age}\n\n¿Tipo de contenido?",
        reply_markup=json.dumps(keyboard),
    )
    msg = resp["result"]
    return msg["chat"]["id"], msg["message_id"]


def _truncate_label(text: str, limit: int = 45) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


# --- comandos de Telegram: /pendientes y /sinprogramar ---

def _days_since(conn: sqlite3.Connection, column: str, row: sqlite3.Row) -> int:
    julian = conn.execute(
        f"SELECT CAST(julianday('now') - julianday({column}) AS INTEGER) AS d "
        "FROM jobs WHERE id=?",
        (row["id"],),
    ).fetchone()
    return julian["d"]


def build_pending_report(conn: sqlite3.Connection) -> tuple[str, dict | None]:
    rows = conn.execute(
        "SELECT * FROM jobs WHERE status NOT IN ('declined', 'deleted') ORDER BY created_at"
    ).fetchall()
    if not rows:
        return "✅ No hay nada pendiente: la cola está vacía.", None

    lines = [f"📋 {len(rows)} pendiente(s), toca uno para ver qué hacer:"]
    keyboard_rows = []
    for row in rows:
        days = _days_since(conn, "created_at", row)
        edad = "hoy" if days == 0 else f"hace {days}d"

        if row["status"] == "queued_tdarr":
            if row["tdarr_src_path"] is None:
                sub = "🕐 esperando copiar a juegos"
            else:
                sub = "🎞️ convirtiéndose en Tdarr"
        elif row["status"] == "copied_back":
            remaining = conn.execute(
                "SELECT CAST(julianday(delete_after) - julianday('now') AS INTEGER) AS d "
                "FROM jobs WHERE id=?",
                (row["id"],),
            ).fetchone()["d"]
            if remaining is None:
                sub = "✅ copiado, sin fecha de borrado"
            elif remaining <= 0:
                sub = "🗑️ copiado, se borrará en la próxima pasada horaria"
            else:
                sub = f"✅ copiado, se borra el original en {remaining}d"
        else:
            sub = PENDING_STATUS_LABEL.get(row["status"], row["status"])

        peso = job_size(row)
        lines.append(f"• {row['torrent_name']} ({edad}{' · ' + peso if peso else ''})\n  {sub}")
        keyboard_rows.append([{
            "text": _truncate_label(row["torrent_name"]),
            "callback_data": f"pend:{row['id']}:menu",
        }])

    return "\n".join(lines), {"inline_keyboard": keyboard_rows}


def build_unscheduled_report(conn: sqlite3.Connection) -> tuple[str, dict | None]:
    try:
        client = QBittorrentClient(QBIT_WEBUI_URL, QBIT_WEBUI_USER, QBIT_WEBUI_PASS)
        torrents = client.list_completed_torrents()
    except Exception as exc:
        return f"⚠️ No he podido consultar qBittorrent: {exc}", None

    known_hashes = {
        r["info_hash"] for r in conn.execute("SELECT info_hash FROM jobs").fetchall()
    }
    missing = [t for t in torrents if t.get("hash") not in known_hashes]
    if not missing:
        return "✅ No hay descargas completadas sin programar: todas tienen fila en la cola.", None

    lines = [f"❓ {len(missing)} descarga(s) completada(s) sin pasar por el bot, toca una:"]
    keyboard_rows = []
    for t in missing:
        name = t.get("name", "(sin nombre)")
        lines.append(f"• {con_peso(name, fmt_size(t.get('size')))}")
        keyboard_rows.append([{
            "text": _truncate_label(name),
            "callback_data": f"unsched:{t.get('hash')}:menu",
        }])

    return "\n".join(lines), {"inline_keyboard": keyboard_rows}


def cmd_pendientes(conn: sqlite3.Connection) -> None:
    text, keyboard = build_pending_report(conn)
    send_with_keyboard(text, keyboard) if keyboard else send_notification(text)


def cmd_sinprogramar(conn: sqlite3.Connection) -> None:
    text, keyboard = build_unscheduled_report(conn)
    send_with_keyboard(text, keyboard) if keyboard else send_notification(text)


# --- /status: tabla resumen de en qué punto del pipeline está cada cosa ---

def tdarr_processing_basenames() -> set[str]:
    """Nombres base de los archivos que Tdarr tiene AHORA MISMO en un worker activo
    (distingue "procesándose" de "en cola" -- cosa que nuestro propio estado no puede
    saber solo, porque detectamos conversión terminada a nivel de filesystem)."""
    try:
        resp = requests.get(f"{TDARR_API_URL}/api/v2/get-nodes", timeout=10)
        resp.raise_for_status()
        nodes = resp.json()
    except Exception as exc:
        print(f"[status] fallo consultando Tdarr: {exc}", file=sys.stderr)
        return set()

    basenames = set()
    for node in nodes.values():
        for worker in node.get("workers", {}).values():
            file_path = worker.get("file")
            if file_path:
                basenames.add(os.path.basename(file_path))
    return basenames


def _status_section(emoji: str, title: str, items: list[str], limit: int = 8) -> str:
    lines = [f"{emoji} {title}: {len(items)}"]
    for name in items[:limit]:
        lines.append(f"  • {name}")
    if len(items) > limit:
        lines.append(f"  … y {len(items) - limit} más")
    return "\n".join(lines)


def build_status_report(conn: sqlite3.Connection) -> str:
    try:
        client = QBittorrentClient(QBIT_WEBUI_URL, QBIT_WEBUI_USER, QBIT_WEBUI_PASS)
        known_hashes = {r["info_hash"] for r in conn.execute("SELECT info_hash FROM jobs").fetchall()}
        sin_tocar = [
            con_peso(t.get("name", "(sin nombre)"), fmt_size(t.get("size")))
            for t in client.list_completed_torrents()
            if t.get("hash") not in known_hashes
        ]
        sin_tocar_section = _status_section("📥", "En qBittorrent sin tocar", sin_tocar)
    except Exception as exc:
        sin_tocar_section = f"📥 En qBittorrent sin tocar: ⚠️ no disponible ({exc})"

    queued_rows = conn.execute(
        "SELECT * FROM jobs WHERE status='queued_tdarr'"
    ).fetchall()
    processing_basenames = tdarr_processing_basenames()
    en_cola, procesando = [], []
    for row in queued_rows:
        basename = os.path.basename(row["tdarr_src_path"]) if row["tdarr_src_path"] else None
        (procesando if basename and basename in processing_basenames else en_cola).append(
            con_peso(row["torrent_name"], job_size(row)))

    en_pepecono = [
        con_peso(r["torrent_name"], job_size(r))
        for r in conn.execute("SELECT * FROM jobs WHERE status='copied_back'").fetchall()
    ]
    pendientes_borrar = [
        con_peso(r["torrent_name"], fmt_size(path_size(r["content_path"])))
        for r in conn.execute(
            "SELECT * FROM jobs WHERE status='copied_back' AND delete_after <= datetime('now')"
        ).fetchall()
    ]

    return "\n\n".join([
        sin_tocar_section,
        _status_section("🕐", "En cola de Tdarr", en_cola),
        _status_section("🎞️", "Procesándose en Tdarr", procesando),
        _status_section("✅", "En pepecono", en_pepecono),
        _status_section("🗑️", "Pendientes de borrar", pendientes_borrar),
    ])


# --- inventario de los tres servidores: páginas de /status y /catalogo (lógica en catalogo.py) ---

BIBLIOTECA_DIRS = " ".join(f"{a}{d}" for a in ("", ENANOS_DIR + "/") for d in TYPE_DIR.values())
_FIND_VIDEO = "\\( " + " -o ".join(f"-iname '*.{e}'" for e in VIDEO_EXTS) + " \\)"
INVENTARIO_TTL = 300        # s: lo que dura un listado antes de volver a pedirlo
KODI_META_TTL = 1800
POR_PAGINA = 8              # botones de títulos por página en /catalogo


def _find_biblioteca(base: str) -> str:
    return (f"mountpoint -q {shlex.quote(base)} 2>/dev/null || [ -d {shlex.quote(base)}/pelis ] "
            f"|| {{ echo 'disco no montado' >&2; exit 3; }}; cd {shlex.quote(base)} && "
            f"find -L {BIBLIOTECA_DIRS} -type f {_FIND_VIDEO} -printf '%s\\t%p\\n' 2>/dev/null; true")


def _listar(cmd: list[str], timeout: int = 60) -> tuple[list[str], str]:
    """(líneas «tamaño\\truta», error). ssh devuelve 255 si no llega al equipo."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return [], "no responde (tiempo agotado)"
    if r.returncode == 255:
        return [], "no responde"
    if r.returncode != 0:
        return [], (r.stderr.strip().splitlines() or [f"error {r.returncode}"])[-1]
    return r.stdout.splitlines(), ""


def listar_servidor(servidor: str) -> tuple[list[str], str]:
    if servidor == "pepecono":
        return _listar(["sh", "-c", _find_biblioteca(str(HOST_LIBRARY_BASE))])
    if servidor == "doctrina":
        if not DOCTRINA_SSH:
            return [], "desactivado (sin DOCTRINA_SSH)"
        return _listar(["ssh", *DOCTRINA_SSH_OPTS, DOCTRINA_SSH, _find_biblioteca(DOCTRINA_BASE)])
    # proxmox: lo que hay en las carpetas de entrada y salida de Tdarr
    remoto = (f"[ -d {shlex.quote(PROXMOX_OUT_DIR)} ] || {{ echo 'disco no montado' >&2; exit 3; }}; "
              f"cd {shlex.quote(PROXMOX_SHARED)} && find . -mindepth 2 -maxdepth 6 -type f {_FIND_VIDEO} "
              f"-not -path '*tdarr-workDir*' -printf '%s\\t%P\\n' 2>/dev/null; true")
    return _listar(["ssh", "-F", SSH_CONFIG, "-o", "ConnectTimeout=8", SSH_HOST, remoto])


def jobs_por_nombre(conn: sqlite3.Connection) -> dict[str, tuple[str | None, str | None]]:
    """Nombre en juegos -> (edad, tipo), según la cola."""
    res = {}
    for r in conn.execute("SELECT torrent_name, tdarr_src_path, tdarr_out_path, category_age, category_type FROM jobs"):
        for n in (r["torrent_name"], r["tdarr_src_path"], r["tdarr_out_path"]):
            if n:
                nombre = os.path.basename(n.rstrip("/"))
                res[nombre] = res[cat.sin_ext(nombre)] = (r["category_age"], r["category_type"])
    return res


def _imagen_kodi(art: dict) -> str:
    """URL de la carátula: Kodi guarda «image://<url codificada>/»; TMDB en tamaño w500."""
    from urllib.parse import unquote
    for k in ("poster", "keyart", "thumb", "fanart"):
        v = unquote((art or {}).get(k, "").removeprefix("image://").rstrip("/"))
        if v.startswith("http"):
            return v.replace("/t/p/original/", "/t/p/w500/")
    return ""


def _ancho(item: dict) -> int:
    for v in (item.get("streamdetails") or {}).get("video") or []:
        if v.get("width"):
            return v["width"]
    return 0


_kodi_meta: dict = {"t": 0.0, "meta": {}}


def kodi_metadatos() -> dict:
    """(tipo, clave) -> {titulo, anio, argumento, caratula, anchos{ruta: ancho}} desde la biblioteca de Kodi."""
    if not kodi_activo():
        return {}
    if time.time() - _kodi_meta["t"] < KODI_META_TTL and _kodi_meta["meta"]:
        return _kodi_meta["meta"]
    meta: dict = {}

    def clave_de(fichero: str) -> tuple[str, str, str] | None:
        ruta = ruta_local(fichero)
        if ruta is None:
            return None
        e = cat.parse_linea_biblioteca("pepecono", str(HOST_LIBRARY_BASE),
                                       f"0\t{ruta.relative_to(HOST_LIBRARY_BASE)}")
        return (e.tipo, cat.clave(e.item, e.tipo), str(ruta)) if e else None

    def guarda(k, datos, ruta, ancho):
        m = meta.setdefault(k[:2], {**datos, "anchos": {}})
        m["anchos"][ruta] = ancho
        meta.setdefault(("*", k[1]), m)

    try:
        props = ["title", "year", "plot", "art", "file", "streamdetails"]
        for p in kodi_rpc("VideoLibrary.GetMovies", properties=props).get("movies") or []:
            k = clave_de(p["file"])
            if k:
                guarda(k, {"titulo": p.get("title", ""), "anio": str(p.get("year") or ""),
                           "argumento": p.get("plot", ""), "caratula": _imagen_kodi(p.get("art"))}, k[2], _ancho(p))
        series = {s["tvshowid"]: s for s in kodi_rpc(
            "VideoLibrary.GetTVShows", properties=["title", "year", "plot", "art"]).get("tvshows") or []}
        for ep in kodi_rpc("VideoLibrary.GetEpisodes", properties=["file", "tvshowid", "streamdetails"]).get("episodes") or []:
            s, k = series.get(ep.get("tvshowid")), clave_de(ep["file"])
            if s and k:
                guarda(k, {"titulo": s.get("title", ""), "anio": str(s.get("year") or ""),
                           "argumento": s.get("plot", ""), "caratula": _imagen_kodi(s.get("art"))}, k[2], _ancho(ep))
    except (requests.RequestException, ValueError, KeyError) as exc:
        print(f"[catálogo] Kodi no responde: {exc}", file=sys.stderr)
        return _kodi_meta["meta"]
    _kodi_meta.update(t=time.time(), meta=meta)
    return meta


_inventarios: dict[int, cat.Inventario] = {}   # generación -> inventario (los botones llevan la generación)
_inv_estado: dict = {"t": 0.0, "gen": 0}


def inventario(conn: sqlite3.Connection, nuevo: bool = False) -> tuple[int, cat.Inventario]:
    if not nuevo and _inv_estado["gen"] in _inventarios and time.time() - _inv_estado["t"] < INVENTARIO_TTL:
        return _inv_estado["gen"], _inventarios[_inv_estado["gen"]]
    with ThreadPoolExecutor(4) as pool:
        listados = {s: pool.submit(listar_servidor, s) for s in cat.SERVIDORES}
        meta = pool.submit(kodi_metadatos)
        try:
            client = QBittorrentClient(QBIT_WEBUI_URL, QBIT_WEBUI_USER, QBIT_WEBUI_PASS)
            torrents = [t.get("name", "") for t in client.list_completed_torrents()]
        except Exception as exc:
            print(f"[catálogo] qBittorrent no responde: {exc}", file=sys.stderr)
            torrents = []
        jobs = jobs_por_nombre(conn)
        entradas, errores = [], {}
        for s, fut in listados.items():
            lineas, error = fut.result()
            if error:
                errores[s] = error
            for linea in lineas:
                e = (cat.parse_linea_proxmox(PROXMOX_SHARED, linea, jobs) if s == "juegos"
                     else cat.parse_linea_biblioteca(s, str(HOST_LIBRARY_BASE) if s == "pepecono" else DOCTRINA_BASE, linea))
                if e:
                    entradas.append(e)
        inv = cat.Inventario(entradas, torrents, errores, meta.result())
    gen = _inv_estado["gen"] + 1
    _inventarios[gen] = inv
    for viejo in [g for g in _inventarios if g < gen - 4]:
        del _inventarios[viejo]
    _inv_estado.update(t=time.time(), gen=gen)
    return gen, inv


def tg_html(text: str, keyboard: dict | None = None, chat_id=None, message_id=None) -> dict:
    """Manda (o edita, si message_id) un mensaje en HTML. Editar sin cambios da 400: se ignora."""
    params = {"chat_id": chat_id or TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML",
              "disable_web_page_preview": "true"}
    if keyboard:
        params["reply_markup"] = json.dumps(keyboard)
    try:
        if message_id:
            return tg_call("editMessageText", message_id=message_id, **params)
        return tg_call("sendMessage", **params)
    except requests.HTTPError as exc:
        if "not modified" not in (exc.response.text if exc.response is not None else ""):
            print(f"[telegram] fallo HTML: {exc} {exc.response.text if exc.response is not None else ''}",
                  file=sys.stderr)
        return {}


# /status: la primera página es el pipeline; luego una (o más, si no cabe) por servidor.
_status_paginas: dict = {"paginas": [], "secciones": {}}


def construir_status(conn: sqlite3.Connection) -> None:
    paginas = ["📊 <b>Pipeline</b>\n\n" + cat.esc(build_status_report(conn))]
    secciones = {"pipeline": 0}
    try:
        _, inv = inventario(conn, nuevo=True)
        for s in cat.SERVIDORES:
            secciones[s] = len(paginas)
            paginas += [p + "\n\n" + cat.LEYENDA for p in inv.paginas_servidor(s)]
    except Exception as exc:
        traceback.print_exc()
        paginas.append(f"⚠️ No he podido hacer el inventario: {cat.esc(str(exc))}")
    _status_paginas.update(paginas=paginas, secciones=secciones)


def teclado_status(n: int) -> dict:
    total = len(_status_paginas["paginas"])
    b = lambda t, d: {"text": t, "callback_data": f"st:{d}"}
    nav = [b("◀️", (n - 1) % total), b(f"{n + 1}/{total}", "x"), b("▶️", (n + 1) % total)]
    iconos = {"pipeline": "📊", **cat.ICONO_SERVIDOR}
    saltos = [b(("· " if _status_pagina_seccion(n) == s else "") + iconos[s] + " " + s, p)
              for s, p in _status_paginas["secciones"].items()]
    return {"inline_keyboard": [nav, saltos[:2], saltos[2:], [b("🔄 Actualizar", "r")]]}


def _status_pagina_seccion(n: int) -> str:
    actual = "pipeline"
    for s, p in sorted(_status_paginas["secciones"].items(), key=lambda x: x[1]):
        if n >= p:
            actual = s
    return actual


def cmd_status(conn: sqlite3.Connection) -> None:
    tg_call("sendChatAction", chat_id=TELEGRAM_CHAT_ID, action="typing")  # el inventario tarda unos segundos
    construir_status(conn)
    tg_html(_status_paginas["paginas"][0], teclado_status(0))


def handle_status_callback(conn: sqlite3.Connection, callback: dict, parts: list[str]) -> None:
    msg = callback.get("message") or {}
    if parts[1] == "x" or not msg:
        return
    if parts[1] == "r" or not _status_paginas["paginas"]:  # actualizar, o el bot se ha reiniciado
        construir_status(conn)
        n = 0 if parts[1] == "r" else int(parts[1])
    else:
        n = int(parts[1])
    n = min(max(n, 0), len(_status_paginas["paginas"]) - 1)
    tg_html(_status_paginas["paginas"][n], teclado_status(n), msg["chat"]["id"], msg["message_id"])


# /catalogo: servidor -> tipo -> títulos paginados -> ficha (calidad, ficheros, carátula, argumento)

def _btn(t: str, d: str) -> dict:
    return {"text": t, "callback_data": d}


def catalogo_servidores(inv: cat.Inventario) -> tuple[str, dict]:
    filas = []
    for s in (*cat.SERVIDORES, "todos"):
        icono = cat.ICONO_SERVIDOR.get(s, "🌐")
        aviso = " ⚠️" if s in inv.errores else ""
        filas.append([_btn(f"{icono} {s} ({len(inv.filtra(s))}){aviso}", f"cat:s:{s}")])
    errores = "".join(f"\n⚠️ {s}: {cat.esc(e)}" for s, e in inv.errores.items())
    return f"📚 <b>Catálogo</b>: {len(inv.titulos)} títulos. ¿Dónde miro?{errores}", {"inline_keyboard": filas}


def catalogo_tipos(inv: cat.Inventario, srv: str) -> tuple[str, dict]:
    filas = [[_btn(f"{cat.ICONO_TIPO[t]} {cat.NOMBRE_TIPO[t]} ({len(inv.filtra(srv, t))})", f"cat:l:{srv}:{t}:0")]
             for t in cat.TIPOS]
    filas.append([_btn("⬅️ Servidores", "cat:h")])
    return f"📚 <b>{cat.ICONO_SERVIDOR.get(srv, '🌐')} {srv}</b>: ¿qué quieres ver?", {"inline_keyboard": filas}


def catalogo_lista(gen: int, inv: cat.Inventario, srv: str, tipo: str, pagina: int) -> tuple[str, dict]:
    idx = inv.filtra(srv, tipo)
    paginas = max(1, -(-len(idx) // POR_PAGINA))
    pagina = min(max(pagina, 0), paginas - 1)
    trozo = idx[pagina * POR_PAGINA:(pagina + 1) * POR_PAGINA]
    servidor = None if srv == "todos" else srv
    donde = "los tres servidores" if srv == "todos" else srv
    lineas = [f"{cat.ICONO_TIPO[tipo]} <b>{cat.NOMBRE_TIPO[tipo]} en {donde}</b>: {len(idx)} "
              f"(página {pagina + 1}/{paginas})"]
    filas = []
    for i in trozo:
        t = inv.titulos[i]
        nombre = cat.esc(cat.recorta(t.etiqueta, 60))
        q = f" <i>{t.calidades(servidor)}</i>" if t.calidades(servidor) else ""
        lineas.append(f"• {'👶 ' if t.enanos else ''}{'<b>' + nombre + '</b>' if t.resaltado(servidor) else nombre}"
                      f"{q} {t.iconos(servidor)}".rstrip())
        filas.append([_btn(cat.recorta(f"{'👶 ' if t.enanos else ''}{t.etiqueta}"
                                       + (f" · {t.calidades(servidor)}" if t.calidades(servidor) else ""), 60),
                           f"cat:i:{gen}:{i}")])
    if paginas > 1:
        filas.append([_btn("◀️", f"cat:l:{srv}:{tipo}:{(pagina - 1) % paginas}"),
                      _btn(f"{pagina + 1}/{paginas}", "cat:x"),
                      _btn("▶️", f"cat:l:{srv}:{tipo}:{(pagina + 1) % paginas}")])
    filas.append([_btn("⬅️ Tipos", f"cat:s:{srv}"), _btn("🔄 Actualizar", f"cat:r:{srv}:{tipo}:{pagina}")])
    if not idx:
        lineas.append("(nada)")
    return "\n".join(lineas), {"inline_keyboard": filas}


def catalogo_ficha(inv: cat.Inventario, i: int) -> None:
    cab, argumento, caratula = inv.ficha(i)
    if caratula:
        pie = cat.ficha_completa(cab, argumento, 1024)
        extra = None
        if pie is None:  # no cabe todo en el pie de la foto: foto con argumento + mensaje con ficheros
            pie, extra = cat.ficha_completa(cab.split("\n")[0], argumento, 1024), cab
        try:
            r = tg_call("sendPhoto", chat_id=TELEGRAM_CHAT_ID, photo=caratula, caption=pie, parse_mode="HTML")
            if r.get("ok"):
                if extra:
                    tg_html(extra)
                return
        except requests.RequestException as exc:
            print(f"[catálogo] carátula {caratula}: {exc}", file=sys.stderr)
    tg_html(cat.ficha_completa(cab, argumento, 4096) or cab[:4000])


def cmd_catalogo(conn: sqlite3.Connection) -> None:
    _, inv = inventario(conn)
    tg_html(*catalogo_servidores(inv))


def handle_catalogo_callback(conn: sqlite3.Connection, callback: dict, parts: list[str]) -> None:
    msg = callback.get("message") or {}
    editar = lambda texto, teclado: tg_html(texto, teclado, msg["chat"]["id"], msg["message_id"])
    accion = parts[1]
    if accion == "x" or not msg:
        return
    if accion == "i":
        gen, i = int(parts[2]), int(parts[3])
        inv = _inventarios.get(gen)
        if inv is None or i >= len(inv.titulos):
            send_notification("⌛ Esa lista ya no está al día: vuelve a abrir /catalogo.")
            return
        catalogo_ficha(inv, i)
        return
    gen, inv = inventario(conn, nuevo=accion == "r")
    if accion == "h":
        editar(*catalogo_servidores(inv))
    elif accion == "s":
        editar(*catalogo_tipos(inv, parts[2]))
    elif accion in ("l", "r") and len(parts) >= 5 and parts[3] in cat.TIPOS:
        editar(*catalogo_lista(gen, inv, parts[2], parts[3], int(parts[4])))


COMMAND_HANDLERS = {
    "/pendientes": cmd_pendientes,
    "/sinprogramar": cmd_sinprogramar,
    "/status": cmd_status,
    "/espacio": cmd_espacio,
    "/catalogo": cmd_catalogo,
}


def handle_message(conn: sqlite3.Connection, message: dict) -> None:
    text = (message.get("text") or "").strip()
    if not text.startswith("/"):
        return
    command = text.split()[0].split("@")[0].lower()  # tolera "/pendientes@MiBot"

    if str(message["chat"]["id"]) != str(TELEGRAM_CHAT_ID):
        return  # bot personal: ignorar cualquier otro chat

    if command == "/start" or command == "/help":
        send_notification(
            "Comandos disponibles:\n"
            "/pendientes — jobs en cola, con botones para actuar sobre cada uno\n"
            "/sinprogramar — descargas sin job, con botones para programarlas o ignorarlas\n"
            "/status — pipeline y, paginado, lo que hay en pepecono, juegos y doctrina\n"
            "/catalogo — explorar pelis, series y documentales de los tres servidores\n"
            "/espacio — espacio libre en pepecono, juegos y doctrina\n"
            "/buscar <título> — buscar en HD-Olimpo y bajar la versión que elijas"
        )
        return

    if command == "/buscar":
        return cmd_buscar(text.split(None, 1)[1].strip() if " " in text else "")

    handler = COMMAND_HANDLERS.get(command)
    if handler is None:
        return
    try:
        handler(conn)
    except Exception:
        print(f"[comando] fallo procesando {command!r}:", file=sys.stderr)
        traceback.print_exc()
        send_notification(f"⚠️ Fallo ejecutando {command}, revisa los logs del orquestador.")


# --- incoming.tsv (lo escribe telegram-cine-pollo.sh dentro del contenedor de qBittorrent) ---

def translate_container_path(container_path: str) -> str:
    if DISCO2_QBIT and (container_path + "/").startswith(DISCO2_QBIT + "/"):
        return DISCO2_HOST + container_path[len(DISCO2_QBIT):]
    if container_path.startswith(CONTAINER_DOWNLOADS_PREFIX):
        return HOST_DOWNLOADS_PREFIX + container_path[len(CONTAINER_DOWNLOADS_PREFIX):]
    return container_path


def qbit_torrent(info_hash: str) -> dict | None:
    try:
        return QBittorrentClient(QBIT_WEBUI_URL, QBIT_WEBUI_USER, QBIT_WEBUI_PASS).torrent_info(info_hash)
    except Exception as exc:
        print(f"[qbit] no se pudo consultar {info_hash}: {exc}", file=sys.stderr)
        return None


def qbit_content_path(info_hash: str) -> str | None:
    """Ruta actual (en el host) del contenido de un torrent, según qBittorrent."""
    info = qbit_torrent(info_hash)
    return translate_container_path(info["content_path"]) if info else None


def resolve_content_path(conn: sqlite3.Connection, row: sqlite3.Row) -> str | None:
    """Devuelve la ruta del contenido de un job, corrigiéndola si el torrent se ha movido
    (p. ej. al cambiar de categoría en qBittorrent). None si ya no se encuentra."""
    path = row["content_path"]
    if path and os.path.exists(path):
        return path
    fresh = qbit_content_path(row["info_hash"])
    if fresh and os.path.exists(fresh):
        touch(conn, row["id"], content_path=fresh)
        return fresh
    return None


def ordenar_carpeta(conn: sqlite3.Connection, job_id: int) -> None:
    """Lleva el torrent a [Enanos/]<tipo>/ cambiando su categoría, si la elegida en Telegram
    (edad o tipo) no coincide con la de qBittorrent: qBittorrent mueve los ficheros y sigue
    compartiéndolos. La ruta del job la corrige resolve_content_path. Por el tipo solo mueve
    torrents con una categoría de las nuestras (QBIT_CATEGORY_TYPE); por Enanos, cualquiera
    (como antes). Sin edad elegida todavía, no hace nada."""
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None or row["category_type"] not in TYPE_DIR or not row["category_age"]:
        return
    try:
        client = QBittorrentClient(QBIT_WEBUI_URL, QBIT_WEBUI_USER, QBIT_WEBUI_PASS)
        info = client.torrent_info(row["info_hash"])
        if info is None:
            return
        enanos = row["category_age"] == "enanos"
        categoria = info.get("category") or ""
        cambia_edad = enanos != bool(qbit_age(categoria))
        cambia_tipo = categoria in QBIT_CATEGORY_TYPE and row["category_type"] != QBIT_CATEGORY_TYPE[categoria]
        if not (cambia_edad or cambia_tipo):
            return
        carpeta = TYPE_DIR[row["category_type"]]
        disco2 = en_disco2(row["content_path"])        # se queda en su disco
        prefijo = DISCO2_QBIT if disco2 else CONTAINER_DOWNLOADS_PREFIX
        ruta = f"{prefijo}/{ENANOS_DIR}/{carpeta}" if enanos else f"{prefijo}/{carpeta}"
        client.move_to_category(row["info_hash"], (ENANOS_PREFIX if enanos else "") + carpeta
                                + (DISCO2_SUFIJO if disco2 else ""), ruta)
        biblioteca.movido(conn, "pepecono", row["content_path"],
                          f"{translate_container_path(ruta)}/{os.path.basename(row['content_path'].rstrip('/'))}")
        send_notification(f"📁 Movido a {ENANOS_DIR + '/' if enanos else ''}{carpeta}: {row['torrent_name']}")
    except Exception as exc:
        print(f"[enanos] job {job_id}: {exc}", file=sys.stderr)
        send_notification(f"⚠️ No he podido mover de carpeta: {row['torrent_name']}")


def process_incoming_file(conn: sqlite3.Connection) -> None:
    incoming = Path(INCOMING_FILE)
    if not incoming.exists():
        return

    # mv atómico: cualquier línea que el hook añada mientras procesamos va a un
    # incoming.tsv nuevo, creado limpio por el propio ">>". Sin condiciones de carrera.
    staging = incoming.with_suffix(incoming.suffix + f".processing.{os.getpid()}")
    incoming.rename(staging)

    lines = staging.read_text().splitlines()
    staging.unlink()

    for line in lines:
        if not line.strip():
            continue
        try:
            parts = line.split("\t")
            _ts, infohash, categoria, nombre, size, tracker, archivos, ruta = parts
        except ValueError:
            print(f"[incoming] línea mal formada, se descarta: {line!r}", file=sys.stderr)
            continue

        # el hook antiguo mandaba %R (vacío en torrents de un solo fichero); si falta la
        # ruta se le pregunta a qBittorrent
        content_path = translate_container_path(ruta) if ruta else (qbit_content_path(infohash) or "")
        cur = conn.execute(
            "INSERT INTO jobs (info_hash, content_path, torrent_name, status, category_type, category_age) "
            "VALUES (?, ?, ?, 'pending_category', ?, ?)",
            (infohash, content_path, nombre, QBIT_CATEGORY_TYPE.get(categoria), qbit_age(categoria)),
        )
        job_id = cur.lastrowid
        conn.commit()
        biblioteca.alta(conn, "pepecono", content_path)

        try:
            peso = fmt_size(int(size)) if size.strip().isdigit() else fmt_size(path_size(content_path))
            chat_id, message_id = send_category_prompt(job_id, nombre, peso, qbit_age(categoria),
                                                       QBIT_CATEGORY_TYPE.get(categoria))
            touch(conn, job_id, telegram_chat_id=chat_id, telegram_msg_id=message_id)
        except Exception:
            print(f"[incoming] fallo al mandar el mensaje inicial para job {job_id}:", file=sys.stderr)
            traceback.print_exc()


# --- callbacks de telegram: botones del flujo original "tdarr:<id>:..." ---

def handle_tdarr_callback(conn: sqlite3.Connection, callback: dict, parts: list[str]) -> None:
    if len(parts) < 3:
        return

    job_id = int(parts[1])
    chat_id = callback["message"]["chat"]["id"]
    message_id = callback["message"]["message_id"]

    row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        return

    if parts[2] == "no":
        touch(conn, job_id, status="declined")
        edit_to_final(chat_id, message_id, f"❌ Descartado: {row['torrent_name']}")
        doctrina_ofrecer(conn, job_id)
        return

    if parts[2] == "tipo" and len(parts) > 3 and parts[3] in TYPE_DIR and row["status"] == "pending_category":
        touch(conn, job_id, category_type=parts[3])
        texto, keyboard = category_prompt(job_id, row["torrent_name"], job_size(row),
                                          row["category_age"], parts[3])
        tg_call("editMessageText", chat_id=chat_id, message_id=message_id, text=texto,
                reply_markup=json.dumps(keyboard))
        return

    if parts[2] == "cat" and row["status"] == "pending_category":
        category_age = parts[3]
        if row["category_type"]:  # ya lo dio la categoría de qBittorrent
            touch(conn, job_id, category_age=category_age, status="queued_tdarr")
            edit_to_final(
                chat_id, message_id,
                f"✅ {row['torrent_name']}\n{category_age} / {row['category_type']} — en cola para Tdarr",
            )
            ordenar_carpeta(conn, job_id)
            return
        touch(conn, job_id, category_age=category_age, status="pending_type")
        edit_to_type_prompt(chat_id, message_id, job_id, category_age)
        return

    if parts[2] == "type" and row["status"] == "pending_type":
        category_type = parts[3]
        touch(conn, job_id, category_type=category_type, status="queued_tdarr")
        edit_to_final(
            chat_id, message_id,
            f"✅ {row['torrent_name']}\n{row['category_age']} / {category_type} — en cola para Tdarr",
        )
        ordenar_carpeta(conn, job_id)
        return


# --- callbacks de telegram: menú por item de "pend:<id>:..." (desde /pendientes) ---

def pend_detail(row: sqlite3.Row) -> tuple[str, dict]:
    lines = [f"🎬 {row['torrent_name']}", f"Estado: {row['status']}"]
    if (peso := job_size(row)):
        lines.append(f"Tamaño: {peso}")
    if row["category_age"]:
        lines.append(f"Categoría: {row['category_age']}")
    if row["category_type"]:
        lines.append(f"Tipo: {row['category_type']}")
    if row["tdarr_src_path"]:
        lines.append(f"En juegos: {row['tdarr_src_path']}")
    if row["tdarr_out_path"]:
        lines.append(f"Copiado a: {row['tdarr_out_path']}")
    if row["delete_after"]:
        lines.append(f"Borrado programado: {row['delete_after']}")

    status = row["status"]
    if status in ("pending_category", "pending_type"):
        keyboard = {"inline_keyboard": [
            [{"text": "🔁 Reenviar pregunta", "callback_data": f"pend:{row['id']}:resend"}],
            [{"text": "❌ Descartar", "callback_data": f"pend:{row['id']}:decline"}],
        ]}
    elif status == "copied_back":
        keyboard = {"inline_keyboard": [
            [{"text": "✅ Borrar el día previsto", "callback_data": f"pend:{row['id']}:confirm"}],
            [{"text": "🗑️ Borrar ya", "callback_data": f"pend:{row['id']}:delete_now"}],
            [{"text": "⏳ +7 días", "callback_data": f"pend:{row['id']}:postpone"},
             {"text": "🔒 No borrar", "callback_data": f"pend:{row['id']}:keep"}],
        ]}
    elif status == "queued_tdarr" and motor_elegible(row):
        keyboard = {"inline_keyboard": [
            *motor_botones(row["id"]),
            [{"text": "❌ Descartar", "callback_data": f"pend:{row['id']}:decline"}],
        ]}
    else:  # queued_tdarr, error
        keyboard = {"inline_keyboard": [[{"text": "❌ Descartar", "callback_data": f"pend:{row['id']}:decline"}]]}
    if status in ("pending_category", "queued_tdarr", "error") and row["category_type"] in TYPE_DIR:
        # el convertido aún no ha vuelto: se puede cambiar a qué carpeta va
        keyboard["inline_keyboard"].append(botones_cambiar_tipo(f"pend:{row['id']}:tipo:", row["category_type"]))

    return "\n".join(lines), keyboard


def pend_resend(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    if row["status"] == "pending_category":
        chat_id, message_id = send_category_prompt(row["id"], row["torrent_name"], job_size(row),
                                                   row["category_age"], row["category_type"])
        touch(conn, row["id"], telegram_chat_id=chat_id, telegram_msg_id=message_id)
    elif row["status"] == "pending_type":
        chat_id, message_id = send_type_prompt(row["id"], row["category_age"])
        touch(conn, row["id"], telegram_chat_id=chat_id, telegram_msg_id=message_id)
    else:
        send_notification("No hay pregunta que reenviar para este estado.")


def pend_tipo(conn: sqlite3.Connection, row: sqlite3.Row, tipo: str) -> None:
    if row["status"] not in ("pending_category", "queued_tdarr", "error"):
        send_notification("Ya no se puede cambiar el tipo: el convertido ya está en la biblioteca.")
        return
    touch(conn, row["id"], category_type=tipo)
    if row["status"] == "pending_category":
        pend_resend(conn, conn.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone())
        return
    ordenar_carpeta(conn, row["id"])
    edad = f"{ENANOS_DIR}/" if row["category_age"] == "enanos" else ""
    send_notification(f"↪️ {row['torrent_name']}: ahora es {TIPO_BOTON[tipo]}; "
                      f"el convertido irá a {edad}{TYPE_DIR[tipo]}/")


def pend_decline(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    touch(conn, row["id"], status="declined")
    note = ""
    if row["status"] in ("queued_tdarr", "copied_back"):
        note = "\n(los archivos ya copiados a juegos/pepecono no se borran solos, revísalo a mano si hace falta)"
    if row["telegram_chat_id"] and row["telegram_msg_id"]:
        try:
            edit_to_final(row["telegram_chat_id"], row["telegram_msg_id"], f"❌ Descartado: {row['torrent_name']}")
        except Exception:
            pass
    send_notification(f"❌ Descartado: {row['torrent_name']}{note}")
    if row["status"] in ("pending_category", "pending_type", "queued_tdarr"):
        doctrina_ofrecer(conn, row["id"])


def pend_delete_now(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    try:
        client = QBittorrentClient(QBIT_WEBUI_URL, QBIT_WEBUI_USER, QBIT_WEBUI_PASS)
        if client.torrent_exists(row["info_hash"]):
            client.delete_torrent(row["info_hash"], delete_files=True)
            biblioteca.baja(conn, "pepecono", row["content_path"])
        touch(conn, row["id"], status="deleted")
        send_notification(f"🗑️ Borrado ya: {row['torrent_name']}")
    except Exception as exc:
        send_notification(f"⚠️ Fallo al borrar {row['torrent_name']}: {exc}")


def pend_confirm(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    touch(conn, row["id"], delete_confirmed=1)
    send_notification(f"✅ Confirmado: el original de {row['torrent_name']} se borrará el {(row['delete_after'] or '')[:10]}")


def pend_postpone(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    conn.execute(
        "UPDATE jobs SET delete_after = datetime(COALESCE(delete_after, 'now'), '+7 days'), "
        "delete_warned = 0, delete_confirmed = 0, notes = NULL, updated_at = datetime('now') WHERE id=?",
        (row["id"],),
    )
    conn.commit()
    send_notification(f"⏳ Pospuesto 7 días más: {row['torrent_name']}")


def pend_keep(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    touch(conn, row["id"], delete_after=None, delete_confirmed=0, notes=None)
    send_notification(f"🔒 No se borrará el original de: {row['torrent_name']}")


def handle_pend_callback(conn: sqlite3.Connection, parts: list[str]) -> None:
    if len(parts) < 3:
        return
    job_id = int(parts[1])
    action = parts[2]

    row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        send_notification("⚠️ Ese job ya no existe.")
        return

    if action == "menu":
        text, keyboard = pend_detail(row)
        send_with_keyboard(text, keyboard)
    elif action == "resend":
        pend_resend(conn, row)
    elif action == "decline":
        pend_decline(conn, row)
    elif action == "confirm":
        pend_confirm(conn, row)
    elif action == "delete_now":
        pend_delete_now(conn, row)
    elif action == "postpone":
        pend_postpone(conn, row)
    elif action == "keep":
        pend_keep(conn, row)
    elif action == "tipo" and len(parts) > 3 and parts[3] in TYPE_DIR:
        pend_tipo(conn, row, parts[3])


# --- callbacks de telegram: menú por item de "unsched:<hash>:..." (desde /sinprogramar) ---

def unsched_menu(info_hash: str) -> None:
    client = QBittorrentClient(QBIT_WEBUI_URL, QBIT_WEBUI_USER, QBIT_WEBUI_PASS)
    info = client.torrent_info(info_hash)
    name = info["name"] if info else info_hash
    keyboard = {"inline_keyboard": [[
        {"text": "▶️ Programar", "callback_data": f"unsched:{info_hash}:go"},
        {"text": "🚫 Ignorar", "callback_data": f"unsched:{info_hash}:ignore"},
    ]]}
    send_with_keyboard(f"❓ {name}\n\n¿Qué quieres hacer?", keyboard)


def unsched_go(conn: sqlite3.Connection, info_hash: str) -> None:
    client = QBittorrentClient(QBIT_WEBUI_URL, QBIT_WEBUI_USER, QBIT_WEBUI_PASS)
    info = client.torrent_info(info_hash)
    if info is None:
        send_notification("⚠️ Ya no está en qBittorrent (¿se borró o cambió el hash?).")
        return

    content_path = translate_container_path(info["content_path"])
    cur = conn.execute(
        "INSERT INTO jobs (info_hash, content_path, torrent_name, status, category_type, category_age) "
        "VALUES (?, ?, ?, 'pending_category', ?, ?)",
        (info_hash, content_path, info["name"], QBIT_CATEGORY_TYPE.get(info.get("category", "")),
         qbit_age(info.get("category"))),
    )
    job_id = cur.lastrowid
    conn.commit()
    biblioteca.alta(conn, "pepecono", content_path)

    chat_id, message_id = send_category_prompt(job_id, info["name"], fmt_size(info.get("size") or path_size(content_path)),
                                               qbit_age(info.get("category")), QBIT_CATEGORY_TYPE.get(info.get("category", "")))
    touch(conn, job_id, telegram_chat_id=chat_id, telegram_msg_id=message_id)


def unsched_ignore(conn: sqlite3.Connection, info_hash: str) -> None:
    client = QBittorrentClient(QBIT_WEBUI_URL, QBIT_WEBUI_USER, QBIT_WEBUI_PASS)
    info = client.torrent_info(info_hash)
    name = info["name"] if info else "(desconocido)"
    content_path = translate_container_path(info["content_path"]) if info else ""

    conn.execute(
        "INSERT INTO jobs (info_hash, content_path, torrent_name, status) "
        "VALUES (?, ?, ?, 'declined')",
        (info_hash, content_path, name),
    )
    conn.commit()
    send_notification(f"🚫 Ignorado: {name}")


def handle_unsched_callback(conn: sqlite3.Connection, parts: list[str]) -> None:
    if len(parts) < 3:
        return
    info_hash = parts[1]
    action = parts[2]

    if action == "menu":
        unsched_menu(info_hash)
    elif action == "go":
        unsched_go(conn, info_hash)
    elif action == "ignore":
        unsched_ignore(conn, info_hash)


# --- HD-Olimpo: peticiones de pelis desde Kodi ---
# plugin.video.peticiones (familia_media; lo usan doctrina y pollomedia) manda la petición por este mismo bot
# con el botón «🔎 Buscar en HD-Olimpo» (hdo:b:<id de TMDB>). Aquí se buscan las versiones en el tracker,
# se ofrecen como botones (hdo:d:<id del torrent>) y la elegida se deja en la carpeta vigilada de
# qbittorrent_pelis, que la añade y la borra; a partir de ahí sigue el pipeline de siempre.
HDO_URL = os.environ.get("HDO_URL", "https://hd-olimpo.club").rstrip("/")
HDO_TOKEN = os.environ.get("HDO_TOKEN", "")
HDO_MARCA = "\n\n🔎 HD-Olimpo"
HDO_MAX = int(os.environ.get("HDO_MAX", "40"))  # versiones que se ofrecen (Telegram admite 100 botones)
HDO_RESERVA_GB = float(os.environ.get("HDO_RESERVA_GB", "40"))  # lo que se deja libre en cada disco (como la cola)


def hdo_destino(peticion: str, bytes_: int, categoria_hdo: str = "") -> tuple[str, str, bool]:
    """Categoría y carpeta de qBittorrent para lo elegido desde una petición de Kodi o un /buscar: el tipo sale
    de la petición (o, si no la hay, de la categoría del tracker) y Enanos, de la línea «Para Enanos»; el disco,
    de dónde cabe (Pelis y, si no, Pelis2). Da (categoría, carpeta, disco2)."""
    m = re.search(r"Petición de (\w+)", peticion)
    if m:
        tipo = {"serie": "serie", "documental": "documental"}.get(m.group(1), "pelicula")
    else:
        tipo = ("documental" if re.search(r"docu", categoria_hdo, re.I)
                else "serie" if re.search(r"tv|serie", categoria_hdo, re.I) else "pelicula")
    enanos = "Para Enanos" in peticion
    hace_falta = bytes_ + HDO_RESERVA_GB * 2**30
    if shutil.disk_usage(HOST_LIBRARY_BASE).free >= hace_falta:
        disco2 = False
    elif DISCO2_HOST and DISCO2_QBIT and shutil.disk_usage(DISCO2_HOST).free >= hace_falta:
        disco2 = True
    else:
        raise RuntimeError(f"no hay sitio para {bytes_ / 1e9:.0f} GB ni en Pelis ni en Pelis2")
    carpeta = TYPE_DIR[tipo]
    prefijo = DISCO2_QBIT if disco2 else CONTAINER_DOWNLOADS_PREFIX
    ruta = f"{prefijo}/{ENANOS_DIR}/{carpeta}" if enanos else f"{prefijo}/{carpeta}"
    return (ENANOS_PREFIX if enanos else "") + carpeta + (DISCO2_SUFIJO if disco2 else ""), ruta, disco2


def hdo_api(ruta: str, **params) -> dict:
    r = requests.get(f"{HDO_URL}/api/{ruta}", params={"api_token": HDO_TOKEN, **params},
                     headers={"Accept": "application/json"}, timeout=30)
    if r.status_code in (401, 403):
        raise RuntimeError("el tracker rechaza el token (HDO_TOKEN)")
    if r.status_code == 429:
        raise RuntimeError("el tracker pide esperar un poco")
    r.raise_for_status()
    return r.json()


def hdo_ficha(x: dict) -> dict:
    a = x.get("attributes", x)
    return {"id": int(x.get("id") or a.get("id")), "nombre": a.get("name", ""), "bytes": a.get("size") or 0,
            "resolucion": a.get("resolution") or "", "tipo": a.get("type") or "", "categoria": str(a.get("category") or ""),
            "semillas": a.get("seeders") or 0, "descarga": a.get("download_link")}


# --- Cola de la web de películas: la versión elegida con los botones que manda la web (cola:e:<id del torrent>) ---
COLA_URL = os.environ.get("COLA_URL", "").rstrip("/")


def handle_cola_callback(callback: dict, parts: list[str]) -> None:
    msg = callback.get("message") or {}
    chat_id, message_id = msg.get("chat", {}).get("id"), msg.get("message_id")
    if not chat_id or len(parts) < 3 or parts[1] != "e":
        return
    base = (msg.get("text") or "").split("\n\n")[0]

    def poner(estado: str) -> None:
        tg_call("editMessageText", chat_id=chat_id, message_id=message_id, text=f"{base}\n\n{estado}")

    if not COLA_URL:
        return poner("⚠️ Falta COLA_URL en el orquestador.")
    try:
        r = requests.post(f"{COLA_URL}/api/cola/elegir", json={"tid": int(parts[2])}, timeout=90)
        d = r.json()
        if not r.ok:
            return poner(f"⚠️ {d.get('error') or r.status_code}")
        poner(f"✅ Bajando ({d['disco']}): {d['nombre']}")
    except Exception as exc:
        print(f"[cola] {parts}: {exc}", file=sys.stderr)
        poner(f"⚠️ La web de películas no responde: {exc}")


HDO_ENANOS = "🧸 Para Enanos"


def hdo_listado(versiones: list[dict], total: int, extra: list | None = None) -> tuple[str, list]:
    """Texto y botones ⬇️ (hdo:d:<id>) de una lista de versiones del tracker."""
    lineas = [f"{len(versiones)} disponibles" + (" (las más compartidas)" if total > len(versiones) else "")
              + ". Elige una:"]
    teclado = []
    for n, t in enumerate(versiones, 1):
        gb = f"{t['bytes'] / 1e9:.1f} GB"
        lineas.append(f"{n}. {t['nombre'][:90]} ({gb}, 🌱 {t['semillas']})")
        teclado.append([{"text": f"⬇️ {n} · {' '.join(x for x in (t['resolucion'], t['tipo']) if x)} · {gb}",
                         "callback_data": f"hdo:d:{t['id']}"}])
    texto = "\n".join(lineas)
    if len(texto) > 3500:                      # Telegram corta en 4096 con la petición delante
        texto = texto[:3500].rsplit("\n", 1)[0] + "\n…"
    return texto, teclado + (extra or [])


def boton_enanos(activo: bool) -> list:
    return [{"text": ("✅ " if activo else "") + HDO_ENANOS, "callback_data": "hdo:n:0"}]


def cmd_buscar(texto: str) -> None:
    """/buscar <texto>: busca por nombre en HD-Olimpo y ofrece las versiones con botones para bajarlas."""
    if not texto:
        return send_notification("Uso: /buscar <título>, p. ej. /buscar toy story")
    base = f"🔎 Búsqueda: {texto[:100]}"
    if not HDO_TOKEN:
        return send_notification(f"{base}\n⚠️ Falta HDO_TOKEN en el orquestador.")
    try:
        datos = hdo_api("torrents/filter", name=texto, perPage=100, sortField="seeders", sortDirection="desc")
    except Exception as exc:  # noqa: BLE001
        return send_notification(f"{base}\n⚠️ No se ha podido buscar: {exc}")
    todas = [hdo_ficha(x) for x in datos.get("data", [])]
    if not todas:
        return send_notification(f"{base}\n❌ No hay nada con ese nombre en HD-Olimpo.")
    todas.sort(key=lambda t: t["semillas"], reverse=True)
    lista, teclado = hdo_listado(todas[:HDO_MAX], len(todas), [boton_enanos(False)])
    tg_call("sendMessage", chat_id=TELEGRAM_CHAT_ID, text=f"{base}{HDO_MARCA}\n{lista}",
            disable_web_page_preview="true", reply_markup=json.dumps({"inline_keyboard": teclado}))


def handle_hdo_callback(callback: dict, parts: list[str]) -> None:
    msg = callback.get("message") or {}
    chat_id, message_id = msg.get("chat", {}).get("id"), msg.get("message_id")
    if not chat_id or len(parts) < 3:
        return
    base = (msg.get("text") or "").split(HDO_MARCA)[0]  # la petición tal como la mandó Kodi
    accion, valor = parts[1], parts[2]
    buscar_otra_vez = [{"text": "🔁 Volver a buscar", "callback_data": f"hdo:b:{valor}"}]

    def poner(estado: str, teclado: list | None = None) -> None:
        params = {"chat_id": chat_id, "message_id": message_id, "text": f"{base}{HDO_MARCA}\n{estado}",
                  "disable_web_page_preview": "true"}
        if teclado:
            params["reply_markup"] = json.dumps({"inline_keyboard": teclado})
        tg_call("editMessageText", **params)

    if accion == "n":
        resto = (msg.get("text") or "")[len(base):]
        activo = HDO_ENANOS in base
        base = base.replace(f"\n{HDO_ENANOS}", "") if activo else f"{base}\n{HDO_ENANOS}"
        teclado = [fila for fila in (msg.get("reply_markup") or {}).get("inline_keyboard", [])
                   if not fila[0].get("callback_data", "").startswith("hdo:n")]
        params = {"chat_id": chat_id, "message_id": message_id, "text": base + resto,
                  "disable_web_page_preview": "true",
                  "reply_markup": json.dumps({"inline_keyboard": teclado + [boton_enanos(not activo)]})}
        tg_call("editMessageText", **params)
        return
    if not HDO_TOKEN:
        return poner("⚠️ Falta HDO_TOKEN en el orquestador (state/hdo.encrypted.env).")
    try:
        if accion == "b":
            datos = hdo_api("torrents/filter", tmdbId=int(valor), perPage=100, sortField="size", sortDirection="desc")
            todas = [hdo_ficha(x) for x in datos.get("data", [])]
            # el filtro no distingue película de serie con el mismo número de TMDB
            versiones = [t for t in todas if not re.search(r"tv|serie", t["categoria"], re.I)] or todas
            if not versiones:
                return poner("❌ No está en HD-Olimpo.", [buscar_otra_vez])
            versiones.sort(key=lambda t: t["semillas"], reverse=True)
            texto, teclado = hdo_listado(versiones[:HDO_MAX], len(versiones), [buscar_otra_vez])
            return poner(texto, teclado)
        if accion == "d":
            datos = hdo_api(f"torrents/{int(valor)}")
            t = hdo_ficha(datos.get("data") or datos)  # esta ruta da el torrent sin envolver en «data»
            if not t["descarga"]:
                raise RuntimeError("la API no da el enlace de descarga de ese torrent")
            r = requests.get(t["descarga"], timeout=60, headers={"Accept": "application/x-bittorrent"})
            r.raise_for_status()
            if not r.content.startswith(b"d"):
                raise RuntimeError("el tracker no ha devuelto un .torrent")
            nombre = re.sub(r'[\\/:*?"<>|]+', " ", t["nombre"] or str(t["id"])).strip()[:150]
            categoria, ruta, disco2 = hdo_destino(base, t["bytes"], t["categoria"])
            QBittorrentClient(QBIT_WEBUI_URL, QBIT_WEBUI_USER, QBIT_WEBUI_PASS).add_torrent(
                r.content, f"[HD-Olimpo]{nombre}", categoria, ruta)
            print(f"[hdo] {nombre} -> qBittorrent {categoria} ({ruta})", flush=True)
            return poner(f"⬇️ Enviado a qBittorrent ({categoria}, {'Pelis2' if disco2 else 'Pelis'}):\n"
                         f"{t['nombre']} ({t['bytes'] / 1e9:.1f} GB)")
    except Exception as exc:  # noqa: BLE001 - se enseña en el propio mensaje
        print(f"[hdo] {accion}:{valor} falló: {exc}", file=sys.stderr)
        anterior = (msg.get("reply_markup") or {}).get("inline_keyboard")  # en «d», las versiones que había
        return poner(f"⚠️ No se ha podido: {exc}", [buscar_otra_vez] if accion == "b" else anterior)


# --- despachador general de callbacks ---

def handle_callback(conn: sqlite3.Connection, callback: dict) -> None:
    data = callback.get("data", "")
    parts = data.split(":")
    if len(parts) < 2:
        return

    tg_call("answerCallbackQuery", callback_query_id=callback["id"])

    if parts[0] == "tdarr":
        handle_tdarr_callback(conn, callback, parts)
    elif parts[0] == "pend":
        handle_pend_callback(conn, parts)
    elif parts[0] == "unsched":
        handle_unsched_callback(conn, parts)
    elif parts[0] == "doc":
        handle_doctrina_callback(conn, callback, parts)
    elif parts[0] == "mot":
        handle_motor_callback(conn, parts)
    elif parts[0] == "vis":
        handle_vis_callback(conn, parts)
    elif parts[0] == "st":
        handle_status_callback(conn, callback, parts)
    elif parts[0] == "cat":
        handle_catalogo_callback(conn, callback, parts)
    elif parts[0] == "hdo":
        handle_hdo_callback(callback, parts)
    elif parts[0] == "cola":
        handle_cola_callback(callback, parts)
    elif parts[0] == "trv":
        tras_visto.callback(sys.modules[__name__], conn, callback, parts)


def poll_telegram_updates(conn: sqlite3.Connection) -> None:
    offset = int(get_meta(conn, "telegram_offset", "0"))
    resp = tg_call(
        "getUpdates",
        offset=offset,
        timeout=25,
        allowed_updates=json.dumps(["callback_query", "message"]),
    )
    for update in resp.get("result", []):
        offset = update["update_id"] + 1
        if "callback_query" in update:
            try:
                handle_callback(conn, update["callback_query"])
            except Exception:
                print("[telegram] fallo procesando callback:", file=sys.stderr)
                traceback.print_exc()
        elif "message" in update:
            try:
                handle_message(conn, update["message"])
            except Exception:
                print("[telegram] fallo procesando mensaje:", file=sys.stderr)
                traceback.print_exc()
    set_meta(conn, "telegram_offset", str(offset))


# --- proxmox: ssh/rsync helpers ---

def proxmox_reachable() -> bool:
    result = subprocess.run(
        ["ssh", "-F", SSH_CONFIG, "-o", "ConnectTimeout=5", SSH_HOST, "true"],
        capture_output=True,
    )
    return result.returncode == 0


def proxmox_path_exists(remote_path: str) -> bool:
    # ssh concatena los argumentos sobrantes en un único string y lo manda
    # tal cual al shell remoto -- si remote_path lleva espacios/paréntesis
    # (como casi todos los nombres de peli) el shell remoto lo rompe y esto
    # devuelve "no existe" aunque el fichero esté ahí. shlex.quote lo evita.
    remote_cmd = f"test -e {shlex.quote(remote_path)}"
    result = subprocess.run(
        ["ssh", "-F", SSH_CONFIG, "-o", "ConnectTimeout=5", SSH_HOST, remote_cmd],
        capture_output=True,
    )
    return result.returncode == 0


def proxmox_ls(remote_dir: str) -> list[str]:
    remote_cmd = f"ls -1 {shlex.quote(remote_dir)}"
    result = subprocess.run(
        ["ssh", "-F", SSH_CONFIG, "-o", "ConnectTimeout=10", SSH_HOST, remote_cmd],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        return []
    return [l for l in result.stdout.splitlines() if l.strip()]


def rsync_to_proxmox(local_path: str, remote_dir: str) -> bool:
    result = subprocess.run(
        ["rsync", "-az", "-e", f"ssh -F {SSH_CONFIG}", local_path, f"{SSH_HOST}:{remote_dir}/"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(f"[rsync->juegos] fallo: {result.stderr}", file=sys.stderr)
    return result.returncode == 0


# --- motor de conversión: se pregunta por cada título (CPU con x265 o gráfica) ---

def es_4k_hevc(nombre: str) -> bool:
    """Por el nombre (aquí no hay ffprobe): los 4K que ya son HEVC no hay que convertirlos."""
    n = nombre.lower()
    return bool(re.search(r"2160p|\b4k\b|\buhd\b", n) and re.search(r"hevc|[xh]\.?265", n))


def es_iso_nombre(nombre: str) -> bool:
    return nombre.lower().rstrip("/").endswith(".iso")


def es_iso(ruta: str) -> bool:
    """Un ISO suelto, o una carpeta cuyos vídeos son todos ISO."""
    p = Path(ruta.rstrip("/"))
    if p.is_file():
        return es_iso_nombre(p.name)
    videos = [f for f in p.rglob("*") if f.is_file() and f.suffix.lower().lstrip(".") in VIDEO_EXTS] if p.is_dir() else []
    return bool(videos) and all(es_iso_nombre(f.name) for f in videos)


def motor_botones(job_id: int) -> list:
    if MOTORES_1080:
        return [
            [{"text": "🐢 CPU misma resolución", "callback_data": f"mot:{job_id}:cpu"},
             {"text": "🎮 Gráfica misma resolución", "callback_data": f"mot:{job_id}:gpu"}],
            [{"text": "🐢 CPU → 1080p", "callback_data": f"mot:{job_id}:cpu1080"},
             {"text": "🎮 Gráfica → 1080p", "callback_data": f"mot:{job_id}:gpu1080"}],
        ]
    return [
        [{"text": "🐢 CPU: mejor calidad, lento", "callback_data": f"mot:{job_id}:cpu"}],
        [{"text": "🎮 Gráfica: rápido, solo SDR", "callback_data": f"mot:{job_id}:gpu"}],
    ]


def motor_elegible(row: sqlite3.Row) -> bool:
    src = row["tdarr_src_path"]
    return (not es_4k_hevc(row["torrent_name"]) and not es_iso_nombre(row["torrent_name"]) and row["motor"] != "iso"
            and (src is None or src.startswith(PROXMOX_SRC_DIR + "/")))


def cerrar_4k_hevc_antiguos(conn: sqlite3.Connection) -> None:
    """Trabajos viejos parados en PROXMOX_SRC_DIR que ya son 4K HEVC: no se convierten, se pregunta por doctrina."""
    for row in conn.execute("SELECT * FROM jobs WHERE status='queued_tdarr' AND tdarr_src_path IS NOT NULL").fetchall():
        if es_4k_hevc(row["torrent_name"]) and row["tdarr_src_path"].startswith(PROXMOX_SRC_DIR + "/"):
            doctrina_preguntar(row, "✅ Ya es 4K HEVC, no se convierte", f"\nLa copia de trabajo sigue en juegos: {row['tdarr_src_path']}")
            touch(conn, row["id"], status="declined", notes="ya es 4K HEVC")


def motor_preguntar(row: sqlite3.Row) -> None:
    send_with_keyboard(f"⚙️ ¿Cómo lo convierto?\n{row['torrent_name']}", {"inline_keyboard": [
        *motor_botones(row["id"]),
        [{"text": "❌ No convertir", "callback_data": f"pend:{row['id']}:decline"}]]})


def handle_motor_callback(conn: sqlite3.Connection, parts: list[str]) -> None:
    if len(parts) < 3 or parts[2] not in MOTORES_ELEGIBLES:
        return
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (int(parts[1]),)).fetchone()
    if row is None or row["status"] != "queued_tdarr" or not motor_elegible(row):
        return
    campos = {"motor": parts[2], "motor_asked": 1}
    if row["tdarr_src_path"]:  # ya estaba copiado en la carpeta antigua: mismo disco, se mueve
        destino = f"{PROXMOX_MOTOR_DIR[parts[2]]}/{os.path.basename(row['tdarr_src_path'].rstrip('/'))}"
        src, dst = shlex.quote(row["tdarr_src_path"]), shlex.quote(destino)
        if _ssh(f"test -e {src} && test ! -e {dst} && mv -n -- {src} {dst}").returncode != 0:
            send_notification(f"⚠️ No he podido mover en juegos: {row['torrent_name']}")
            return
        campos["tdarr_src_path"] = destino
        biblioteca.movido(conn, "juegos", row["tdarr_src_path"], destino)
    touch(conn, row["id"], **campos)
    send_notification(f"⚙️ {MOTOR_ETIQUETA.get(parts[2], parts[2])}: {row['torrent_name']}")


def sync_pending_to_proxmox(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        "SELECT * FROM jobs WHERE status='queued_tdarr' AND tdarr_src_path IS NULL"
    ).fetchall()
    if not rows:
        return
    if not proxmox_reachable():
        return  # se reintenta en el próximo ciclo; no hay lógica de WoL aquí a propósito

    for row in rows:
        if row["motor"] != "iso" and es_iso_nombre(row["torrent_name"]):
            ruta = resolve_content_path(conn, row)
            if ruta and es_iso(ruta):
                touch(conn, row["id"], motor="iso", motor_asked=1)
                row = conn.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()
        if row["motor"] != "iso" and es_4k_hevc(row["torrent_name"]):
            touch(conn, row["id"], status="declined")
            doctrina_preguntar(row, "✅ Ya es 4K HEVC, no se convierte")
            continue
        if row["motor"] not in PROXMOX_MOTOR_DIR:
            if not row["motor_asked"]:
                motor_preguntar(row)
                touch(conn, row["id"], motor_asked=1)
            continue
        destino = PROXMOX_MOTOR_DIR[row["motor"]]
        content_path = resolve_content_path(conn, row)
        if content_path is None:
            # ni la ruta guardada ni qBittorrent saben dónde está: no tiene sentido
            # reintentar cada minuto para siempre (el bucle de antes)
            touch(conn, row["id"], status="error", notes="contenido no encontrado")
            send_notification(
                f"⚠️ No encuentro los ficheros de: {row['torrent_name']}\n"
                "Ni en su ruta ni en qBittorrent. Queda en error (/pendientes para descartarlo)."
            )
            continue
        basename = os.path.basename(content_path.rstrip("/"))
        if rsync_to_proxmox(content_path, destino):
            touch(conn, row["id"], tdarr_src_path=f"{destino}/{basename}", synced_at="datetime('now')")
            biblioteca.alta(conn, "juegos", f"{destino}/{basename}", content_path)
            try:
                send_notification(f"📦 Copiado a juegos: {con_peso(row['torrent_name'], fmt_size(path_size(content_path)))}")
            except Exception:
                print(f"[juegos-sync] job {row['id']}: fallo al notificar", file=sys.stderr)


# --- detección de conversión terminada + copia de vuelta ---
#
# Tdarr (biblioteca con folderToFolder + borrar origen) deja el resultado en
# PROXMOX_OUT_DIR con la misma ruta relativa y borra el original. Un job está terminado
# cuando en su origen ya no queda ningún vídeo (vale para ficheros y para packs: la
# carpeta del pack se queda vacía, no desaparece) y existe la salida correspondiente.

def _ssh(remote_cmd: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["ssh", "-F", SSH_CONFIG, "-o", "ConnectTimeout=10", SSH_HOST, remote_cmd],
        capture_output=True, text=True, timeout=timeout,
    )


def proxmox_video_count(remote_path: str) -> int:
    """Vídeos que quedan en un fichero o carpeta de juegos (0 si no existe)."""
    names = " -o ".join(f"-iname '*.{ext}'" for ext in VIDEO_EXTS)
    result = _ssh(f"find {shlex.quote(remote_path)} -type f \\( {names} \\) 2>/dev/null | wc -l")
    try:
        return int(result.stdout.strip() or 0)
    except ValueError:
        return 0


def find_output(src_path: str) -> str | None:
    """Salida de Tdarr para un origen: misma carpeta (packs) o mismo nombre sin extensión."""
    basename = os.path.basename(src_path.rstrip("/"))
    stem = os.path.splitext(basename)[0]
    # las colas → 1080p dejan su salida en PROXMOX_1080_OUT
    for carpeta in (PROXMOX_OUT_DIR, *([PROXMOX_1080_OUT] if MOTORES_1080 else [])):
        for name in proxmox_ls(carpeta):
            if name.startswith("tdarr-workDir"):
                continue  # caché de trabajo de Tdarr: todavía se está escribiendo
            if name == basename or os.path.splitext(name)[0] == stem:
                out = f"{carpeta}/{name}"
                return out if proxmox_video_count(out) > 0 else None
    return None


def converted_name(name: str, is_dir: bool) -> str:
    if is_dir:
        return name + CONVERTED_SUFFIX
    stem, ext = os.path.splitext(name)
    return stem + CONVERTED_SUFFIX + ext


def rsync_back(remote_path: str, local_target: Path, is_dir: bool) -> bool:
    local_target.parent.mkdir(parents=True, exist_ok=True)
    src = f"{SSH_HOST}:{remote_path}" + ("/" if is_dir else "")
    dst = str(local_target) + ("/" if is_dir else "")
    result = subprocess.run(
        ["rsync", "-a", "--protect-args", "-e", f"ssh -F {SSH_CONFIG}", src, dst],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(f"[rsync<-juegos] fallo: {result.stderr}", file=sys.stderr)
    return result.returncode == 0


def cleanup_proxmox(*paths: str) -> None:
    """Borra en juegos la salida ya copiada y los restos del origen (carpetas vacías)."""
    safe = [
        p for p in paths
        if p and (p.startswith(PROXMOX_OUT_DIR + "/") or (MOTORES_1080 and p.startswith(PROXMOX_1080_OUT + "/")) or any(
            p.startswith(d + "/") for d in (PROXMOX_SRC_DIR, *PROXMOX_MOTOR_DIR.values())))
        and os.path.basename(p.rstrip("/"))
    ]
    if safe:
        _ssh("rm -rf -- " + " ".join(shlex.quote(p) for p in safe))


# Tdarr no copia a la salida lo que no hace falta convertir: se queda en el origen para siempre.
# Rutas: en juegos PROXMOX_SHARED = dentro del contenedor de Tdarr TDARR_SHARED.
# Las variables PROXMOX_* conservan el nombre de cuando Tdarr estaba en Proxmox.
PROXMOX_SHARED = os.environ.get("PROXMOX_SHARED", "/mnt/nas/tdarr")
TDARR_SHARED = os.environ.get("TDARR_SHARED", "/mnt/pelis")


def proxmox_videos(remote_path: str) -> list[str]:
    names = " -o ".join(f"-iname '*.{ext}'" for ext in VIDEO_EXTS)
    out = _ssh(f"find {shlex.quote(remote_path)} -type f \\( {names} \\) 2>/dev/null").stdout
    return [l for l in out.splitlines() if l.strip()]


def tdarr_no_hace_falta(remote_path: str) -> bool:
    """True solo si Tdarr dice expresamente «Not required» de ese fichero."""
    if not remote_path.startswith(PROXMOX_SHARED + "/"):
        return False
    doc = TDARR_SHARED + remote_path[len(PROXMOX_SHARED):]
    try:
        resp = requests.post(f"{TDARR_API_URL}/api/v2/cruddb", timeout=15, json={"data": {
            "collection": "FileJSONDB", "mode": "getById", "docID": doc, "obj": {}}})
        resp.raise_for_status()
        info = resp.json()
    except (requests.RequestException, ValueError):
        return False
    return isinstance(info, dict) and info.get("_id") == doc and info.get("TranscodeDecisionMaker") == "Not required"


def resolver_no_hace_falta(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """Cierra el job si nada hacía falta; en un pack mixto junta lo que no hacía falta con lo
    convertido, para que el pack vuelva completo. No borra nada."""
    src = row["tdarr_src_path"]
    if not any(src.startswith(d + "/") for d in PROXMOX_MOTOR_DIR.values()):
        return False
    quedan = proxmox_videos(src)
    if not quedan or not all(tdarr_no_hace_falta(v) for v in quedan):
        return False
    out = find_output(src)
    if out is None:
        touch(conn, row["id"], status="declined", notes="no hace falta convertir")
        doctrina_preguntar(row, "👌 No hace falta convertirlo", f"\nLa copia de trabajo sigue en juegos: {src}")
        return True
    if src == quedan[0]:
        return False  # fichero suelto con una salida que ya existía: revisar a mano
    for v in quedan:
        destino = out + v[len(src):]
        a, b = shlex.quote(v), shlex.quote(destino)
        if _ssh(f"mkdir -p {shlex.quote(os.path.dirname(destino))} && test ! -e {b} && mv -n -- {a} {b}").returncode != 0:
            print(f"[conversion] job {row['id']}: no he podido juntar {v}", file=sys.stderr)
            return False
        biblioteca.movido(conn, "juegos", v, destino)
    return True  # en el siguiente ciclo el origen está vacío y sigue el flujo normal


def check_conversions(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        "SELECT * FROM jobs WHERE status='queued_tdarr' AND tdarr_src_path IS NOT NULL"
    ).fetchall()
    if not rows:
        return
    if not proxmox_reachable():
        return

    for row in rows:
        src = row["tdarr_src_path"]
        pending = proxmox_video_count(src)
        if pending > 0 and resolver_no_hace_falta(conn, row):
            continue
        if pending > 0:
            days = conn.execute(
                "SELECT CAST(julianday('now') - julianday(COALESCE(synced_at, updated_at)) AS INTEGER) AS d "
                "FROM jobs WHERE id=?", (row["id"],),
            ).fetchone()["d"] or 0
            if days >= STUCK_DAYS and row["notes"] != "stuck_notified":
                send_notification(
                    f"🐢 Lleva {days} días en juegos sin convertirse: {row['torrent_name']}\n"
                    f"Quedan {pending} vídeo(s) en {src}. Revisa Tdarr (¿error en el transcode?)."
                )
                conn.execute("UPDATE jobs SET notes='stuck_notified' WHERE id=?", (row["id"],))
                conn.commit()
            continue  # Tdarr todavía no ha terminado con todos los ficheros

        out = find_output(src)
        if out is None:
            print(f"[conversion] job {row['id']}: origen vacío pero sin salida en {PROXMOX_OUT_DIR}", file=sys.stderr)
            continue

        if row["notes"] != "conversion_notified":
            try:
                send_notification(f"🎞️ Convertido con Tdarr: {row['torrent_name']}")
            except Exception:
                print(f"[conversion] job {row['id']}: fallo al notificar conversión", file=sys.stderr)
            conn.execute("UPDATE jobs SET notes='conversion_notified' WHERE id=?", (row["id"],))
            conn.commit()

        is_dir = proxmox_video_count(out) > 0 and _ssh(f"test -d {shlex.quote(out)}").returncode == 0
        # al disco donde está el original; si es el segundo, con un enlace en la biblioteca de siempre
        target = library_dir(row["category_age"], row["category_type"], en_disco2(row["content_path"])) \
            / converted_name(os.path.basename(out), is_dir)
        if not rsync_back(out, target, is_dir):
            continue
        if not target.exists() or (target.is_file() and target.stat().st_size == 0):
            print(f"[conversion] job {row['id']}: copia de vuelta vacía/fallida, reintento luego", file=sys.stderr)
            continue
        target = enlazar_en_biblioteca(target)

        cleanup_proxmox(out, src)
        biblioteca.baja(conn, "juegos", out, src)
        biblioteca.alta(conn, "pepecono", target)
        conn.execute(
            "UPDATE jobs SET status='copied_back', tdarr_out_path=?, "
            f"delete_after=datetime('now', '+{RETENTION_DAYS} days'), delete_warned=0, delete_confirmed=0, "
            "notes=NULL, updated_at=datetime('now') WHERE id=?",
            (str(target), row["id"]),
        )
        conn.commit()
        send_notification(
            f"✅ Convertido y en la biblioteca: {row['torrent_name']}\n{target}\n"
            + (f"Tamaño: {fmt_size(path_size(row['content_path']))} → {fmt_size(path_size(target))}\n"
               if path_size(row['content_path']) else f"Tamaño: {fmt_size(path_size(target))}\n") +
            f"El original sigue compartiéndose; {DELETE_WARN_DAYS} días antes de borrarlo "
            f"(en {RETENTION_DAYS} días) se pedirá confirmación."
        )


# --- copia a doctrina (Tailscale) ---

def doctrina_preguntar(row: sqlite3.Row, motivo: str, extra: str = "") -> None:
    """Lo que no se convierte se queda como está; solo se envía a doctrina si se pide."""
    texto = f"{motivo}: {con_peso(row['torrent_name'], job_size(row))}\nSe queda el original.{extra}"
    if not DOCTRINA_SSH:
        send_notification(texto)
        return
    b = lambda t, accion: {"text": t, "callback_data": f"doc:{row['id']}:{accion}"}
    tipo = row["category_type"]
    cambiar = [botones_cambiar_tipo(f"doc:{row['id']}:c", tipo)] if tipo in TYPE_DIR else []
    if row["category_age"]:
        carpeta = "Enanos" if row["category_age"] == "enanos" else "Adultos"
        if tipo in TYPE_DIR:
            carpeta += f"/{TYPE_DIR[tipo]}"
        send_with_keyboard(f"{texto}\n¿Lo envío a doctrina ({carpeta})?", {"inline_keyboard": [
            [b("🏠 Sí, enviar", "si"), b("🚫 No", "no")], *cambiar]})
    else:  # descartado antes de elegir la categoría
        donde = f" ({TYPE_DIR[tipo]})" if tipo in TYPE_DIR else ""
        send_with_keyboard(f"{texto}\n¿Lo envío a doctrina{donde}?", {"inline_keyboard": [
            [b("👶 A Enanos", "enanos"), b("🧑 A Adultos", "adultos")], [b("🚫 No", "no")], *cambiar]})


def doctrina_ofrecer(conn: sqlite3.Connection, job_id: int) -> None:
    """Tras elegir «No convertir». Si no hay doctrina configurada no dice nada."""
    if not DOCTRINA_SSH:
        return
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    try:
        doctrina_preguntar(row, "📦 Sin convertir")
    except Exception:
        print(f"[doctrina] job {job_id}: fallo al preguntar", file=sys.stderr)
        traceback.print_exc()


def handle_doctrina_callback(conn: sqlite3.Connection, callback: dict, parts: list[str]) -> None:
    if len(parts) < 3:
        return
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (int(parts[1]),)).fetchone()
    if row is None or row["status"] != "declined" or row["doctrina_synced"]:
        return
    accion, jid = parts[2], row["id"]
    if accion[0] == "c" and accion[1:] in TYPE_DIR:  # cambiar el tipo y volver a preguntar
        touch(conn, jid, category_type=accion[1:])
        try:
            edit_to_final(callback["message"]["chat"]["id"], callback["message"]["message_id"],
                          f"↪️ {row['torrent_name']}: ahora es {TIPO_BOTON[accion[1:]]}")
        except Exception:
            pass
        doctrina_preguntar(conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone(), "📦 Sin convertir")
        return
    if accion == "no":
        touch(conn, jid, doctrina_req=0)
        send_notification(f"🚫 No se envía a doctrina: {row['torrent_name']}")
        return
    if accion in ("enanos", "adultos"):
        touch(conn, jid, category_age=accion)
        if not row["category_type"]:
            send_with_keyboard(f"🏠 {row['torrent_name']}\n¿Qué es?", {"inline_keyboard": [[
                {"text": t, "callback_data": f"doc:{jid}:t{v}"} for t, v in
                (("📺 Serie", "serie"), ("🎬 Película", "pelicula"), ("📽️ Documental", "documental"))]]})
            return
    elif accion[0] == "t" and accion[1:] in TYPE_DIR and row["category_age"]:
        touch(conn, jid, category_type=accion[1:])
    elif accion != "si" or not row["category_age"]:
        return
    ordenar_carpeta(conn, jid)
    touch(conn, jid, doctrina_req=1)
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    destino = "/".join(p for p in (DOCTRINA_AGE_DIR.get(row["category_age"] or "", ""),
                                   TYPE_DIR.get(row["category_type"] or "", "pelis")) if p)
    send_notification(f"🏠 Se enviará a doctrina ({destino}): {row['torrent_name']}")


def sync_to_doctrina(conn: sqlite3.Connection) -> None:
    if not DOCTRINA_SSH:
        return
    rows = conn.execute(
        "SELECT * FROM jobs WHERE doctrina_synced=0 AND ((status='copied_back' AND tdarr_out_path IS NOT NULL) "
        "OR (status='declined' AND doctrina_req=1))"
    ).fetchall()
    for row in rows:
        ruta = row["tdarr_out_path"] if row["status"] == "copied_back" else resolve_content_path(conn, row)
        if row["status"] == "declined" and (not ruta or not Path(str(ruta).rstrip("/")).exists()):
            ruta = library_dir(row["category_age"], row["category_type"]) / row["torrent_name"]
        if not ruta:
            continue
        local = Path(str(ruta).rstrip("/"))
        if not local.exists():
            continue
        age_dir = DOCTRINA_AGE_DIR.get(row["category_age"] or "", "")
        type_dir = TYPE_DIR.get(row["category_type"] or "", "pelis")
        remote_dir = "/".join(p for p in (DOCTRINA_BASE, age_dir, type_dir) if p)
        mk = subprocess.run(
            # mountpoint: sin el disco montado, la copia llenaría el del sistema de doctrina
            ["ssh", *DOCTRINA_SSH_OPTS, DOCTRINA_SSH,
             f"mountpoint -q {shlex.quote(DOCTRINA_BASE)} || {{ echo 'disco no montado' >&2; exit 1; }}; "
             f"mkdir -p {shlex.quote(remote_dir)}"],
            capture_output=True, text=True, timeout=60,
        )
        if mk.returncode != 0:
            print(f"[doctrina] job {row['id']}: no accesible: {mk.stderr.strip()}", file=sys.stderr)
            return  # sin conexión: se reintenta en el próximo ciclo
        result = subprocess.run(
            ["rsync", "-a", "--copy-links", "--partial", "--protect-args", "-e", shlex.join(["ssh", *DOCTRINA_SSH_OPTS]),
             str(local), f"{DOCTRINA_SSH}:{remote_dir}/"],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            print(f"[doctrina] job {row['id']}: rsync falló: {result.stderr}", file=sys.stderr)
            continue
        touch(conn, row["id"], doctrina_synced=1)
        biblioteca.alta(conn, "doctrina", f"{remote_dir}/{local.name}", local)
        send_notification(f"🏠 Copiado a doctrina ({remote_dir}): {row['torrent_name']}")


# --- borrado diferido del original (subcomando, disparado cada hora por Ofelia) ---
#
# El convertido convive con el original en la biblioteca. DELETE_WARN_DAYS antes de
# delete_after se pide confirmación por Telegram; el original solo se borra (de
# qBittorrent, con sus ficheros) si se confirma: "Sí, ese día" lo borra al llegar la
# fecha y "Borrar ya" en el momento. Sin respuesta no se borra nada.

def run_deferred_delete_once() -> None:
    conn = get_conn()

    to_warn = conn.execute(
        "SELECT * FROM jobs WHERE status='copied_back' AND delete_after IS NOT NULL AND delete_warned=0 "
        f"AND datetime('now') >= datetime(delete_after, '-{DELETE_WARN_DAYS} days')"
    ).fetchall()
    for row in to_warn:
        keyboard = {"inline_keyboard": [
            [{"text": "✅ Sí, bórralo ese día", "callback_data": f"pend:{row['id']}:confirm"}],
            [{"text": "🗑️ Borrar ya", "callback_data": f"pend:{row['id']}:delete_now"}],
            [{"text": "⏳ +7 días", "callback_data": f"pend:{row['id']}:postpone"},
             {"text": "🔒 No borrar", "callback_data": f"pend:{row['id']}:keep"}],
        ]}
        try:
            send_with_keyboard(
                f"🗑️ El {row['delete_after'][:10]} toca borrar el original de: {con_peso(row['torrent_name'], fmt_size(path_size(row['content_path'])))}\n"
                f"La versión convertida ya está en la biblioteca ({row['tdarr_out_path']}).\n"
                "¿Confirmas el borrado?",
                keyboard,
            )
            conn.execute("UPDATE jobs SET delete_warned=1 WHERE id=?", (row["id"],))
            conn.commit()
            print(f"[deferred-delete] job {row['id']}: aviso enviado")
        except Exception:
            print(f"[deferred-delete] job {row['id']}: fallo al avisar, se reintenta:", file=sys.stderr)
            traceback.print_exc()

    due = conn.execute(
        "SELECT * FROM jobs WHERE status='copied_back' AND delete_confirmed=1 "
        "AND delete_after IS NOT NULL AND delete_after <= datetime('now')"
    ).fetchall()
    for row in due:
        pend_delete_now(conn, row)
    if not to_warn and not due:
        print("[deferred-delete] nada que avisar ni borrar")


# --- vídeos 4K vistos en Kodi: mantener / pasar a 1080p / borrar ---
#
# Cada VISTOS_INTERVAL se pregunta a Kodi qué hay visto. Por cada 4K nuevo se manda un mensaje con
# botones y no se hace nada más hasta que se pulsa. Borrar pide una segunda confirmación y pasa
# por qBittorrent si el fichero es un torrent; si es un episodio dentro de un pack, se niega.
# Sin KODI_URL o sin usuario y contraseña de Kodi, todo esto queda desactivado.

KODI_URL = os.environ.get("KODI_URL", "")  # p. ej. http://<kodi>:8080/jsonrpc
KODI_PREFIX = os.environ.get("KODI_PREFIX", "")  # cómo ve Kodi HOST_LIBRARY_BASE, p. ej. nfs://<servidor>/mnt/NFS/Pelis
VISTOS_INTERVAL = 600
PROXMOX_1080_IN = os.environ.get("PROXMOX_1080_IN", "/mnt/nas/tdarr/incoming_1080")
PROXMOX_1080_OUT = os.environ.get("PROXMOX_1080_OUT", "/mnt/nas/tdarr/out_1080")
MARGEN_LIBRE = 10 * 10**9
SUFIJO_1080 = " [1080p]"
_vistos_ultimo = 0.0


def vistos_tabla(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS vistos (id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT UNIQUE NOT NULL, "
        "titulo TEXT, estado TEXT NOT NULL DEFAULT 'nuevo', out_path TEXT, notes TEXT, "
        "created_at TIMESTAMP NOT NULL DEFAULT (datetime('now')))"
    )
    conn.commit()


def vistos_set(conn: sqlite3.Connection, vid: int, **campos) -> None:
    conn.execute(f"UPDATE vistos SET {', '.join(f'{k}=?' for k in campos)} WHERE id=?", (*campos.values(), vid))
    conn.commit()


def carpetas_biblioteca() -> list[Path]:
    return [library_dir(age, tipo) for age in ("adultos", "enanos") for tipo in TYPE_DIR]


def kodi_activo() -> bool:
    return bool(KODI_URL and os.environ.get("KODI_USER") and os.environ.get("KODI_PASS"))


def kodi_vistos(metodo: str, clave: str) -> list[dict]:
    resp = requests.post(KODI_URL, timeout=15, auth=(os.environ["KODI_USER"], os.environ["KODI_PASS"]), json={
        "jsonrpc": "2.0", "id": 1, "method": metodo, "params": {
            "properties": ["file", "playcount", "streamdetails"],
            "filter": {"field": "playcount", "operator": "greaterthan", "value": "0"}}})
    resp.raise_for_status()
    return resp.json().get("result", {}).get(clave) or []


def kodi_rpc(metodo: str, **params) -> dict:
    resp = requests.post(KODI_URL, timeout=15, auth=(os.environ["KODI_USER"], os.environ["KODI_PASS"]), json={
        "jsonrpc": "2.0", "id": 1, "method": metodo, "params": params})
    resp.raise_for_status()
    if "error" in resp.json():
        raise ValueError(resp.json()["error"])
    return resp.json().get("result")


def kodi_actualizar(conn: sqlite3.Connection) -> None:
    """Si han cambiado los vídeos de la biblioteca, Kodi la escanea (y quita lo que ya no está)."""
    if not kodi_activo():
        return
    ahora = {os.path.join(d, f) for raiz in carpetas_biblioteca() for d, _, fs in os.walk(raiz) for f in fs
             if f.lower().endswith(tuple("." + e for e in VIDEO_EXTS))}
    antes = set(json.loads(get_meta(conn, "kodi_ficheros") or "[]"))
    if not ahora or ahora == antes:
        return
    quitados = antes - ahora
    try:
        # pedir un escaneo durante otro lo detiene: se espera al siguiente ciclo
        if kodi_rpc("XBMC.GetInfoBooleans", booleans=["Library.IsScanning"])["Library.IsScanning"]:
            return
        # si falta más de la mitad es más probable un disco sin montar que un borrado
        if quitados and len(quitados) <= len(antes) / 2:
            kodi_rpc("VideoLibrary.Clean", showdialogs=False)
        kodi_rpc("VideoLibrary.Scan", showdialogs=False)
    except requests.ConnectionError:
        return  # Kodi apagado: se reintenta en el próximo ciclo
    except (requests.RequestException, ValueError) as exc:
        print(f"[kodi] no he podido actualizar la biblioteca: {exc}", file=sys.stderr)
        return
    set_meta(conn, "kodi_ficheros", json.dumps(sorted(ahora)))
    print(f"[kodi] biblioteca: {len(ahora - antes)} nuevos, {len(quitados)} quitados")


def es_4k(item: dict) -> bool:
    for v in (item.get("streamdetails") or {}).get("video") or []:
        if v.get("width") or v.get("height"):
            return v.get("width", 0) > 2000 or v.get("height", 0) > 1200
    return "2160" in os.path.basename(item["file"])


def ruta_local(fichero: str) -> Path | None:
    """Ruta en pepecono de un fichero de Kodi, solo si está dentro de la biblioteca."""
    if not fichero.startswith(KODI_PREFIX + "/"):
        return None
    ruta = Path(os.path.normpath(str(HOST_LIBRARY_BASE) + fichero[len(KODI_PREFIX):]))
    raices = carpetas_biblioteca()
    return ruta if any(r in ruta.parents for r in raices) else None


def vistos_preguntar(vid: int, titulo: str) -> None:
    send_with_keyboard(f"👀 Visto en 4K: {titulo}\n¿Qué hago con él?", {"inline_keyboard": [
        [{"text": "🔒 Mantener 4K", "callback_data": f"vis:{vid}:keep"}],
        [{"text": "📉 Pasar a 1080p", "callback_data": f"vis:{vid}:1080"}],
        [{"text": "🗑️ Borrar", "callback_data": f"vis:{vid}:del"}]]})


def vistos_confirmar_borrado(vid: int, texto: str) -> None:
    send_with_keyboard(texto, {"inline_keyboard": [[
        {"text": "🗑️ Sí, borrar", "callback_data": f"vis:{vid}:del2"},
        {"text": "🔒 No", "callback_data": f"vis:{vid}:keep"}]]})


def vistos_buscar(conn: sqlite3.Connection) -> None:
    global _vistos_ultimo
    if not kodi_activo() or time.time() - _vistos_ultimo < VISTOS_INTERVAL:
        return
    _vistos_ultimo = time.time()
    try:
        items = kodi_vistos("VideoLibrary.GetMovies", "movies") + kodi_vistos("VideoLibrary.GetEpisodes", "episodes")
    except (requests.RequestException, ValueError):
        return  # Kodi apagado: lo normal
    for item in items:
        ruta = ruta_local(item["file"])
        if ruta is None or not es_4k(item) or not ruta.is_file():
            continue
        conn.execute("INSERT OR IGNORE INTO vistos (path, titulo) VALUES (?, ?)", (str(ruta), ruta.name))
        conn.commit()
    for row in conn.execute("SELECT * FROM vistos WHERE estado='nuevo'").fetchall():
        vistos_preguntar(row["id"], row["titulo"])
        vistos_set(conn, row["id"], estado="preguntado")  # si el envío falla, se reintenta


def vistos_borrar(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    ruta = Path(row["path"])
    real = Path(os.path.realpath(ruta))                 # si es un enlace al segundo disco
    try:
        # si qBittorrent no responde salta la excepción y no se borra nada
        client = QBittorrentClient(QBIT_WEBUI_URL, QBIT_WEBUI_USER, QBIT_WEBUI_PASS)
        for t in client.list_completed_torrents():
            base = translate_container_path(t["content_path"]).rstrip("/")
            if str(real) == base:
                client.delete_torrent(t["hash"], delete_files=True)
                if real != ruta:
                    ruta.unlink(missing_ok=True)
                break
            if str(ruta) == base:
                client.delete_torrent(t["hash"], delete_files=True)
                break
            if str(ruta).startswith(base + "/"):
                vistos_set(conn, row["id"], estado="mantener", notes="dentro de un pack")
                send_notification(f"⚠️ {row['titulo']} está dentro de un torrent con más ficheros; no lo borro.")
                return
        else:
            borrar_enlazado(ruta)
        biblioteca.baja(conn, "pepecono", ruta)
        vistos_set(conn, row["id"], estado="borrado")
        send_notification(f"🗑️ Borrado: {row['titulo']}")
    except Exception as exc:
        send_notification(f"⚠️ No he podido borrar {row['titulo']}: {exc}")


def handle_vis_callback(conn: sqlite3.Connection, parts: list[str]) -> None:
    if len(parts) < 3:
        return
    row = conn.execute("SELECT * FROM vistos WHERE id=?", (int(parts[1]),)).fetchone()
    if row is None:
        return
    accion, estado = parts[2], row["estado"]
    if accion == "keep" and estado in ("preguntado", "confirmar", "lista"):
        vistos_set(conn, row["id"], estado="mantener")
        send_notification(f"🔒 Se mantiene en 4K: {row['titulo']}")
    elif accion == "1080" and estado == "preguntado":
        vistos_set(conn, row["id"], estado="pedida")
        send_notification(f"📉 En cola para 1080p: {row['titulo']}")
    elif accion == "del" and estado == "preguntado":
        vistos_set(conn, row["id"], estado="confirmar")
        vistos_confirmar_borrado(row["id"], f"¿Borrar del todo {row['titulo']}? También deja de compartirse.")
    elif accion == "del2" and estado in ("confirmar", "lista"):
        vistos_borrar(conn, row)


def _tamano_libre(remoto: str) -> int:
    out = _ssh(f"df -B1 --output=avail {shlex.quote(remoto)} | tail -1").stdout.strip()
    return int(out) if out.isdigit() else 0


def vistos_convertir(conn: sqlite3.Connection) -> None:
    pedidas = conn.execute("SELECT * FROM vistos WHERE estado IN ('pedida', 'copiada')").fetchall()
    if not pedidas or not proxmox_reachable():
        return
    for row in pedidas:
        origen = Path(row["path"])
        remoto = f"{PROXMOX_1080_IN}/{origen.name}"
        if row["estado"] == "pedida":
            if not origen.is_file():
                vistos_set(conn, row["id"], estado="error", notes="no existe")
                continue
            if _tamano_libre(PROXMOX_1080_IN) < 2 * origen.stat().st_size + MARGEN_LIBRE:
                if row["notes"] != "sin_espacio":
                    vistos_set(conn, row["id"], notes="sin_espacio")
                    send_notification(f"⚠️ No hay sitio en juegos para pasar a 1080p: {row['titulo']}. Lo reintento.")
                continue
            if rsync_to_proxmox(str(origen), PROXMOX_1080_IN):
                vistos_set(conn, row["id"], estado="copiada", notes=None)
                biblioteca.alta(conn, "juegos", remoto, origen)
            continue
        if proxmox_path_exists(remoto):
            continue  # Tdarr aún no ha terminado (borra el origen al acabar)
        salida = f"{PROXMOX_1080_OUT}/{origen.stem}.mkv"
        if not proxmox_path_exists(salida):
            continue
        destino = origen.with_name(origen.stem + SUFIJO_1080 + ".mkv")
        if not rsync_back(salida, destino, False) or not destino.is_file() or destino.stat().st_size == 0:
            continue
        _ssh(f"rm -f -- {shlex.quote(salida)}")
        biblioteca.baja(conn, "juegos", remoto, salida)
        biblioteca.alta(conn, "pepecono", destino)
        vistos_set(conn, row["id"], estado="lista", out_path=str(destino))
        vistos_confirmar_borrado(row["id"], f"✅ Versión 1080p lista: {destino.name}\n¿Borro el 4K?")


# --- bucle principal ---
#
# Dos hilos, cada uno con su propia conexión sqlite (WAL permite esto sin líos):
# el principal solo hace long-polling de Telegram (tiene que quedarse fino y
# responsivo); el de fondo hace rsync hacia/desde Proxmox, que puede tardar
# minutos con archivos grandes -- si eso viviera en el bucle de Telegram, el
# bot se queda mudo (sin responder a comandos ni botones) mientras dura la
# copia, que es justo lo que pasaba antes de este cambio.

def background_worker() -> None:
    conn = get_conn()
    vistos_tabla(conn)
    while True:
        try:
            cerrar_4k_hevc_antiguos(conn)
            sync_pending_to_proxmox(conn)
            check_conversions(conn)
            sync_to_doctrina(conn)
            vistos_buscar(conn)
            vistos_convertir(conn)
            kodi_actualizar(conn)
            biblioteca.mantenimiento(sys.modules[__name__], conn)
            tras_visto.ciclo(sys.modules[__name__], conn)
        except Exception:
            print("[worker] error en el hilo de fondo, se continúa:", file=sys.stderr)
            traceback.print_exc()
        time.sleep(PROXMOX_SYNC_INTERVAL)


def main_loop() -> None:
    conn = get_conn()
    vistos_tabla(conn)  # antes de atender botones

    try:
        tg_call(
            "setMyCommands",
            commands=json.dumps([
                {"command": "pendientes", "description": "Jobs en cola, con botones por item"},
                {"command": "sinprogramar", "description": "Descargas sin job, con botones por item"},
                {"command": "status", "description": "Pipeline y lo que hay en cada servidor"},
                {"command": "espacio", "description": "Espacio libre en cada equipo"},
                {"command": "catalogo", "description": "Explorar el catálogo de los tres servidores"},
                {"command": "buscar", "description": "Buscar en HD-Olimpo: /buscar <título>"},
            ]),
        )
    except Exception:
        print("[orchestrator] no se pudo registrar el menú de comandos:", file=sys.stderr)
        traceback.print_exc()

    threading.Thread(target=background_worker, daemon=True).start()

    import web  # la web de la cola (web.py), en su propio hilo
    web.arrancar(sys.modules[__name__])

    print("[orchestrator] arrancado")
    while True:
        try:
            poll_telegram_updates(conn)  # bloquea hasta 25s (pacing natural del bucle)
            process_incoming_file(conn)
        except Exception:
            print("[orchestrator] error en el bucle principal, se continúa:", file=sys.stderr)
            traceback.print_exc()
            time.sleep(5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--deferred-delete-once", action="store_true")
    args = parser.parse_args()

    if args.deferred_delete_once:
        run_deferred_delete_once()
    else:
        main_loop()
