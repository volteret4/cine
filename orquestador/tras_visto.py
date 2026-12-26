"""Tareas «tras verlo» (pestaña Comparar de la web): qué hacer con unos ficheros cuando se hayan visto.

- borrar:    en cuanto Trakt dice que está visto, se borra (por gestion.py, como desde la Biblioteca). Si es un
             torrent de pepecono, antes tiene que haber sembrado HDO_SEMBRAR_HORAS (o llegar a HDO_RATIO).
- preguntar: en cuanto está visto, el bot pregunta por Telegram (Borrar / Mantener).

Visto según la cuenta de Trakt de cada sitio: doctrina con la suya (la de la web, cuenta «doctrina»); pepecono y
juegos con la tuya. Un capítulo cuenta por sí solo; un pack de temporada («S01»), cuando se ha visto entera.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
import traceback
from types import ModuleType

import gestion

SEMBRAR_H = float(os.environ.get("HDO_SEMBRAR_HORAS", "168"))   # tiempo mínimo sembrando (UNIT3D: 7 días)
RATIO = float(os.environ.get("HDO_RATIO", "0"))                 # 0 = no cuenta; si se llega, vale aunque falte tiempo
CADA = 600
_ultimo = 0.0


def cuenta_de(servidor: str) -> str:
    return "doctrina" if servidor == "doctrina" else "yo"


def tabla(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS tras_visto (
        id INTEGER PRIMARY KEY AUTOINCREMENT, servidor TEXT NOT NULL, ruta TEXT NOT NULL,
        tipo TEXT, clave TEXT, ep TEXT, titulo TEXT, accion TEXT NOT NULL, estado TEXT NOT NULL DEFAULT 'esperando',
        notas TEXT, grupo INTEGER, creado REAL NOT NULL, visto REAL, UNIQUE (servidor, ruta))""")
    conn.commit()


# ------------------------------------------------------------------ web
def lista(conn: sqlite3.Connection) -> list[dict]:
    tabla(conn)
    return [dict(r) for r in conn.execute(
        "SELECT * FROM tras_visto WHERE estado NOT IN ('hecho', 'cancelado') OR creado > ? ORDER BY id",
        (time.time() - 3 * 86400,))]


def pide(t: ModuleType, conn: sqlite3.Connection, datos: dict, quien: str) -> dict:
    """{"accion": "borrar"|"preguntar", "ficheros": [{srv, ruta, tipo, clave, ep, titulo}]} o {"cancelar": [ids]}."""
    tabla(conn)
    if datos.get("cancelar"):
        ids = [int(i) for i in datos["cancelar"]]
        conn.execute(f"UPDATE tras_visto SET estado='cancelado', notas=? WHERE id IN ({','.join('?' * len(ids))}) "
                     "AND estado NOT IN ('hecho', 'borrando')", [f"cancelado por {quien}", *ids])
        conn.commit()
        return {"ok": True, "mensaje": f"Cancelado: {len(ids)}"}
    accion = datos.get("accion")
    if accion not in ("borrar", "preguntar"):
        return {"ok": False, "error": "acción desconocida"}
    n = 0
    for f in datos.get("ficheros") or []:
        if not conn.execute("SELECT 1 FROM medios WHERE servidor=? AND ruta=?", (f.get("srv"), f.get("ruta"))).fetchone():
            continue                                    # solo lo que está en la biblioteca
        conn.execute("INSERT INTO tras_visto (servidor, ruta, tipo, clave, ep, titulo, accion, creado) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (servidor, ruta) DO UPDATE SET "
                     "accion=excluded.accion, estado='esperando', notas=NULL, grupo=NULL, creado=excluded.creado",
                     (f["srv"], f["ruta"], f.get("tipo"), f.get("clave"), f.get("ep") or "", f.get("titulo"),
                      accion, time.time()))
        n += 1
    conn.commit()
    texto = "se borrará" if accion == "borrar" else "te preguntaré por Telegram"
    return {"ok": True, "mensaje": f"{n} fichero(s): {texto} cuando se vea"}


# ------------------------------------------------------------------ ¿visto?
def visto(dato: dict | None, tipo: str, ep: str) -> bool:
    if not dato:
        return False
    if tipo != "serie":
        return True
    if not ep:
        return bool(dato.get("completa"))
    s = str(int(ep[1:3]))
    if len(ep) > 3:                                     # S01E02
        return int(ep[4:]) in (dato.get("eps") or {}).get(s, [])
    vistos, total = (dato.get("temporadas") or {}).get(s, [0, 0])   # pack de temporada
    return bool(total) and vistos >= total


# ------------------------------------------------------------------ ciclo (hilo de fondo del orquestador)
def ciclo(t: ModuleType, conn: sqlite3.Connection) -> None:
    global _ultimo
    if time.time() - _ultimo < CADA:
        return
    _ultimo = time.time()
    tabla(conn)
    pend = conn.execute("SELECT * FROM tras_visto WHERE estado IN ('esperando', 'sembrando')").fetchall()
    if not pend:
        return
    import web                                          # aquí: web importa gestion, que no importa esto
    v = web.vistos_trakt()
    if v.get("error"):
        return
    cuentas = v["cuentas"]
    listos = []
    for r in pend:
        cu = cuentas.get(cuenta_de(r["servidor"])) or {}
        if r["estado"] == "esperando":
            if not visto(cu.get("por_clave", {}).get(f"{r['tipo']}|{r['clave']}"), r["tipo"], r["ep"] or ""):
                continue
            conn.execute("UPDATE tras_visto SET visto=? WHERE id=?", (time.time(), r["id"]))
        listos.append(r)
    conn.commit()
    preguntas = [r for r in listos if r["accion"] == "preguntar"]
    if preguntas:
        preguntar(t, conn, preguntas)
    borrar(t, conn, [r for r in listos if r["accion"] == "borrar"])


def _por_titulo(filas) -> dict:
    grupos: dict = {}
    for r in filas:
        grupos.setdefault((r["servidor"], r["tipo"], r["clave"]), []).append(r)
    return grupos


def preguntar(t: ModuleType, conn: sqlite3.Connection, filas) -> None:
    """Un mensaje por título y servidor (todos los capítulos vistos juntos)."""
    import catalogo as cat
    for (srv, _, _), rs in _por_titulo(filas).items():
        g = rs[0]["id"]
        conn.execute(f"UPDATE tras_visto SET estado='preguntado', grupo=? WHERE id IN ({','.join('?' * len(rs))})",
                     [g, *[r["id"] for r in rs]])
        conn.commit()
        tam = sum((conn.execute("SELECT tamano FROM medios WHERE servidor=? AND ruta=?", (r["servidor"], r["ruta"]))
                   .fetchone() or [0])[0] for r in rs)
        eps = sorted(r["ep"] for r in rs if r["ep"])
        texto = (f"👀 Visto en {cat.ICONO_SERVIDOR.get(srv, '')} {srv}: {rs[0]['titulo']}"
                 f"{' · ' + ', '.join(eps[:12]) + ('…' if len(eps) > 12 else '') if eps else ''}"
                 f" ({len(rs)} fichero(s), {cat.fmt_size(tam)})\n¿Qué hago?")
        t.send_with_keyboard(texto, {"inline_keyboard": [[
            {"text": "🗑️ Borrar", "callback_data": f"trv:{g}:del"},
            {"text": "🔒 Mantener", "callback_data": f"trv:{g}:keep"}]]})


def callback(t: ModuleType, conn: sqlite3.Connection, cb: dict, parts: list[str]) -> None:
    if len(parts) < 3:
        return
    tabla(conn)
    g, accion = int(parts[1]), parts[2]
    rs = conn.execute("SELECT * FROM tras_visto WHERE grupo=? AND estado='preguntado'", (g,)).fetchall()
    msg = cb.get("message") or {}
    editar = lambda texto: t.tg_html(texto, None, msg.get("chat", {}).get("id"), msg.get("message_id"))
    if not rs:
        editar("Esto ya está resuelto.")
        return
    titulo = rs[0]["titulo"]
    if accion == "keep":
        conn.execute("UPDATE tras_visto SET estado='cancelado', notas='mantener' WHERE grupo=?", (g,))
        conn.commit()
        editar(f"🔒 Se queda: {titulo}")
    elif accion == "del":
        conn.execute("UPDATE tras_visto SET accion='borrar', estado='esperando' WHERE grupo=? AND estado='preguntado'", (g,))
        conn.commit()
        editar(f"🗑️ Lo borro en unos minutos: {titulo} (si es un torrent, cuando acabe de sembrar)")
        global _ultimo
        _ultimo = 0                                     # lo hace el hilo de fondo en su próxima vuelta


def _sembrado(t: ModuleType, unidades) -> dict:
    """{ruta de la unidad: segundos que le faltan sembrando} para las de pepecono que son torrents."""
    falta = {}
    if not any(u.torrents for u in unidades):
        return falta
    info = {x["hash"]: x for x in t.QBittorrentClient(t.QBIT_WEBUI_URL, t.QBIT_WEBUI_USER, t.QBIT_WEBUI_PASS).list_torrents()}
    for u in unidades:
        resto = 0
        for x in u.torrents:
            q = info.get(x["hash"]) or {}
            if RATIO and q.get("ratio", 0) >= RATIO:
                continue
            resto = max(resto, SEMBRAR_H * 3600 - q.get("seeding_time", 0))
        if resto > 0:
            falta[u.ruta] = resto
    return falta


def borrar(t: ModuleType, conn: sqlite3.Connection, filas) -> None:
    """Borra lo visto; espera lo que aún siembra o lo que es un trozo de un pack que no está visto entero."""
    for srv in sorted({r["servidor"] for r in filas}):
        rs = [r for r in filas if r["servidor"] == srv]
        # por carpeta: un pack de temporada solo sale entero (gestion no toca un torrent a medias)
        for carpeta in sorted({os.path.dirname(r["ruta"]) for r in rs}):
            trozo = [r for r in rs if os.path.dirname(r["ruta"]) == carpeta]
            try:
                _borrar_trozo(t, conn, srv, trozo)
            except Exception as exc:
                traceback.print_exc()
                _marca(conn, trozo, "esperando", f"error: {exc}")


def _marca(conn, filas, estado: str, notas: str | None) -> None:
    conn.executemany("UPDATE tras_visto SET estado=?, notas=? WHERE id=?", [(estado, notas, r["id"]) for r in filas])
    conn.commit()


def _borrar_trozo(t: ModuleType, conn, srv: str, filas) -> None:
    plan = gestion.planea(t, conn, "borrar", [[srv, r["ruta"]] for r in filas])
    if plan["errores"]:
        _marca(conn, filas, "esperando", "; ".join(plan["errores"])[:300])
        return
    falta = _sembrado(t, plan["unidades"])
    if falta:
        hasta = time.strftime("%d/%m %H:%M", time.localtime(time.time() + max(falta.values())))
        _marca(conn, filas, "sembrando", f"sembrando hasta {hasta}")
        return
    _marca(conn, filas, "borrando", None)
    tarea = {"texto": "", "inicio": time.time(), "fin": 0, "error": False}
    gestion.tareas[:] = gestion.tareas[-9:] + [tarea]
    gestion._ejecuta(t, "borrar", plan, "", "tras verlo", tarea)
    for r in filas:
        sigue = conn.execute("SELECT 1 FROM medios WHERE servidor=? AND ruta=?", (srv, r["ruta"])).fetchone()
        _marca(conn, [r], "error" if sigue else "hecho", tarea["texto"][:300] if sigue else None)
    print(f"[tras_visto] {srv}: {tarea['texto']}", file=sys.stderr)
