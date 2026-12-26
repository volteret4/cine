#!/usr/bin/env python3
"""Biblioteca de películas desde un grupo de Telegram (con tu cuenta, no un bot).

Lee un solo grupo (TG_CHAT, y si tiene temas, TG_TEMA). Cada foto con pie es una ficha; los vídeos que vienen
detrás, hasta la siguiente foto con pie, son sus archivos. Un vídeo con pie que no va detrás de una foto también
abre ficha. Del pie (pie.py) sale el título, que va al principio, antes de los corchetes de la calidad, y con él
se busca la ficha en TMDB (tmdb.py): sinopsis, reparto, dirección, géneros, nota, póster... Las fichas que son la
misma película (mismo id de TMDB) se juntan en una sola entrada con varias copias.

En la web: buscador, filtros por tipo (película, serie, documental), género, año y nota, orden y agrupación, y
corrección a mano de la ficha de TMDB. Si PELIS_DESCARGAS apunta a una carpeta, también descarga los vídeos.

Variables (.env junto a este archivo): TG_API_ID, TG_API_HASH, TG_CHAT, TG_TEMA, TMDB_API_KEY o TMDB_TOKEN,
TMDB_IDIOMA (es-ES), PELIS_HOST (127.0.0.1: detrás de nginx+tinyauth, sin basic auth; otra: basic auth con PELIS_USUARIO y
PELIS_CLAVE, salvo con PELIS_PROXY=1, que dice que el login lo pone el proxy), PELIS_PUERTO (8799),
PELIS_CADA (minutos entre lecturas del grupo, 30; 0 = solo a mano), PELIS_PRIMERA (la primera lectura trae solo los
últimos N mensajes del grupo, 3000; «Más antiguos» trae otros N hacia atrás; 0 = todo el grupo de una vez), PELIS_TORRENTS (carpeta donde guardar los .torrent del tracker),
HDO_URL y HDO_TOKEN (tracker UNIT3D y API key de la cuenta), PELIS_DESCARGAS (carpeta; vacío = sin
descargas). Estado en ~/.local/state/peliculas/: la sesión de Telegram y peliculas.db (SQLite, almacen.py: mensajes,
fichas de TMDB, correcciones, descargas...; los .json de antes se pasan a la base al arrancar y se borran). La base se
puede reducir desde la web (botón «Base de datos»): borra los mensajes más antiguos y las fichas de TMDB que ya no use
ninguno; las correcciones a mano, las descargas y los .torrent guardados se quedan.
"""
import asyncio
import base64
import hmac
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path

from flask import Flask, Response, abort, jsonify, redirect, request, send_file, send_from_directory

import almacen
import pie
from tmdb import TMDB, norma
from tracker import Tracker
import requests

AQUI = Path(__file__).resolve().parent


def cargar_env(ruta):
    try:
        for linea in open(ruta, encoding="utf-8"):
            linea = linea.strip()
            if linea and not linea.startswith("#") and "=" in linea:
                k, v = linea.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip("'\""))
    except OSError:
        pass


cargar_env(AQUI / ".env")
from cola import Cola  # noqa: E402  (lee sus COLA_* al importarse: después del .env)
ESTADO = Path(os.path.expanduser("~/.local/state/peliculas"))
CACHE = Path(os.path.expanduser("~/.cache/peliculas"))
ESTADO.mkdir(parents=True, exist_ok=True)
(CACHE / "fotos").mkdir(parents=True, exist_ok=True)
SESION = str(ESTADO / "telegram")
USUARIO = os.environ.get("PELIS_USUARIO", "")
CLAVE = os.environ.get("PELIS_CLAVE", "")
PUERTO = int(os.environ.get("PELIS_PUERTO", "8799"))
HOST = os.environ.get("PELIS_HOST", "127.0.0.1")
# Detrás de nginx/swag+tinyauth el login ya lo pone tinyauth: sin basic auth. Se da por hecho si escucha solo en
# 127.0.0.1; si escucha en la LAN (pepecono: 192.168.64.1, la red Docker de swag), con PELIS_PROXY=1.
BASIC = HOST not in ("127.0.0.1", "localhost", "::1") and os.environ.get("PELIS_PROXY", "") != "1"
CADA = int(os.environ.get("PELIS_CADA", "30"))
PRIMERA = int(os.environ.get("PELIS_PRIMERA", "3000"))   # mensajes del grupo por tramo (primera lectura y «Más antiguos»); 0 = todos
DESCARGAS_DIR = os.path.expanduser(os.environ.get("PELIS_DESCARGAS", "").strip())
TORRENTS_DIR = os.path.expanduser(os.environ.get("PELIS_TORRENTS", "").strip())
TG_API_ID = int(os.environ.get("TG_API_ID") or 0)
TG_API_HASH = os.environ.get("TG_API_HASH", "")
TG_CHAT = os.environ.get("TG_CHAT", "").strip()
TG_TEMA = os.environ.get("TG_TEMA", "").strip()

BD = almacen.Base(ESTADO / "peliculas.db")
AJUSTES = BD.tabla("ajustes")   # "grupo": {"ultimo", "primero", "completo", "revisados", "total", "leido"}
                                # "visto": {"hasta": id de mensaje, "fecha"}: lo de después es nuevo
MENSAJES = BD.mensajes()                            # los del grupo (fuente "")
FICHAS_TMDB = BD.tabla("tmdb", cache=True)          # clave de búsqueda -> ficha de TMDB | {"nada": fecha}
MANUAL = BD.tabla("manual", cache=True)             # clave de búsqueda -> "movie/123" | "nada"
DESCARGAS = BD.tabla("descargas", cache=True)       # id de mensaje -> {"ruta", "fecha"}
TORRENTS = BD.tabla("torrents", cache=True)         # id del torrent -> {"ruta", "fecha", "nombre"}

VIDEO = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".mpg", ".mpeg", ".ts", ".m2ts", ".webm", ".iso", ".vob",
         ".flv", ".divx", ".ogm"}
OTROS = {".rar", ".zip", ".7z", ".001", ".002", ".003", ".srt", ".ass", ".sub", ".idx"}
PARTE = re.compile(r"\.(part\d+\.rar|r\d{2}|\d{3})$", re.I)

app = Flask(__name__, static_folder=None)
tmdb = TMDB(os.environ.get("TMDB_API_KEY", ""), os.environ.get("TMDB_TOKEN", ""),
            os.environ.get("TMDB_IDIOMA", "es-ES"))
tracker = Tracker(os.environ.get("HDO_URL", "https://hd-olimpo.club"), os.environ.get("HDO_TOKEN", ""))
COLA_CADA = int(os.environ.get("COLA_CADA", "30"))   # minutos entre pasadas de la cola; 0 = solo a mano


def en_canal():
    """{"movie:123": fecha}: lo que ha salido en el grupo de Telegram del tracker."""
    todas, out = FICHAS_TMDB.todo(), {}
    for f in fichas():
        d = datos_de(f, todas)
        if d and d.get("tipo_tmdb") and d.get("id"):
            k = f"{d['tipo_tmdb']}:{d['id']}"
            out[k] = max(out.get(k) or "", f["cuando"][:10])
    return out


COLA = Cola(BD, tmdb, tracker, en_canal)
cerrojo, lectura = threading.Lock(), threading.Lock()
lect = {"estado": "parado", "fase": "", "fin": None, "nuevos": 0, "grupo": {}}
tmdb_estado = {"buscando": "", "error": "", "hechas": 0}
trabajos, cola = {}, queue.Queue()


def migrar_json():
    """Pasa a la base los .json de antes (una vez) y los borra."""
    def cargar(nombre):
        try:
            return json.loads((ESTADO / nombre).read_text())
        except (OSError, ValueError):
            return None

    d = cargar("mensajes.json")
    if d is not None:
        MENSAJES.meter("", d.pop("mensajes", []))
        AJUSTES.put("grupo", d)
    d = cargar("visto.json")
    if d is not None:
        AJUSTES.put("visto", d)
    for nombre, tabla in (("tmdb.json", FICHAS_TMDB), ("manual.json", MANUAL), ("descargas.json", DESCARGAS),
                          ("torrents.json", TORRENTS)):
        d = cargar(nombre)
        if d:
            tabla.poner_varias(d)
    viejos = list(ESTADO.glob("*.json")) + list(ESTADO.glob("*.tmp"))
    for p in viejos:
        p.unlink()
    if viejos:
        BD.vaciar_wal()


def grupo():
    """Lo leído del grupo: {"ultimo", "primero", "completo", "revisados", "total", "leido"}."""
    return {"ultimo": 0} | AJUSTES.get("grupo", {})


# ------------------------------------------------------------------ Telegram (hilo con su propio bucle)
class Telegram:
    def __init__(self):
        self.bucle = asyncio.new_event_loop()
        self.cliente = self.chat = None
        self.tema = None           # (id, título) o None
        self.error = None
        self.listo = threading.Event()
        threading.Thread(target=self._correr, daemon=True, name="telegram").start()
        self.listo.wait(30)

    def _correr(self):
        asyncio.set_event_loop(self.bucle)
        self.bucle.run_until_complete(self._conectar())
        self.listo.set()
        self.bucle.run_forever()

    async def _conectar(self):
        try:
            from telethon import TelegramClient
            if not (TG_API_ID and TG_API_HASH):
                raise RuntimeError("faltan TG_API_ID y TG_API_HASH en el .env")
            if not self.cliente:
                self.cliente = TelegramClient(SESION, TG_API_ID, TG_API_HASH)
            if not self.cliente.is_connected():
                await self.cliente.connect()
            if not await self.cliente.is_user_authorized():
                raise RuntimeError("la sesión no está iniciada: ejecuta tg_login.py")
            if not TG_CHAT:
                raise RuntimeError("falta TG_CHAT en el .env (tg_login.py lista tus grupos)")
            await self.cliente.get_dialogs()
            self.chat = await self.cliente.get_entity(int(TG_CHAT) if re.fullmatch(r"-?\d+", TG_CHAT) else TG_CHAT)
            self.tema = await self._buscar_tema() if TG_TEMA else None
            self.error = None
        except Exception as e:
            self.error = str(e)

    async def _buscar_tema(self):
        from telethon.tl.functions.messages import GetForumTopicsRequest
        r = await self.cliente(GetForumTopicsRequest(peer=self.chat, offset_date=None, offset_id=0, offset_topic=0, limit=100))
        temas = {t.id: t.title for t in r.topics if hasattr(t, "title")}
        for tid, titulo in temas.items():
            if TG_TEMA == str(tid) or TG_TEMA.casefold() == titulo.casefold():
                return tid, titulo
        raise RuntimeError(f"no hay un tema «{TG_TEMA}» en el grupo; hay: " + ", ".join(f"{t} ({i})" for i, t in temas.items()))

    def ejecutar(self, coro, timeout=None):
        return asyncio.run_coroutine_threadsafe(coro, self.bucle).result(timeout)

    def reconectar(self):
        self.ejecutar(self._conectar(), 120)

    def listo_o_error(self):
        if self.error or not self.chat:
            raise RuntimeError("Telegram no está conectado: " + (self.error or "conectando…"))

    def estado(self):
        if self.error or not self.chat:
            return {"ok": False, "texto": self.error or "conectando…"}
        nombre = getattr(self.chat, "title", None) or str(TG_CHAT)
        return {"ok": True, "texto": nombre + (f" · {self.tema[1]}" if self.tema else "")}

    def enlace(self, mid):
        u = getattr(self.chat, "username", None)
        if u:
            return f"https://t.me/{u}/{mid}"
        cid = getattr(self.chat, "id", None)
        return f"https://t.me/c/{cid}/{mid}" if cid else None


tg = None


# ------------------------------------------------------------------ lectura del grupo
def resumir(m):
    base = {"id": m.id, "fecha": m.date.strftime("%Y-%m-%d %H:%M"), "texto": m.message or "", "album": m.grouped_id}
    if m.photo:
        return base | {"tipo": "foto"}
    if m.document and m.file:
        nombre = m.file.name or ""
        mime = m.file.mime_type or ""
        ext = (Path(nombre).suffix or m.file.ext or "").lower()
        if mime.startswith("video/") or ext in VIDEO:
            tipo = "video"
        elif ext in OTROS or PARTE.search(nombre):
            tipo = "archivo"
        else:
            return None
        return base | {"tipo": tipo, "nombre": nombre or f"{m.id}{m.file.ext or ''}", "bytes": m.file.size or 0,
                       "duracion": int(getattr(m.file, "duration", 0) or 0), "alto": getattr(m.file, "height", None)}
    return None


async def _leer(desde=0, antes=0, limite=None):
    """Mensajes con id > desde, o (con antes) los `limite` anteriores a antes. Da (útiles, revisados, id más bajo, id más alto, total)."""
    kw = {"min_id": desde} if desde else {}
    if antes:
        kw["offset_id"] = antes
    tema = tg.tema[0] if tg.tema else None
    if tema and tema != 1:
        kw["reply_to"] = tema
    total = None
    try:
        total = (await tg.cliente.get_messages(tg.chat, limit=0, **({"reply_to": kw["reply_to"]} if "reply_to" in kw else {}))).total
    except Exception:
        pass
    out, n, bajo, alto = [], 0, 0, 0
    async for m in tg.cliente.iter_messages(tg.chat, limit=limite, **kw):
        n += 1
        bajo, alto = m.id, max(alto, m.id)
        if n % 200 == 0:
            lect["fase"] = f"{n}{f' de {limite}' if limite else ''} mensajes revisados, {len(out)} con foto o vídeo"
        if tema == 1 and m.reply_to and getattr(m.reply_to, "forum_topic", False):
            continue
        e = resumir(m)
        if e:
            out.append(e)
    return out, n, bajo, alto, total


def info_grupo(d):
    return {"revisados": d.get("revisados", len(MENSAJES)), "total": d.get("total"),
            "completo": d.get("completo", True), "empezado": bool(d.get("ultimo")), "tramo": PRIMERA}


def leer_grupo(desde_cero=False, antiguos=False):
    """Sin nada leído: los últimos PRIMERA mensajes. Después: lo nuevo. Con antiguos: PRIMERA más hacia atrás."""
    if not lectura.acquire(blocking=False):
        return False
    try:
        tg.listo_o_error()
        lect.update(estado="leyendo", fase="")
        d = {"ultimo": 0} if desde_cero else grupo()
        tramo = PRIMERA or None
        if antiguos:
            if d.get("completo", True) or not d.get("primero"):
                lect.update(estado="ok", fase="")
                return True
            nuevos, n, bajo, alto, total = tg.ejecutar(_leer(antes=d["primero"], limite=tramo), 6 * 3600)
        elif not d["ultimo"]:
            nuevos, n, bajo, alto, total = tg.ejecutar(_leer(limite=tramo), 6 * 3600)
        else:
            nuevos, n, bajo, alto, total = tg.ejecutar(_leer(desde=d["ultimo"]), 6 * 3600)
        if antiguos or not d["ultimo"]:          # tramo hacia atrás: ¿se ha llegado al principio?
            d["completo"] = not tramo or n < tramo
            if bajo:
                d["primero"] = bajo
        if desde_cero:
            MENSAJES.vaciar("")
        MENSAJES.meter("", nuevos)
        d["ultimo"] = max([d["ultimo"], alto] + [m["id"] for m in nuevos])
        d["revisados"] = d.get("revisados", 0) + n
        if total is not None:
            d["total"] = total
        d["leido"] = time.strftime("%Y-%m-%d %H:%M")
        AJUSTES.put("grupo", d)
        lect.update(estado="ok", fase="", fin=d["leido"], nuevos=len(nuevos), grupo=info_grupo(d))
    except Exception as e:
        lect.update(estado="error", fase=f"{type(e).__name__}: {e}")
        traceback.print_exc()
    finally:
        lectura.release()
    return True


def periodico():
    time.sleep(20)
    while True:
        leer_grupo()
        if CADA <= 0:
            return
        time.sleep(CADA * 60)


# ------------------------------------------------------------------ fichas
def agrupar(mensajes):
    """Foto con pie = ficha nueva; los vídeos y archivos siguientes son suyos."""
    fichas, cur = [], None

    def nueva(m, foto, texto):
        nonlocal cur
        cur = {"id": m["id"], "cuando": m["fecha"], "foto": foto, "texto": texto, "archivos": []}
        fichas.append(cur)

    def otro_titulo(texto):
        """¿El pie del vídeo es de otra película? (los capítulos de una serie repiten el título)."""
        if not cur:
            return True
        a = norma(pie.analizar(texto)["titulo"])
        b = norma(pie.analizar(cur["texto"])["titulo"]) if cur["texto"] else ""
        return bool(a) and a != b and not (b and (a.startswith(b) or b.startswith(a)))

    for m in mensajes:
        texto = m["texto"].strip()
        if m["tipo"] == "foto":
            if texto:
                nueva(m, m["id"], texto)
            elif cur and not cur["foto"] and not cur["archivos"]:
                cur["foto"] = m["id"]
            # foto sin pie suelta: se ignora (suelen ser capturas del mismo álbum)
        else:
            if texto and len(pie.limpia(texto)) >= 3 and (cur is None or (cur["archivos"] and otro_titulo(texto))):
                nueva(m, None, texto)
            elif cur is None:
                nueva(m, None, "")
            elif texto and not cur["texto"]:
                cur["texto"] = texto
            cur["archivos"].append({"id": m["id"], "nombre": m["nombre"], "bytes": m["bytes"], "tipo": m["tipo"],
                                    "duracion": m.get("duracion") or 0, "alto": m.get("alto")})
    for f in fichas:
        d = pie.analizar(f["texto"])
        if not d["titulo"] and f["archivos"]:
            d = pie.analizar(f["archivos"][0]["nombre"].rsplit(".", 1)[0])
        if not f["foto"] and f["archivos"]:
            f["miniatura"] = f["archivos"][0]["id"]       # la miniatura del vídeo
        f.update(d)
        f["bytes"] = sum(a["bytes"] for a in f["archivos"])
        f["clave"] = clave(f)
    return fichas


def clave(f):
    return f"{norma(f['titulo'])}|{f['año'] or ''}|{'s' if f['serie'] else ''}"


_fichas = {"v": None, "fichas": []}


def fichas():
    v = (MENSAJES.version(""), MENSAJES.version(None))
    if _fichas["v"] != v:
        _fichas.update(v=v, fichas=agrupar(MENSAJES.lista("")))
    return _fichas["fichas"]


def ficha_de(fid):
    f = next((x for x in fichas() if x["id"] == fid), None)
    if not f:
        abort(404)
    return f


# ------------------------------------------------------------------ TMDB
def datos_de(f, todas=None):
    todas = FICHAS_TMDB.todo() if todas is None else todas
    d = todas.get(f["clave"])
    return d if d and not d.get("nada") else None


def buscar_tmdb(f):
    manual = MANUAL.get(f["clave"])
    if manual == "nada":
        d = {"nada": time.strftime("%Y-%m-%d"), "manual": True}
    elif manual:
        tipo, tid = manual.split("/")
        d = tmdb.ficha(tipo, int(tid)) or {"nada": time.strftime("%Y-%m-%d")}
        d["manual"] = True
    else:
        r = tmdb.buscar(f["titulo"], f["año"], "serie" if f["serie"] else None)
        if not r and f["año"]:
            r = tmdb.buscar(f["titulo"], None, "serie" if f["serie"] else None)
        d = (tmdb.ficha(r["tipo"], r["id"]) if r else None) or {"nada": time.strftime("%Y-%m-%d")}
        if r and not d.get("nada"):
            d["dudosa"], d["puntos"] = r["dudosa"], r["puntos"]
    FICHAS_TMDB.put(f["clave"], d)
    return d


def trabajador_tmdb():
    time.sleep(10)
    fallos = 0
    while True:
        if not tmdb.activo:
            time.sleep(300)
            continue
        hechas = FICHAS_TMDB.todo()
        pendientes, vistas = [], set()
        for f in reversed(fichas()):                  # lo más nuevo primero
            if f["titulo"] and f["clave"] not in hechas and f["clave"] not in vistas:
                vistas.add(f["clave"])
                pendientes.append(f)
        if not pendientes:
            tmdb_estado["buscando"] = ""
            time.sleep(30)
            continue
        for f in pendientes[:50]:
            tmdb_estado["buscando"] = f["titulo"]
            try:
                buscar_tmdb(f)
                tmdb_estado["hechas"] += 1
                tmdb_estado["error"], fallos = "", 0
            except Exception as e:
                fallos += 1
                tmdb_estado["error"] = f"{f['titulo']}: {e}"[:300]
                traceback.print_exc()
                time.sleep(min(600, 30 * fallos))
                break


# ------------------------------------------------------------------ descargas
def nombre_seguro(s, defecto="sin nombre"):
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", s or "")
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:150] or defecto


def trabajador_descargas():
    while True:
        t = cola.get()
        t["estado"] = "descargando"
        try:
            descargar(t)
            t["estado"], t["fase"], t["progreso"] = "ok", "descargado", 1
        except Exception as e:
            t["estado"], t["fase"] = "error", f"{type(e).__name__}: {e}"
            traceback.print_exc()


def descargar(t):
    tg.listo_o_error()
    destino = Path(t["destino"])
    destino.mkdir(parents=True, exist_ok=True)
    total = sum(a["bytes"] for a in t["archivos"]) or 1
    hecho = 0
    for i, a in enumerate(t["archivos"], 1):
        t["fase"] = f"{i}/{len(t['archivos'])} {a['nombre']}"
        final = destino / nombre_seguro(Path(a["nombre"]).name, f"{a['id']}.mkv")
        if not (final.exists() and final.stat().st_size == a["bytes"]):
            m = tg.ejecutar(tg.cliente.get_messages(tg.chat, ids=a["id"]), 120)
            if not m or not m.document:
                raise RuntimeError(f"el mensaje de {a['nombre']} ya no existe")
            parte = final.with_name(final.name + ".part")

            def avance(n, _t, base=hecho):
                t["progreso"] = (base + n) / total

            tg.ejecutar(tg.cliente.download_media(m, file=str(parte), progress_callback=avance), 12 * 3600)
            parte.replace(final)
        hecho += a["bytes"]
        t["progreso"] = hecho / total
        DESCARGAS.put(str(a["id"]), {"ruta": str(final), "fecha": time.strftime("%Y-%m-%d %H:%M")})


# ------------------------------------------------------------------ catálogo
def catalogo():
    """Entradas de la biblioteca: las fichas con la misma película de TMDB se juntan (varias copias)."""
    todas, bajadas = FICHAS_TMDB.todo(), DESCARGAS.todo()
    hasta = AJUSTES.get("visto", {}).get("hasta", 0)
    grupos, out = {}, []
    for f in fichas():
        if not f["titulo"] and not f["archivos"]:
            continue
        d = datos_de(f, todas)
        copia = {"id": f["id"], "cuando": f["cuando"], "calidad": f["calidad"], "n": len(f["archivos"]),
                 "bytes": f["bytes"], "temporada": f["temporada"],
                 "bajados": sum(1 for a in f["archivos"] if str(a["id"]) in bajadas)}
        k = d["tmdb"] if d else f"f{f['id']}"
        if k in grupos:
            e = grupos[k]
            e["copias"].append(copia)
            e["cuando"] = max(e["cuando"], f["cuando"])
            e["nueva"] = e["nueva"] or f["id"] > hasta
            continue
        e = {"k": k, "id": f["id"], "cuando": f["cuando"], "copias": [copia], "nueva": f["id"] > hasta,
             "foto": f["foto"] or f.get("miniatura"), "titulo_pie": f["titulo"]}
        if d:
            e |= {"titulo": d["titulo"], "original": d["original"], "año": d["año"], "clase": d["clase"],
                  "generos": d["generos"], "nota": d["nota"], "votos": d["votos"], "poster": d["poster"],
                  "direccion": d["direccion"], "reparto": [r["nombre"] for r in d["reparto"][:6]],
                  "duracion": d["duracion"], "dudosa": d.get("dudosa", False), "tmdb": True}
        else:
            e |= {"titulo": f["titulo"], "original": "", "año": f["año"],
                  "clase": "documental" if f["documental"] else "serie" if f["serie"] else "pelicula",
                  "generos": [], "nota": None, "votos": 0, "poster": None, "direccion": [], "reparto": [],
                  "duracion": None, "dudosa": False, "tmdb": False,
                  "sin_tmdb": "no encontrada" if f["clave"] in todas else "pendiente"}
        grupos[k] = e
        out.append(e)
    return out


# ------------------------------------------------------------------ web
@app.before_request
def autenticar():
    if not BASIC:
        return None
    cab = request.headers.get("Authorization", "")
    if cab.startswith("Basic "):
        try:
            u, _, c = base64.b64decode(cab[6:]).decode().partition(":")
            if hmac.compare_digest(u, USUARIO) and hmac.compare_digest(c, CLAVE):
                return None
        except ValueError:
            pass
    return Response("Acceso restringido", 401, {"WWW-Authenticate": 'Basic realm="peliculas"'})


@app.get("/")
def portada():
    return send_from_directory(AQUI / "static", "index.html")


@app.get("/static/<path:f>")
def estaticos(f):
    return send_from_directory(AQUI / "static", f)


@app.get("/api/estado")
def estado():
    fs = fichas()
    todas = FICHAS_TMDB.todo()
    claves = {f["clave"] for f in fs if f["titulo"]}
    return jsonify({"telegram": tg.estado(), "lectura": lect, "cada": CADA, "descargas": bool(DESCARGAS_DIR),
                    "torrents": {"activo": tracker.activo, "carpeta": bool(TORRENTS_DIR), "tracker": tracker.host},
                    "visto": AJUSTES.get("visto", {}), "base": BD.resumen(),
                    "tmdb": tmdb_estado | {"activo": tmdb.activo, "total": len(claves),
                                           "con_ficha": sum(1 for k in claves if k in todas and not todas[k].get("nada")),
                                           "sin_ficha": sum(1 for k in claves if k in todas and todas[k].get("nada"))}})


@app.post("/api/reconectar")
def reconectar():
    tg.reconectar()
    return jsonify(tg.estado())


@app.post("/api/actualizar")
def actualizar():
    if lect["estado"] != "leyendo":
        threading.Thread(target=leer_grupo, args=(request.args.get("todo") == "1", request.args.get("antiguos") == "1"),
                         daemon=True).start()
    return jsonify({"ok": True})


@app.get("/api/peliculas")
def peliculas():
    return jsonify(catalogo())


@app.get("/api/fichas/<int:fid>")
def ficha(fid):
    f = ficha_de(fid)
    todas, bajadas = FICHAS_TMDB.todo(), DESCARGAS.todo()
    d = datos_de(f, todas)
    copias = [x for x in fichas() if (d and (datos_de(x, todas) or {}).get("tmdb") == d["tmdb"]) or x["id"] == fid]
    guardados = TORRENTS.todo()

    def torrent(x):
        tid = tracker.id_en(x["texto"])
        if not tid:
            return None
        return {"id": tid, "enlace": tracker.enlace(tid), "guardado": (guardados.get(str(tid)) or {}).get("ruta")}

    return jsonify({
        "id": fid, "datos": d, "estado_tmdb": "ok" if d else ("no encontrada" if f["clave"] in todas else "pendiente"),
        "pie": {k: f[k] for k in ("titulo", "año", "serie", "temporada", "documental", "calidad", "etiquetas")},
        "foto": f["foto"] or f.get("miniatura"),
        "copias": [{"id": x["id"], "cuando": x["cuando"], "texto": x["texto"], "calidad": x["calidad"],
                    "enlace": tg.enlace(x["id"]), "titulo_pie": x["titulo"], "torrent": torrent(x),
                    "archivos": [a | {"descargado": (bajadas.get(str(a["id"])) or {}).get("ruta"),
                                      "enlace": tg.enlace(a["id"])} for a in x["archivos"]]} for x in copias],
    })


@app.get("/api/candidatos")
def candidatos():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify([])
    try:
        return jsonify(tmdb.candidatos(q, request.args.get("año")))
    except Exception as e:
        return jsonify({"error": str(e)}), 502


@app.put("/api/fichas/<int:fid>/tmdb")
def corregir(fid):
    """{"tmdb": "movie/603"} elige esa ficha; {"tmdb": "nada"} = no está en TMDB; {"tmdb": ""} = volver a buscar."""
    f = ficha_de(fid)
    elegido = (request.get_json(force=True) or {}).get("tmdb", "").strip()
    if elegido and elegido != "nada" and not re.fullmatch(r"(movie|tv)/\d+", elegido):
        return jsonify({"error": "formato: movie/123, tv/123 o nada"}), 400
    if elegido:
        MANUAL.put(f["clave"], elegido)
    else:
        MANUAL.quitar(f["clave"])
    try:
        d = buscar_tmdb(f)
    except Exception as e:
        return jsonify({"error": str(e)}), 502
    return jsonify({"ok": True, "datos": None if d.get("nada") else d})


@app.get("/api/foto/<int:mid>")
def foto(mid):
    p = CACHE / "fotos" / f"{mid}.jpg"
    if not p.exists():
        tg.listo_o_error()
        m = tg.ejecutar(tg.cliente.get_messages(tg.chat, ids=mid), 120)
        if not m:
            abort(404)
        if m.photo:
            datos = tg.ejecutar(tg.cliente.download_media(m, file=bytes), 300)
        elif m.document:
            datos = tg.ejecutar(tg.cliente.download_media(m, file=bytes, thumb=-1), 300)
        else:
            datos = None
        if not datos:
            abort(404)
        p.write_bytes(datos)
    return send_file(p, mimetype="image/jpeg", max_age=7 * 86400)


@app.post("/api/descargar")
def nueva_descarga():
    if not DESCARGAS_DIR:
        return jsonify({"error": "las descargas están desactivadas (PELIS_DESCARGAS)"}), 400
    d = request.get_json(force=True) or {}
    f = ficha_de(int(d["ficha"]))
    quiero = {int(i) for i in d.get("archivos") or []}
    archivos = [a for a in f["archivos"] if a["id"] in quiero] or f["archivos"]
    if not archivos:
        return jsonify({"error": "esa ficha no tiene archivos"}), 400
    datos = datos_de(f)
    titulo = (datos or {}).get("titulo") or f["titulo"]
    año = (datos or {}).get("año") or f["año"]
    carpeta = nombre_seguro(f"{titulo} ({año})" if año else titulo)
    if f["temporada"]:
        carpeta = str(Path(carpeta) / f"Temporada {f['temporada']}")
    t = {"id": uuid.uuid4().hex[:8], "ficha": f["id"], "titulo": titulo, "archivos": archivos,
         "destino": str(Path(DESCARGAS_DIR) / carpeta), "estado": "en cola", "fase": "", "progreso": 0,
         "creado": time.time()}
    trabajos[t["id"]] = t
    cola.put(t)
    return jsonify({"id": t["id"], "destino": t["destino"]})


@app.post("/api/visto")
def marcar_visto():
    """Todo lo leído hasta ahora pasa a visto; lo que llegue después sale como nuevo."""
    hasta = max([grupo()["ultimo"]] + list(MENSAJES.ids("")))
    AJUSTES.put("visto", {"hasta": hasta, "fecha": time.strftime("%Y-%m-%d %H:%M")})
    return jsonify({"hasta": hasta})


def tracker_listo():
    if not tracker.activo:
        raise RuntimeError("falta HDO_TOKEN en el .env (la API key de tu cuenta en el tracker)")


@app.get("/api/tracker/<int:tid>")
def ver_torrent(tid):
    tracker_listo()
    return jsonify(tracker.torrent(tid) | {"guardado": (TORRENTS.get(str(tid)) or {}).get("ruta")})


@app.get("/api/tracker/tmdb/<tipo>/<int:tmdb_id>")
def versiones(tipo, tmdb_id):
    tracker_listo()
    guardados = TORRENTS.todo()
    return jsonify([t | {"guardado": (guardados.get(str(t["id"])) or {}).get("ruta"), "enlace": tracker.enlace(t["id"])}
                    for t in tracker.por_tmdb(tmdb_id, serie=tipo == "tv")])


@app.post("/api/tracker/<int:tid>/guardar")
def guardar_torrent(tid):
    tracker_listo()
    if not TORRENTS_DIR:
        raise RuntimeError("falta PELIS_TORRENTS en el .env (carpeta donde dejar los .torrent)")
    datos, nombre = tracker.bajar_torrent(tid)
    carpeta = Path(TORRENTS_DIR)
    carpeta.mkdir(parents=True, exist_ok=True)
    ruta = carpeta / (nombre_seguro(nombre, str(tid)) + ".torrent")
    if ruta.exists() and ruta.read_bytes() != datos:
        ruta = carpeta / f"{nombre_seguro(nombre, str(tid))} ({tid}).torrent"
    ruta.write_bytes(datos)
    TORRENTS.put(str(tid), {"ruta": str(ruta), "nombre": nombre, "fecha": time.strftime("%Y-%m-%d %H:%M")})
    return jsonify({"ruta": str(ruta)})


# ------------------------------------------------------------------ cola: recomendaciones, descargas, comida y cena
# ------------------------------------------------------------------ conversión: la web del orquestador, como pestaña
TDARR_WEB = os.environ.get("TDARR_WEB_URL", "").rstrip("/")
TDARR_CLAVE = os.environ.get("TDARR_WEB_CLAVE", "")       # = WEB_PROXY_CLAVE del orquestador: le pasa el usuario de tinyauth
PROXY_CONTENEDOR = os.environ.get("PELIS_PROXY_CONTENEDOR", "swag")   # solo de él vale la cabecera Remote-User
_proxy_ip = {"ip": None, "cuando": 0}


def usuario_proxy():
    """El usuario de tinyauth, si la petición viene de verdad del contenedor del proxy (no por Tailscale)."""
    if time.time() - _proxy_ip["cuando"] > 600:
        try:
            r = subprocess.run(["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}",
                                PROXY_CONTENEDOR], capture_output=True, text=True, timeout=10)
            _proxy_ip["ip"] = set(r.stdout.split()) if r.returncode == 0 else set()
        except (OSError, subprocess.SubprocessError):
            _proxy_ip["ip"] = set()
        _proxy_ip["cuando"] = time.time()
    return request.headers.get("Remote-User", "") if request.remote_addr in _proxy_ip["ip"] else ""   # p. ej. http://127.0.0.1:8803 (web.py del orquestador)
BARRA_TDARR = """<div style="display:flex;gap:4px;padding:8px 20px;font:700 15px system-ui,sans-serif">
<a href="../" style="padding:6px 14px;border-radius:999px;text-decoration:none;color:inherit;opacity:.65">🎬 Biblioteca</a>
<a href="../cola" style="padding:6px 14px;border-radius:999px;text-decoration:none;color:inherit;opacity:.65">🍿 Cola y comidas</a>
<a href="./" style="padding:6px 14px;border-radius:999px;text-decoration:none;color:inherit;background:rgba(127,127,127,.18)">⚙️ Conversión</a></div>"""


@app.route("/tdarr")
def tdarr_raiz():
    return redirect("tdarr/")


@app.route("/tdarr/", defaults={"ruta": ""}, methods=["GET", "POST"])
@app.route("/tdarr/<path:ruta>", methods=["GET", "POST"])
def tdarr(ruta):
    if not TDARR_WEB:
        return "Falta TDARR_WEB_URL en el .env (la web del orquestador).", 503
    try:
        cab = {"Content-Type": request.headers.get("Content-Type", "")}
        if TDARR_CLAVE and (u := usuario_proxy()):
            cab |= {"Remote-User": u, "X-Cine-Clave": TDARR_CLAVE}
        r = requests.request(request.method, f"{TDARR_WEB}/{ruta}", params=request.args, data=request.get_data(),
                             headers=cab, timeout=600)
    except requests.RequestException as e:
        return f"No responde el orquestador: {e}", 502
    tipo = r.headers.get("Content-Type", "")
    cuerpo = r.content
    if tipo.startswith("text/html"):
        cuerpo = re.sub(rb"(<body[^>]*>)", lambda m: m[1] + BARRA_TDARR.encode(), cuerpo, count=1)
    return Response(cuerpo, r.status_code, {"Content-Type": tipo, "Cache-Control": "no-cache"})


@app.get("/cola")
def pagina_cola():
    return send_from_directory(AQUI / "static", "cola.html")


@app.get("/api/cola")
def ver_cola():
    return jsonify(COLA.vista())


@app.get("/api/cola/hoy")
def cola_hoy():
    """Para Kodi y Home Assistant: lo propuesto hoy y lo que hay descargado."""
    return jsonify(COLA.hoy_toca())


@app.post("/api/cola/pasada")
def cola_pasada():
    threading.Thread(target=COLA.pasada, daemon=True).start()
    return jsonify({"ok": True})


@app.post("/api/cola/item/<path:k>")
def cola_accion(k):
    d = request.get_json(force=True) or {}
    try:
        it = COLA.accion(k, d.pop("accion", ""), **d)
    except KeyError:
        abort(404)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if d.get("pasada", True):
        threading.Thread(target=COLA.pasada, daemon=True).start()
    return jsonify(it)


@app.get("/api/trakt/vistos")
def trakt_vistos():
    """Lo visto en cada cuenta de Trakt (la tuya y las otras), con títulos y capítulos: lo usa el orquestador."""
    return jsonify(COLA.vistos_cuentas())


@app.post("/api/cola/trakt/<que>")
def cola_trakt(que):
    t = COLA.trakts.get(request.args.get("cuenta") or "yo")
    if not t:
        abort(404)
    if que == "conectar":
        try:
            return jsonify(t.conectar())
        except Exception as e:
            return jsonify(error=str(e)), 502
    if que == "desconectar":
        t.desconectar()
        return jsonify(ok=True)
    if que == "mirar":
        COLA.ajustes.put("trakt_mirado", 0)
        for c in COLA.trakts:
            COLA.ajustes.put(f"trakt_mirado:{c}", 0)
        threading.Thread(target=COLA.pasada, daemon=True).start()
        return jsonify(ok=True)
    return jsonify(error="¿?"), 404


@app.get("/api/cola/versiones/<path:k>")
def cola_versiones(k):
    try:
        return jsonify(COLA.todas_versiones(k))
    except KeyError:
        abort(404)


@app.post("/api/cola/elegir")
def cola_elegir():
    """{"tid": 123[, "clave": "movie:1"]}: baja esa versión. Lo llama la web y el bot (orquestador)."""
    d = request.get_json(force=True) or {}
    try:
        r = COLA.elegir(int(d["tid"]), d.get("clave"))
    except KeyError as e:
        return jsonify({"error": str(e).strip("'")}), 404
    threading.Thread(target=COLA.pasada, daemon=True).start()
    return jsonify(r)


@app.post("/api/cola/plan/<dia>/<comida>")
def cola_plan(dia, comida):
    """{"clave": "tv:123", "cap": [1, 3]} fija; {"clave": null} = nada; {"auto": true} = que lo elija la cola."""
    d = request.get_json(force=True) or {}
    try:
        h = COLA.fijar(f"{dia}/{comida}", None if d.get("auto") else (d.get("clave") or ""),
                       "auto" if d.get("auto") else d.get("cap"))
    except KeyError:
        abort(404)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(h)


# ------------------------------------------------------------------ base de datos: tamaño y limpieza
def huerfanas():
    """Dentro de la limpieza: fuera las fichas de TMDB que ya no usa ningún mensaje (las correcciones se quedan)."""
    FICHAS_TMDB.quitar_menos({f["clave"] for f in fichas() if f["titulo"]})


def borrar_fotos_sueltas():
    quedan = MENSAJES.ids("")
    for p in (CACHE / "fotos").glob("*.jpg"):
        if p.stem.isdigit() and int(p.stem) not in quedan:
            p.unlink(missing_ok=True)


@app.post("/api/base/limpiar")
def limpiar_base():
    """{"mb": 500, "probar": true}: cuánto se borraría (o se borra) para dejar la base en esos MB."""
    p = request.get_json(force=True) or {}
    try:
        mb = float(p["mb"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "falta el tamaño en MB"}), 400
    probar = bool(p.get("probar", True))
    if not lectura.acquire(timeout=5):
        return jsonify({"error": "se está leyendo el grupo: prueba en un rato"}), 409
    try:
        r = BD.limpiar(mb, MENSAJES, huerfanas, probar=probar)
        if not probar:
            borrar_fotos_sueltas()
    finally:
        lectura.release()
    return jsonify(r | BD.resumen())


@app.get("/api/trabajos")
def ver_trabajos():
    vistos = sorted(trabajos.values(), key=lambda t: t["creado"], reverse=True)[:20]
    return jsonify([{k: t.get(k) for k in ("id", "ficha", "titulo", "estado", "fase", "progreso", "destino")}
                    | {"n": len(t["archivos"])} for t in vistos])


@app.errorhandler(requests.RequestException)
def error_red(e):
    return jsonify({"error": f"el tracker no responde bien: {e}"}), 502


@app.errorhandler(RuntimeError)
def error_runtime(e):
    return jsonify({"error": str(e)}), 503


def main():
    global tg
    if BASIC and not (USUARIO and CLAVE):
        sys.exit("Faltan PELIS_USUARIO y PELIS_CLAVE en el .env (o PELIS_HOST=127.0.0.1 detrás de tinyauth)")
    migrar_json()
    lect["grupo"] = info_grupo(grupo())
    tg = Telegram()
    print("Telegram:", tg.estado(), "· TMDB:", "sí" if tmdb.activo else "NO (falta TMDB_API_KEY)", flush=True)
    threading.Thread(target=periodico, daemon=True, name="lectura").start()
    threading.Thread(target=trabajador_tmdb, daemon=True, name="tmdb").start()
    threading.Thread(target=trabajador_descargas, daemon=True, name="descargas").start()
    if COLA_CADA:
        threading.Thread(target=COLA.bucle, args=(COLA_CADA,), daemon=True, name="cola").start()
    app.run(host=HOST, port=PUERTO, threaded=True)


if __name__ == "__main__":
    main()
