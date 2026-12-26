"""Pestaña «Biblioteca» de la web: los vídeos de los tres servidores con sus códecs reales.

Todo sale de la tabla `medios` (servidor + ruta). El bot la va actualizando según copia, convierte, mueve
o borra (alta, movido, baja), y la web solo la lee. Cada vídeo se analiza una vez, con ffprobe y en el
servidor que lo tiene; las copias heredan los datos sin leerlas. Una vez al día (o con ↻) se comparan los
nombres y tamaños con el disco, por si se ha tocado algo a mano.
"""
from __future__ import annotations

import functools
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType

import catalogo as cat

REPASO_CADA = 24 * 3600    # s: comparar la base con lo que hay en el disco
REPASO_REINTENTO = 1800    # si el servidor no respondía
PAUSA_FALLO = 1800         # si un análisis se corta, no volver a lanzarlo enseguida

# Se ejecuta con «python3 -c» en cada servidor: rutas (JSON) por la entrada, una línea JSON por fichero.
SONDA = r'''
import json, os, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
try: os.nice(10)
except OSError: pass
def sonda(ruta):
    if not os.path.exists(ruta):
        return {"ruta": ruta, "fallo": True}
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", "file:" + ruta],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        d = json.loads(r.stdout or b"{}")
    except subprocess.TimeoutExpired:
        return {"ruta": ruta, "fallo": True}
    except ValueError:
        d = {}
    pistas = []
    for s in d.get("streams") or []:
        t = s.get("tags") or {}
        p = {k: s[k] for k in ("codec_type", "codec_name", "profile", "width", "height", "pix_fmt",
                               "color_transfer", "channels") if k in s}
        p["lang"] = t.get("language", "")
        p["dv"] = any("DOVI" in x.get("side_data_type", "") for x in s.get("side_data_list") or [])
        p["caratula"] = bool((s.get("disposition") or {}).get("attached_pic"))
        pistas.append(p)
    f = d.get("format") or {}
    return {"ruta": ruta, "pistas": pistas, "dur": f.get("duration"), "bps": f.get("bit_rate")}
rutas = json.load(sys.stdin)
with ThreadPoolExecutor(3) as pool:
    for x in pool.map(sonda, rutas):
        print(json.dumps(x), flush=True)
'''

VIDEO = {"hevc": "HEVC", "h264": "AVC", "av1": "AV1", "vc1": "VC-1", "mpeg2video": "MPEG-2",
         "mpeg4": "MPEG-4", "msmpeg4v3": "MPEG-4", "vp9": "VP9"}
AUDIO = {"ac3": "AC3", "eac3": "E-AC3", "truehd": "TrueHD", "aac": "AAC", "flac": "FLAC", "opus": "Opus",
         "mp3": "MP3", "mp2": "MP2", "vorbis": "Vorbis"}
CANALES = {1: "1.0", 2: "2.0", 6: "5.1", 7: "6.1", 8: "7.1"}
IDIOMA = {"spa": "es", "eng": "en", "cat": "ca", "fre": "fr", "fra": "fr", "ger": "de", "deu": "de", "ita": "it",
          "jpn": "ja", "por": "pt", "glg": "gl", "baq": "eu", "eus": "eu", "kor": "ko", "chi": "zh", "zho": "zh",
          "rus": "ru", "und": "", "mul": "", "zxx": ""}

_lock = threading.Lock()
_analizando: set[str] = set()
_pausa: dict[str, float] = {}   # servidor -> no relanzar antes de esta hora


# --- lo que dice ffprobe, en corto ---

def _audio(p: dict) -> str:
    codec, perfil = p.get("codec_name", ""), p.get("profile") or ""
    if codec == "dts":
        nombre = "DTS:X" if "DTS:X" in perfil else "DTS-HD MA" if "MA" in perfil else "DTS-HD" if "HD" in perfil else "DTS"
    elif codec.startswith("pcm"):
        nombre = "PCM"
    else:
        nombre = AUDIO.get(codec, codec.upper() or "?")
    return nombre + (" Atmos" if "Atmos" in perfil else "")


def _resolucion(ancho: int, alto: int) -> str:
    # por el ancho o el alto: las bandas negras recortadas dejan 3840x1600 o 1440x1080
    for res, w, h in (("2160p", 2600, 1500), ("1080p", 1400, 800), ("720p", 1200, 620)):
        if ancho >= w or alto >= h:
            return res
    return "SD"


def resumen(d: dict, nombre: str) -> dict | None:
    """Campos para la web a partir de la salida de SONDA; None si no hay vídeo que leer."""
    v = next((p for p in d["pistas"] if p.get("codec_type") == "video" and not p["caratula"]), None)
    if v is None:
        return None
    trans = v.get("color_transfer", "")
    if v["dv"]:
        hdr = "DV"
    elif trans == "smpte2084":  # el HDR10+ va en los fotogramas, no en la cabecera: se mira el nombre
        hdr = "HDR10+" if re.search(r"hdr10\+|hdr10plus", nombre, re.I) else "HDR10"
    else:
        hdr = "HLG" if trans == "arib-std-b67" else "SDR"
    idioma = lambda p: IDIOMA.get(p["lang"].lower(), p["lang"].lower())
    codec = v.get("codec_name", "")
    return {
        "codec": VIDEO.get(codec, codec.upper() or "?"),
        "res": _resolucion(v.get("width") or 0, v.get("height") or 0),
        "dim": f"{v.get('width')}×{v.get('height')}", "hdr": hdr,
        "bits": 12 if "12" in v.get("pix_fmt", "") else 10 if "10" in v.get("pix_fmt", "") else 8,
        "audio": [{"codec": _audio(p), "can": CANALES.get(p.get("channels"), str(p.get("channels") or "")),
                   "idioma": idioma(p)} for p in d["pistas"] if p.get("codec_type") == "audio"],
        "subs": sorted({idioma(p) or "?" for p in d["pistas"] if p.get("codec_type") == "subtitle"}),
        "dur": round(float(d.get("dur") or 0)), "bps": int(d.get("bps") or 0),
    }


# --- base de datos ---
#
# info NULL y visto 0 = pendiente de analizar; info NULL y visto > 0 = ffprobe no pudo leerlo.

def tabla(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS medios (
        servidor TEXT NOT NULL, ruta TEXT NOT NULL, tamano INTEGER NOT NULL,
        info TEXT, visto REAL NOT NULL, PRIMARY KEY (servidor, ruta))""")


def _base(t: ModuleType, servidor: str) -> str:
    return {"pepecono": str(t.HOST_LIBRARY_BASE), "doctrina": t.DOCTRINA_BASE, "juegos": t.PROXMOX_SHARED}[servidor].rstrip("/")


def _entrada(t: ModuleType, servidor: str, linea: str, jobs: dict) -> cat.Entrada | None:
    base = _base(t, servidor)
    return (cat.parse_linea_proxmox(base, linea, jobs) if servidor == "juegos"
            else cat.parse_linea_biblioteca(servidor, base, linea))


# --- lo que el bot va haciendo: se llama justo después de copiar, mover o borrar ---
#
# Nunca lanzan: que falle el inventario no puede parar una conversión ni un borrado.

def _seguro(fn):
    @functools.wraps(fn)
    def envuelta(conn, *args):
        try:
            fn(conn, *args)
            conn.commit()
        except Exception:
            print(f"[biblioteca] {fn.__name__}{args}:", file=sys.stderr)
            traceback.print_exc()
    return envuelta


@_seguro
def alta(conn: sqlite3.Connection, servidor: str, ruta: str, local: str | None = None) -> None:
    """Hay algo nuevo en `ruta` (fichero o carpeta) de ese servidor. `local` es su copia en pepecono,
    de donde se sacan los nombres y tamaños (en pepecono, la propia ruta)."""
    ruta, origen = str(ruta).rstrip("/"), Path(str(local or ruta).rstrip("/"))
    if not ruta:
        return
    for f in ([origen] if origen.is_file() else sorted(origen.rglob("*"))):
        if f.suffix[1:].lower() in cat.VIDEO_EXTS and f.is_file():
            destino = ruta if f == origen else f"{ruta}/{f.relative_to(origen)}"
            conn.execute("INSERT OR REPLACE INTO medios VALUES (?, ?, ?, NULL, 0)", (servidor, destino, f.stat().st_size))


@_seguro
def baja(conn: sqlite3.Connection, servidor: str, *rutas: str) -> None:
    """Borrado: el fichero, o la carpeta con todo lo que tenga dentro."""
    for r in rutas:
        r = str(r or "").rstrip("/")
        if r:
            conn.execute("DELETE FROM medios WHERE servidor=? AND (ruta=? OR substr(ruta, 1, ?)=?)",
                         (servidor, r, len(r) + 1, r + "/"))


@_seguro
def movido(conn: sqlite3.Connection, servidor: str, antes: str, ahora: str) -> None:
    antes, ahora = str(antes or "").rstrip("/"), str(ahora).rstrip("/")
    if antes and antes != ahora:
        conn.execute("UPDATE OR REPLACE medios SET ruta = ? || substr(ruta, ?) "
                     "WHERE servidor=? AND (ruta=? OR substr(ruta, 1, ?)=?)",
                     (ahora, len(antes) + 1, servidor, antes, len(antes) + 1, antes + "/"))


@_seguro
def copiado(conn: sqlite3.Connection, servidor: str, ruta: str, otro: str, destino: str) -> None:
    """Copia idéntica en otro servidor: los mismos datos, sin volver a leerla."""
    conn.execute("INSERT OR REPLACE INTO medios SELECT ?, ? || substr(ruta, ?), tamano, info, visto FROM medios "
                 "WHERE servidor=? AND (ruta=? OR substr(ruta, 1, ?)=?)",
                 (otro, destino, len(ruta) + 1, servidor, ruta, len(ruta) + 1, ruta + "/"))


# --- análisis en segundo plano, solo de lo nuevo ---

def _orden(t: ModuleType, servidor: str) -> list[str]:
    remoto = "python3 -c " + shlex.quote(SONDA)
    if servidor == "pepecono":
        return ["python3", "-c", SONDA]
    if servidor == "doctrina":
        return ["ssh", *t.DOCTRINA_SSH_OPTS, "-o", "ServerAliveInterval=15", t.DOCTRINA_SSH, remoto]
    return ["ssh", "-F", t.SSH_CONFIG, "-o", "ServerAliveInterval=15", t.SSH_HOST, remoto]


def _analiza(t: ModuleType, servidor: str, tamanos: dict[str, int]) -> None:
    hechos = 0
    try:
        conn = t.get_conn()
        try:
            with subprocess.Popen(_orden(t, servidor), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  text=True, encoding="utf-8") as p:
                json.dump(list(tamanos), p.stdin)
                p.stdin.close()
                for linea in p.stdout:
                    d = json.loads(linea)
                    if d.get("fallo"):  # disco atascado o fichero que ya no está: se queda pendiente
                        continue
                    info = resumen(d, d["ruta"])
                    # UPDATE y no INSERT: si entretanto se ha borrado o cambiado, no resucita
                    conn.execute("UPDATE medios SET info=?, visto=? WHERE servidor=? AND ruta=? AND tamano=?",
                                 (json.dumps(info) if info else None, time.time(), servidor, d["ruta"], tamanos[d["ruta"]]))
                    conn.commit()
                    hechos += 1
        finally:
            conn.close()
    except Exception:
        traceback.print_exc()
    finally:
        print(f"[biblioteca] {servidor}: {hechos} de {len(tamanos)} fichero(s) analizados", file=sys.stderr)
        with _lock:
            _analizando.discard(servidor)
            if hechos < len(tamanos):
                _pausa[servidor] = time.time() + PAUSA_FALLO


def analizar_pendientes(t: ModuleType, conn: sqlite3.Connection) -> None:
    """Lo nuevo: si es copia de algo ya leído (mismo nombre y mismos bytes) hereda sus datos;
    si no, lo lee ffprobe una vez en el servidor donde está."""
    pendientes = conn.execute("SELECT * FROM medios WHERE info IS NULL AND visto=0").fetchall()
    if not pendientes:
        return
    huella = lambda r: (os.path.basename(r["ruta"]), r["tamano"])
    leidos = {huella(r): r["info"] for r in conn.execute("SELECT * FROM medios WHERE info IS NOT NULL")}
    en_pepecono = {huella(r) for r in pendientes if r["servidor"] == "pepecono"}
    faltan: dict[str, dict[str, int]] = {}
    for r in pendientes:
        if huella(r) in leidos:
            conn.execute("UPDATE medios SET info=?, visto=? WHERE servidor=? AND ruta=? AND tamano=?",
                         (leidos[huella(r)], time.time(), r["servidor"], r["ruta"], r["tamano"]))
        elif r["servidor"] == "pepecono" or huella(r) not in en_pepecono:  # si no, esperar a la de pepecono
            faltan.setdefault(r["servidor"], {})[r["ruta"]] = r["tamano"]
    conn.commit()
    for servidor, tamanos in faltan.items():
        with _lock:
            if servidor in _analizando or time.time() < _pausa.get(servidor, 0):
                continue
            _analizando.add(servidor)
        threading.Thread(target=_analiza, args=(t, servidor, tamanos), daemon=True, name=f"sonda-{servidor}").start()


# --- repaso: lo que se ha copiado o borrado a mano, sin pasar por el bot ---

def _estado(t: ModuleType, conn: sqlite3.Connection, servidor: str) -> dict:
    """{ok: hora del último repaso bueno, intento: hora del último, error}"""
    return json.loads(t.get_meta(conn, f"biblioteca:{servidor}") or '{"ok": 0, "intento": 0, "error": ""}')


def repasar(t: ModuleType, servidor: str) -> None:
    """Compara la base con la lista de nombres y tamaños del disco (un find: no abre ningún vídeo)."""
    conn = t.get_conn()
    try:
        antes = {r["ruta"]: r["tamano"] for r in conn.execute("SELECT * FROM medios WHERE servidor=?", (servidor,))}
        lineas, error = t.listar_servidor(servidor)
        est = _estado(t, conn, servidor)
        est.update(intento=time.time(), error=error)
        if not error:
            est["ok"] = est["intento"]
            disco = {e.ruta: e.tamano for e in (_entrada(t, servidor, x, {}) for x in lineas) if e}
            # solo se quita lo que ya estaba antes de listar: el bot puede haber añadido algo mientras tanto
            conn.executemany("DELETE FROM medios WHERE servidor=? AND ruta=?",
                             [(servidor, r) for r in antes if r not in disco])
            conn.executemany("INSERT OR REPLACE INTO medios VALUES (?, ?, ?, NULL, 0)",
                             [(servidor, r, n) for r, n in disco.items() if antes.get(r) != n])
        t.set_meta(conn, f"biblioteca:{servidor}", json.dumps(est))
        conn.commit()
    finally:
        conn.close()


def mantenimiento(t: ModuleType, conn: sqlite3.Connection) -> None:
    """En cada vuelta del hilo de fondo: analiza lo nuevo y, una vez al día, repasa cada servidor."""
    try:
        for s in cat.SERVIDORES:
            est = _estado(t, conn, s)
            if time.time() - est["ok"] > REPASO_CADA and time.time() - est["intento"] > REPASO_REINTENTO:
                repasar(t, s)
        analizar_pendientes(t, conn)
    except Exception:
        traceback.print_exc()


# --- lo que pide la web: solo lee la base, salvo que se pulse ↻ ---

def biblioteca(t: ModuleType, nuevo: bool = False) -> dict:
    if nuevo:
        with ThreadPoolExecutor(len(cat.SERVIDORES)) as pool:
            list(pool.map(lambda s: repasar(t, s), cat.SERVIDORES))
    conn = t.get_conn()
    try:
        if nuevo:
            analizar_pendientes(t, conn)
        jobs = t.jobs_por_nombre(conn)
        ficheros, pendientes = [], dict.fromkeys(cat.SERVIDORES, 0)
        for r in conn.execute("SELECT * FROM medios ORDER BY servidor, ruta"):
            s = r["servidor"]
            e = _entrada(t, s, f"{r['tamano']}\t{r['ruta'][len(_base(t, s)) + 1:]}", jobs)
            if e is None:  # fuera de las carpetas de la biblioteca
                continue
            pendientes[s] += r["info"] is None and not r["visto"]
            ficheros.append({
                "srv": s, "tipo": e.tipo, "clave": cat.clave(e.item, e.tipo), "titulo": cat.titulo_visible(e.item),
                "anio": cat.anio(e.item), "ep": e.episodio, "fichero": e.fichero, "ruta": e.ruta, "tam": e.tamano,
                "ext": e.fichero.rpartition(".")[2].lower(), "enanos": e.enanos, "zona": e.zona,
                "version": e.version, "info": json.loads(r["info"]) if r["info"] else None,
                "ilegible": r["info"] is None and r["visto"] > 0})
        servidores = [{"nombre": s, "icono": cat.ICONO_SERVIDOR[s], **{k: v for k, v in _estado(t, conn, s).items() if k != "intento"},
                       "pendientes": pendientes[s]} for s in cat.SERVIDORES]
    finally:
        conn.close()
    donde: dict[tuple[str, str], set[str]] = {}
    for f in ficheros:
        donde.setdefault((f["clave"], f["ep"]), set()).add(f["srv"])
    for f in ficheros:
        f["en"] = [s for s in cat.SERVIDORES if s in donde[(f["clave"], f["ep"])]]
    return {"servidores": servidores, "ficheros": ficheros}
