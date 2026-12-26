"""Web de la cola: lo mismo que /status y /pendientes del bot, en una página.

Corre en un hilo del propio orquestador (mismo contenedor, misma base de datos). Las acciones
llaman a las mismas funciones que los botones de Telegram, así que el chat se entera de todo
lo que se hace desde aquí. Solo biblioteca estándar: http.server.

    GET  /              la página (web/index.html)
    GET  /api/estado    trabajos, Tdarr (nodo, trabajadores, ficheros) y qBittorrent sin programar
    GET  /api/tras_visto  tareas «tras verlo» (POST: {"accion": "borrar"|"preguntar", "ficheros": […]} o {"cancelar": [ids]})
    GET  /api/vistos    lo visto en cada cuenta de Trakt (de la web de películas, COLA_URL), por clave de la biblioteca
    GET  /api/espacio   el mismo informe que /espacio (lento: ssh a juegos y doctrina)
    GET  /api/biblioteca  vídeos de los tres servidores con sus códecs (biblioteca.py; ?nuevo=1 repasa los discos)
    POST /api/gestion   {"op": "borrar"|"mover", "elegidos": [[servidor, ruta]…], "servidor", "carpeta", "confirmado"}
    POST /api/accion    {"id": 12, "accion": "mot:cpu"}, {"hash": "...", "accion": "go"} o {"nodo": "pausar"}
"""
from __future__ import annotations

import hmac
import json
import os
import re
import socket
import sqlite3
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType

import requests

import biblioteca
import gestion
import tras_visto

WEB_PORT = int(os.environ.get("WEB_PORT", "8801"))
PROXY_HOST = os.environ.get("PROXY_HOST", "swag")  # el único que puede decir quién es el usuario
# La web de películas, que sirve esta página como pestaña: dice el usuario de tinyauth con esta clave compartida
CLAVE_WEB = os.environ.get("WEB_PROXY_CLAVE", "")
INDEX = Path(__file__).with_name("web") / "index.html"

t: ModuleType  # el módulo del orquestador; lo fija arrancar()

_cache: dict[str, tuple[float, object]] = {}
_lock = threading.Lock()


def cacheado(clave: str, ttl: float, fn):
    with _lock:
        hit = _cache.get(clave)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    valor = fn()
    with _lock:
        _cache[clave] = (time.time(), valor)
    return valor


def vistos_trakt() -> dict:
    """Lo visto en cada cuenta de Trakt (de la web de películas), por la misma clave que agrupa la biblioteca.

    {"cuentas": {"yo": {"usuario", "cuando", "por_clave": {"pelicula|rey leon 1994": {...}, "serie|bluey": {...}}}}}
    """
    if not t.COLA_URL:
        return {"cuentas": {}, "error": "falta COLA_URL"}
    try:
        d = requests.get(f"{t.COLA_URL}/api/trakt/vistos", timeout=20).json()
    except (requests.RequestException, ValueError) as exc:
        return {"cuentas": {}, "error": str(exc)}
    import catalogo as cat
    out = {}
    for cuenta, v in d.items():
        por = {}
        for x in v.get("items", []):
            dato = {"nota": x.get("nota"), "completa": x.get("completa"), "temporadas": x.get("temporadas"), "eps": x.get("eps"),
                    "titulo": (x.get("titulos") or ["?"])[0], "k": x.get("k")}
            for titulo in x.get("titulos", []):
                if x["tipo"] == "tv":
                    por.setdefault("serie|" + cat.clave(titulo, "serie"), dato)
                    continue
                for anio in ([x["año"] - 1, x["año"], x["año"] + 1] if x.get("año") else [None]):
                    nombre = f"{titulo} ({anio})" if anio else titulo
                    for tipo in ("pelicula", "documental"):
                        por.setdefault(f"{tipo}|{cat.clave(nombre, tipo)}", dato)
        out[cuenta] = {"usuario": v.get("usuario"), "conectado": v.get("conectado"), "cuando": v.get("cuando"),
                       "por_clave": por}
    return {"cuentas": out}


def olvidar(*claves: str) -> None:
    with _lock:
        for c in claves:
            _cache.pop(c, None)


# --- formato deducido del nombre (lo que hay antes de que Tdarr lo analice) ---

def formato_nombre(nombre: str) -> dict:
    n = nombre.lower()
    res = next((r for r, pat in (("2160p", r"2160p|\b4k\b|\buhd\b"), ("1080p", r"1080[pi]"),
                                 ("720p", r"720p"), ("576p", r"576p"), ("480p", r"480p")) if re.search(pat, n)), "")
    codec = next((c for c, pat in (("HEVC", r"hevc|[xh]\.?265"), ("AVC", r"\bavc\b|[xh]\.?264"),
                                   ("VC-1", r"vc-?1"), ("AV1", r"\bav1\b"), ("MPEG-2", r"mpeg-?2")) if re.search(pat, n)), "")
    hdr = next((h for h, pat in (("DV", r"\bdv\b|dolby.?vision"), ("HDR10+", r"hdr10\+"), ("HDR", r"hdr")) if re.search(pat, n)), "")
    origen = next((o for o, pat in (("Remux", r"remux"), ("Blu-ray", r"bluray|\.iso$|\biso\b"), ("WEB-DL", r"web-?dl|webrip"))
                   if re.search(pat, n)), "")
    return {"res": res, "codec": codec, "hdr": hdr, "origen": origen}


# --- Tdarr ---

def tdarr_post(coleccion: str, modo: str = "getAll") -> object:
    r = requests.post(f"{t.TDARR_API_URL}/api/v2/cruddb", timeout=10,
                      json={"data": {"collection": coleccion, "mode": modo}})
    r.raise_for_status()
    return r.json()


def tdarr_estado() -> dict:
    """Nodo (pausado o no), trabajadores con su progreso y ficheros que conoce Tdarr."""
    out: dict = {"ok": False, "nodos": [], "trabajos": [], "ficheros": {}, "error": ""}
    try:
        nodos = requests.get(f"{t.TDARR_API_URL}/api/v2/get-nodes", timeout=8).json()
        for nid, nodo in nodos.items():
            out["nodos"].append({"id": nid, "nombre": nodo.get("nodeName"), "pausado": bool(nodo.get("nodePaused")),
                                 "limites": nodo.get("workerLimits") or {}})
            for w in (nodo.get("workers") or {}).values():
                if w.get("file"):
                    out["trabajos"].append({
                        "fichero": w.get("file"), "pct": w.get("percentage"), "eta": w.get("ETA"),
                        "fps": w.get("fps"), "tipo": w.get("workerType"), "estado": w.get("status")})
        for f in tdarr_post("FileJSONDB"):
            out["ficheros"][f["_id"]] = {
                "codec": f.get("video_codec_name"), "res": f.get("video_resolution"),
                "mb": f.get("file_size"), "decision": f.get("TranscodeDecisionMaker"),
                "salud": f.get("HealthCheck"), "contenedor": f.get("container"), "prioridad": prioridad(f.get("bumped"))}
        out["ok"] = True
    except Exception as exc:  # juegos apagado: lo normal de día
        out["error"] = str(exc) if "Max retries" not in str(exc) else "no responde (¿juegos apagado?)"
    return out


def prioridad(bumped) -> str:
    """bumped de Tdarr: una fecha (número) = subido, -1 = bajado, false = normal."""
    if bumped in (None, False, 0):
        return "normal"
    return "baja" if bumped == -1 else "alta"


def ficheros_de(src: str, ficheros: dict) -> dict:
    base = ruta_tdarr(src.rstrip("/"))
    return {r: i for r, i in ficheros.items() if r == base or r.startswith(base + "/")}


def acciones_tdarr(ficheros: list[dict]) -> list[dict]:
    """Subir o bajar en la cola de Tdarr lo que aún espera turno."""
    en_cola = [f for f in ficheros if f.get("decision") == "Queued" and f.get("pct") is None]
    if not en_cola:
        return []
    prios = {f["prioridad"] for f in en_cola}
    a = lambda clave, texto: {"accion": clave, "texto": texto, "peligro": False}
    res = []
    if prios != {"alta"}:
        res.append(a("prio:alta", "⬆️ Pasar delante en Tdarr"))
    if prios != {"normal"}:
        res.append(a("prio:normal", "↕️ Orden normal"))
    if prios != {"baja"}:
        res.append(a("prio:baja", "⬇️ Dejar para el final"))
    return res


def tdarr_prioridad(src: str, nivel: str) -> int:
    """Cambia el bumped de los ficheros del trabajo que siguen en cola. Devuelve cuántos."""
    valor = {"alta": int(time.time() * 1000), "normal": False, "baja": -1}[nivel]
    n = 0
    for ruta, info in ficheros_de(src, tdarr_estado()["ficheros"]).items():
        if info.get("decision") != "Queued":
            continue
        r = requests.post(f"{t.TDARR_API_URL}/api/v2/cruddb", timeout=10, json={"data": {
            "collection": "FileJSONDB", "mode": "update", "docID": ruta, "obj": {"bumped": valor}}})
        r.raise_for_status()
        n += 1
    return n


def tdarr_pausar(pausar: bool) -> str:
    nodos = requests.get(f"{t.TDARR_API_URL}/api/v2/get-nodes", timeout=8).json()
    if not nodos:
        return "Tdarr no tiene nodos conectados."
    for nid in nodos:
        r = requests.post(f"{t.TDARR_API_URL}/api/v2/update-node", timeout=10,
                          json={"data": {"nodeID": nid, "nodeUpdates": {"nodePaused": pausar}}})
        r.raise_for_status()
    return "Nodo pausado." if pausar else "Nodo en marcha: Tdarr empieza con lo que tenga en cola."


def ruta_tdarr(src: str) -> str:
    """Ruta en juegos -> ruta dentro del contenedor de Tdarr."""
    if src.startswith(t.PROXMOX_SHARED + "/"):
        return t.TDARR_SHARED + src[len(t.PROXMOX_SHARED):]
    return src


# --- trabajos ---

def etapa(row: sqlite3.Row, conv: dict | None) -> tuple[str, str]:
    """(clave, texto) de dónde está cada trabajo en el camino."""
    s = row["status"]
    if s == "pending_category":
        return "clasificar", "Esperando Enanos/Adultos"
    if s == "pending_type":
        return "clasificar", "Esperando el tipo"
    if s == "queued_tdarr":
        if not row["tdarr_src_path"]:
            if row["motor"] != "iso" and t.es_iso_nombre(row["torrent_name"]):
                return "copiar", "ISO: irá a HandBrake sin preguntar"
            if row["motor"] != "iso" and t.es_4k_hevc(row["torrent_name"]):
                return "copiar", "Ya es 4K HEVC: se descartará"
            if row["motor"] not in t.PROXMOX_MOTOR_DIR:
                return "motor", "Esperando motor"
            return "copiar", f"Esperando copia a juegos ({t.MOTOR_ETIQUETA.get(row['motor'], row['motor'])})"
        if conv and conv.get("pct") is not None:
            return "tdarr", f"Convirtiendo {float(conv['pct']):.0f} %"
        return "tdarr", "En juegos, en cola de Tdarr"
    if s == "copied_back":
        if row["delete_after"]:
            d = (row["delete_after"] or "")[:10]
            return "biblioteca", f"Convertido; el original se borra el {d}" + (" (confirmado)" if row["delete_confirmed"] else "")
        return "biblioteca", "Convertido; el original se queda"
    if s == "deleted":
        return "hecho", "Hecho: original borrado"
    if s == "declined":
        if row["doctrina_req"] and not row["doctrina_synced"]:
            return "hecho", "Sin convertir; esperando copia a doctrina"
        return "hecho", "Descartado" + (f" ({row['notes']})" if row["notes"] and row["notes"] not in ("stuck_notified",) else "")
    if s == "error":
        return "error", "Error" + (f": {row['notes']}" if row["notes"] else "")
    return s, s


def acciones(row: sqlite3.Row) -> list[dict]:
    """Los mismos botones que pend_detail (y la pregunta de categoría), como acciones de la web."""
    a = lambda clave, texto, peligro=False: {"accion": clave, "texto": texto, "peligro": peligro}
    s, res = row["status"], []
    if s == "pending_category":
        res += [a("edad:enanos", "👶 Enanos"), a("edad:adultos", "🧑 Adultos")]
    elif s == "pending_type":
        res += [a(f"tipo1:{v}", txt) for v, txt in t.TIPO_BOTON.items()]
    elif s == "queued_tdarr" and t.motor_elegible(row):
        res += [a(f"mot:{m}", f"⚙️ {t.MOTOR_ETIQUETA.get(m, m)}") for m in t.MOTORES_ELEGIBLES]
    elif s == "copied_back":
        if row["delete_after"] and not row["delete_confirmed"]:
            res.append(a("confirm", "✅ Borrar el original el día previsto"))
        if row["delete_after"]:
            res += [a("postpone", "⏳ +7 días"), a("keep", "🔒 No borrar")]
        res.append(a("delete_now", "🗑️ Borrar original ya", True))
    elif s == "error":
        res.append(a("reintentar", "🔁 Reintentar"))
    elif s == "declined" and not row["doctrina_synced"] and t.DOCTRINA_SSH and not row["doctrina_req"]:
        if row["category_age"]:
            res.append(a("doc:si", "🏠 Enviar a doctrina"))
        else:
            res += [a("doc:enanos", "🏠 A doctrina (Enanos)"), a("doc:adultos", "🏠 A doctrina (Adultos)")]
    if s in ("pending_category", "pending_type", "queued_tdarr", "error"):
        res.append(a("decline", "❌ Descartar", True))
    if s in ("pending_category", "queued_tdarr", "error") and row["category_type"] in t.TYPE_DIR:
        res += [a(f"tipo:{v}", f"↪️ {txt}") for v, txt in t.TIPO_BOTON.items() if v != row["category_type"]]
    return res


def tamano(ruta: str | None) -> int | None:
    if not ruta:
        return None
    return cacheado("tam:" + ruta, 600, lambda: t.path_size(ruta))


def trabajos(conn: sqlite3.Connection, td: dict) -> list[dict]:
    en_curso = {os.path.basename(w["fichero"]): w for w in td["trabajos"]}
    out = []
    for row in conn.execute("SELECT * FROM jobs ORDER BY updated_at DESC").fetchall():
        activo = row["status"] not in ("declined", "deleted")
        src = row["tdarr_src_path"]
        ficheros, conv = [], None
        if src and row["status"] == "queued_tdarr":
            for ruta, info in ficheros_de(src, td["ficheros"]).items():
                w = en_curso.get(os.path.basename(ruta))
                ficheros.append({"nombre": os.path.basename(ruta), **info,
                                 "pct": w.get("pct") if w else None, "eta": w.get("eta") if w else None})
                if w:
                    conv = w
            ficheros.sort(key=lambda f: f["nombre"])
        clave, texto = etapa(row, conv)
        orig = tamano(row["content_path"]) if activo else None
        conv_tam = tamano(row["tdarr_out_path"]) if row["status"] == "copied_back" else None
        out.append({
            "id": row["id"], "nombre": row["torrent_name"], "estado": row["status"],
            "etapa": clave, "texto": texto, "activo": activo,
            "edad": row["category_age"], "tipo": row["category_type"], "motor": row["motor"],
            "formato": formato_nombre(row["torrent_name"]),
            "tam_original": orig, "tam_convertido": conv_tam,
            "descargado": row["completed_at"], "copiado_juegos": row["synced_at"],
            "actualizado": row["updated_at"], "borrar_el": row["delete_after"],
            "doctrina": bool(row["doctrina_synced"]), "doctrina_pedida": bool(row["doctrina_req"]),
            "en_juegos": src, "en_biblioteca": row["tdarr_out_path"], "notas": row["notes"],
            "ficheros": ficheros, "acciones": acciones_tdarr(ficheros) + acciones(row),
            "pasos": {
                "descargado": True,
                "clasificado": bool(row["category_age"] and row["category_type"]),
                "juegos": bool(src) or row["status"] in ("copied_back", "deleted"),
                "tdarr": row["status"] in ("copied_back", "deleted"),
                "biblioteca": row["status"] in ("copied_back", "deleted"),
                "doctrina": bool(row["doctrina_synced"]),
            },
        })
    return out


# --- 4K vistos en Kodi -> 1080p (tabla vistos del bot) ---

VISTO_TEXTO = {
    "nuevo": "Visto en 4K: se va a preguntar qué hacer",
    "preguntado": "Visto en 4K: ¿qué hago?",
    "pedida": "Pedido 1080p: esperando copia a juegos",
    "copiada": "En juegos, en cola de Tdarr (→ 1080p)",
    "lista": "Versión 1080p lista: ¿borro el 4K?",
    "confirmar": "¿Borrar del todo?",
    "error": "Error",
}


def vistos(conn: sqlite3.Connection, td: dict) -> list[dict]:
    en_curso = {os.path.basename(w["fichero"]): w for w in td["trabajos"]}
    out = []
    for row in conn.execute("SELECT * FROM vistos WHERE estado NOT IN ('mantener', 'borrado') ORDER BY id").fetchall():
        nombre = Path(row["path"]).name
        a = lambda clave, texto, peligro=False: {"accion": clave, "texto": texto, "peligro": peligro}
        acc, ficheros, texto = [], [], VISTO_TEXTO.get(row["estado"], row["estado"])
        if row["estado"] == "preguntado":
            acc = [a("1080", "📉 Pasar a 1080p"), a("keep", "🔒 Mantener 4K"), a("del", "🗑️ Borrar", True)]
        elif row["estado"] in ("lista", "confirmar"):
            acc = [a("del", "🗑️ Borrar el 4K" if row["estado"] == "lista" else "🗑️ Sí, borrar", True), a("keep", "🔒 Mantener 4K")]
        elif row["estado"] == "copiada":
            ruta = f"{t.TDARR_SHARED}{t.PROXMOX_1080_IN[len(t.PROXMOX_SHARED):]}/{nombre}"
            info = td["ficheros"].get(ruta)
            if info:
                w = en_curso.get(nombre)
                ficheros = [{"nombre": nombre, **info, "pct": w.get("pct") if w else None, "eta": w.get("eta") if w else None}]
                if w and w.get("pct") is not None:
                    texto = f"Pasando a 1080p {float(w['pct']):.0f} %"
                acc = acciones_tdarr(ficheros)
        if row["notes"] == "sin_espacio":
            texto += " (no había sitio en juegos; se reintenta)"
        elif row["notes"]:
            texto += f": {row['notes']}"
        out.append({"id": row["id"], "nombre": row["titulo"] or nombre, "estado": row["estado"], "texto": texto,
                    "formato": formato_nombre(nombre), "tam": tamano(row["path"]),
                    "tam_1080": tamano(row["out_path"]) if row["out_path"] else None,
                    "ruta": row["path"], "ruta_1080": row["out_path"], "ficheros": ficheros, "acciones": acc})
    return out


def accion_visto(conn: sqlite3.Connection, vid: int, accion: str, quien: str = "") -> str:
    row = conn.execute("SELECT * FROM vistos WHERE id=?", (vid,)).fetchone()
    if row is None:
        return "Ya no está en la lista."
    if accion.startswith("prio:"):
        nivel = accion[5:]
        if row["estado"] != "copiada" or nivel not in ("alta", "normal", "baja"):
            return "No está en la cola de Tdarr."
        n = tdarr_prioridad(f"{t.PROXMOX_1080_IN}/{Path(row['path']).name}", nivel)
        if n:
            t.send_notification(f"{'⬆️ Pasa delante' if nivel == 'alta' else '⬇️ Queda para el final' if nivel == 'baja' else '↕️ Orden normal'}"
                                f" en Tdarr (desde la web{quien}): {row['titulo']}")
        return f"Hecho: {n} fichero(s)." if n else "No le queda nada en cola en Tdarr."
    if accion == "del":
        if row["estado"] not in ("preguntado", "lista", "confirmar"):
            return "Ya no se puede borrar desde aquí (¿ha cambiado de estado?). Recarga."
        t.vistos_set(conn, vid, estado="confirmar")  # la web ya ha pedido confirmación
        t.handle_vis_callback(conn, ["vis", str(vid), "del2"])
        return "Hecho."
    if accion not in ("keep", "1080"):
        return "Acción desconocida."
    antes = row["estado"]
    t.handle_vis_callback(conn, ["vis", str(vid), accion])
    despues = conn.execute("SELECT estado FROM vistos WHERE id=?", (vid,)).fetchone()["estado"]
    return "Hecho." if despues != antes else "Esa acción ya no vale para este vídeo. Recarga."


def sin_programar(conn: sqlite3.Connection) -> dict:
    try:
        client = t.QBittorrentClient(t.QBIT_WEBUI_URL, t.QBIT_WEBUI_USER, t.QBIT_WEBUI_PASS)
        conocidos = {r["info_hash"] for r in conn.execute("SELECT info_hash FROM jobs")}
        return {"ok": True, "torrents": [
            {"hash": x.get("hash"), "nombre": x.get("name"), "tam": x.get("size"),
             "categoria": x.get("category"), "formato": formato_nombre(x.get("name") or "")}
            for x in client.list_completed_torrents() if x.get("hash") not in conocidos]}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "torrents": []}


def estado() -> dict:
    conn = t.get_conn()
    try:
        td = cacheado("tdarr", 15, tdarr_estado)
        return {
            "hora": time.strftime("%Y-%m-%d %H:%M:%S"),
            "tdarr": {k: td[k] for k in ("ok", "nodos", "trabajos", "error")},
            "trabajos": trabajos(conn, td),
            "vistos": vistos(conn, td),
            "sin_programar": cacheado("qbit", 60, lambda: sin_programar(conn)),
            "motores": t.MOTOR_ETIQUETA,
            "doctrina": bool(t.DOCTRINA_SSH),
            "url_tdarr": os.environ.get("TDARR_WEB_URL", t.TDARR_API_URL),
        }
    finally:
        conn.close()


# --- acciones: las mismas funciones que los botones de Telegram ---

def _callback_falso(row: sqlite3.Row) -> dict:
    """handle_tdarr_callback edita el mensaje original de Telegram: se le da el que guardó la fila."""
    return {"message": {"chat": {"id": row["telegram_chat_id"] or t.TELEGRAM_CHAT_ID},
                        "message_id": row["telegram_msg_id"] or 0}}


def accion_trabajo(conn: sqlite3.Connection, jid: int, accion: str, quien: str = "") -> str:
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    if row is None:
        return "Ese trabajo ya no existe."
    if accion.startswith("prio:"):
        nivel = accion[5:]
        if row["status"] != "queued_tdarr" or not row["tdarr_src_path"] or nivel not in ("alta", "normal", "baja"):
            return "Ese trabajo no está en la cola de Tdarr."
        n = tdarr_prioridad(row["tdarr_src_path"], nivel)
        if not n:
            return "No le queda nada en cola en Tdarr."
        texto = {"alta": "⬆️ Pasa delante en Tdarr", "normal": "↕️ Orden normal en Tdarr",
                 "baja": "⬇️ Queda para el final en Tdarr"}[nivel]
        t.send_notification(f"{texto} ({n} fichero(s), desde la web{quien}): {row['torrent_name']}")
        return f"{texto}: {n} fichero(s)."
    validas = {a["accion"] for a in acciones(row)}
    if accion not in validas:
        return "Esa acción ya no vale para este trabajo (¿ha cambiado de estado?). Recarga."
    clave, _, valor = accion.partition(":")
    if clave == "edad":
        if row["telegram_msg_id"]:
            t.handle_tdarr_callback(conn, _callback_falso(row), ["tdarr", str(jid), "cat", valor])
        elif row["category_type"]:
            t.touch(conn, jid, category_age=valor, status="queued_tdarr")
            t.ordenar_carpeta(conn, jid)
        else:
            t.touch(conn, jid, category_age=valor, status="pending_type")
    elif clave == "tipo1":
        if row["telegram_msg_id"]:
            t.handle_tdarr_callback(conn, _callback_falso(row), ["tdarr", str(jid), "type", valor])
        else:
            t.touch(conn, jid, category_type=valor, status="queued_tdarr")
            t.ordenar_carpeta(conn, jid)
    elif clave == "mot":
        t.handle_motor_callback(conn, ["mot", str(jid), valor])
    elif clave == "tipo":
        t.handle_pend_callback(conn, ["pend", str(jid), "tipo", valor])
    elif clave == "doc":
        t.handle_doctrina_callback(conn, _callback_falso(row), ["doc", str(jid), valor])
    elif clave == "reintentar":
        t.touch(conn, jid, status="queued_tdarr", notes=None, tdarr_src_path=None, synced_at=None,
                motor_asked=1 if row["motor"] else 0)
        t.send_notification(f"🔁 Reintento (desde la web): {row['torrent_name']}")
    else:
        t.handle_pend_callback(conn, ["pend", str(jid), clave])
    return "Hecho."


def accion_torrent(conn: sqlite3.Connection, info_hash: str, accion: str) -> str:
    if accion not in ("go", "ignore"):
        return "Acción desconocida."
    if conn.execute("SELECT 1 FROM jobs WHERE info_hash=?", (info_hash,)).fetchone():
        return "Ese torrent ya está en la cola."
    t.handle_unsched_callback(conn, ["unsched", info_hash, accion])
    return "Hecho."


# --- servidor ---

class Manejador(BaseHTTPRequestHandler):
    server_version = "cola-tdarr"

    def log_message(self, fmt, *args):  # sin una línea por petición en el log del bot
        pass

    def _json(self, datos: object, codigo: int = 200) -> None:
        cuerpo = json.dumps(datos, ensure_ascii=False, default=str).encode()
        self.send_response(codigo)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)

    def do_GET(self):
        try:
            if self.path in ("/", "/index.html"):
                cuerpo = INDEX.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(cuerpo)))
                self.end_headers()
                self.wfile.write(cuerpo)
            elif self.path == "/api/tras_visto":
                conn = t.get_conn()
                try:
                    self._json({"tareas": tras_visto.lista(conn), "sembrar_horas": tras_visto.SEMBRAR_H})
                finally:
                    conn.close()
            elif self.path == "/api/vistos":
                self._json(cacheado("vistos_trakt", 300, vistos_trakt))
            elif self.path == "/api/estado":
                self._json(estado())
            elif self.path in ("/api/biblioteca", "/api/biblioteca?nuevo=1"):
                self._json({**biblioteca.biblioteca(t, nuevo=self.path.endswith("nuevo=1")), "tareas": gestion.tareas})
            elif self.path == "/api/espacio":
                self._json({"texto": cacheado("espacio", 120, t.build_space_report)})
            else:
                self._json({"error": "no existe"}, 404)
        except Exception as exc:
            traceback.print_exc()
            self._json({"error": str(exc)}, 500)

    def _usuario_tinyauth(self) -> str:
        """El usuario que ha entrado por tinyauth. La cabecera solo vale si la petición viene de SWAG."""
        if CLAVE_WEB and hmac.compare_digest(self.headers.get("X-Cine-Clave", ""), CLAVE_WEB):
            return self.headers.get("Remote-User", "")
        try:
            proxy = socket.gethostbyname_ex(PROXY_HOST)[2]
        except OSError:
            return ""
        return self.headers.get("Remote-User", "") if self.client_address[0] in proxy else ""

    def _gestion(self, usuario: str) -> None:
        datos = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        conn = t.get_conn()
        try:
            self._json(gestion.pide(t, conn, datos, usuario))
        finally:
            conn.close()

    def do_POST(self):
        # Content-Type JSON obligatorio: otra web no puede mandarlo sin permiso (CORS), así que
        # una página cualquiera abierta en la LAN no puede pulsar los botones por su cuenta.
        if self.path not in ("/api/accion", "/api/gestion", "/api/tras_visto") or not self.headers.get("Content-Type", "").startswith("application/json"):
            self._json({"error": "petición no válida"}, 400)
            return
        usuario = self._usuario_tinyauth()
        if not usuario:
            self._json({"error": "Hay que entrar con tinyauth."}, 403)
            return
        try:
            if self.path == "/api/gestion":
                self._gestion(usuario)
            elif self.path == "/api/tras_visto":
                datos = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                conn = t.get_conn()
                try:
                    self._json(tras_visto.pide(t, conn, datos, usuario))
                finally:
                    conn.close()
                return
            datos = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            accion = str(datos.get("accion", ""))
            quien = f", {usuario}"
            conn = t.get_conn()
            try:
                if "nodo" in datos:
                    pausar = datos["nodo"] == "pausar"
                    msg = tdarr_pausar(pausar)
                    t.send_notification(("⏸️ Nodo de Tdarr pausado" if pausar else "▶️ Nodo de Tdarr en marcha")
                                        + f" (desde la web{quien})")
                elif "visto" in datos:
                    msg = accion_visto(conn, int(datos["visto"]), accion, quien)
                elif "id" in datos:
                    msg = accion_trabajo(conn, int(datos["id"]), accion, quien)
                elif "hash" in datos:
                    msg = accion_torrent(conn, str(datos["hash"]), accion)
                else:
                    msg = "Falta el trabajo."
            finally:
                conn.close()
            olvidar("qbit", "tdarr")
            print(f"[web] {usuario or '-'} {datos} -> {msg}")
            self._json({"mensaje": msg})
        except Exception as exc:
            traceback.print_exc()
            self._json({"error": str(exc)}, 500)


def arrancar(modulo: ModuleType) -> None:
    global t
    t = modulo
    try:
        servidor = ThreadingHTTPServer(("0.0.0.0", WEB_PORT), Manejador)
    except OSError as exc:
        print(f"[web] no se puede abrir el puerto {WEB_PORT}: {exc}", file=sys.stderr)
        return
    servidor.daemon_threads = True
    threading.Thread(target=servidor.serve_forever, daemon=True, name="web").start()
    print(f"[web] escuchando en el puerto {WEB_PORT}")
