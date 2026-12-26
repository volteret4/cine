"""Borrar y mover vídeos desde la pestaña «Biblioteca» de la web.

Primero se hace un plan (lo que se enseña antes de confirmar) y al ejecutar se vuelve a calcular. Solo se
aceptan rutas que estén en la tabla `medios`. La unidad es el fichero, o la carpeta entera si se han elegido
todos sus vídeos. Lo que es un torrent se borra o se mueve con qBittorrent; de un pack a medias no se toca nada.
Entre servidores: copia a <base>/.moviendo, comprueba, coloca en su sitio y solo entonces borra el origen.
"""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from types import ModuleType

import biblioteca
import catalogo as cat

MARGEN = 5 * 10**9  # bytes que deben quedar libres en el destino
CARPETAS = [e + d for e in ("", cat.ENANOS + "/") for d in cat.TIPO_DIR.values()]

# Igual que la sonda: se ejecuta con «python3 -c» en el servidor que tiene los ficheros, con JSON por la entrada.
OPERA = r'''
import json, os, shutil, sys
VIDEO = set(%r)
EXTRA = {"nfo", "srt", "ass", "ssa", "sub", "idx", "sup", "jpg", "png", "tbn"}
d = json.load(sys.stdin); base = os.path.realpath(d["base"]); op = d["op"]
otras = [os.path.realpath(x) for x in d.get("otras") or []]  # discos a los que apuntan enlaces de la biblioteca
def dentro(p):
    r = os.path.realpath(p)
    if not (os.path.abspath(p).startswith(base + "/") and any(r.startswith(x + "/") for x in [base] + otras)) \
            or p.rstrip("/") == base: sys.exit("fuera de la biblioteca: " + p)
    return p
def ext(n): return n.rpartition(".")[2].lower()
def extras(p):  # .nfo, subtitulos y caratulas con el mismo nombre que el video
    c, n = os.path.split(p); yo = os.path.splitext(n)[0]
    if not os.path.isdir(c): return []
    todos = os.listdir(c); otros = [os.path.splitext(x)[0] for x in todos if ext(x) in VIDEO and x != n]
    return [os.path.join(c, x) for x in todos if ext(x) in EXTRA and x.startswith((yo + ".", yo + "-"))
            and not any(len(o) > len(yo) and x.startswith(o) for o in otros)]
def vacias(p, tope):  # quita las carpetas que se queden vacias, sin llegar a la del tipo
    c = os.path.dirname(p)
    while c.startswith(tope + "/"):
        try: os.rmdir(c)
        except OSError: break
        c = os.path.dirname(c)
if op == "mirar":
    v = os.statvfs(base)
    print(json.dumps({"existen": [p for p in d["rutas"] if os.path.lexists(p)], "libre": v.f_bavail * v.f_frsize}))
elif op == "extras":
    print(json.dumps(extras(dentro(d["ruta"]))))
elif op == "borrar":
    p = dentro(d["ruta"])
    if os.path.islink(p):  # enlace a otro disco: fuera el enlace y lo enlazado
        r = os.path.realpath(p); os.remove(p)
        if os.path.isdir(r): shutil.rmtree(r)
        elif os.path.lexists(r): os.remove(r)
    elif os.path.isdir(p): shutil.rmtree(p)
    else:
        for x in extras(p) + [p]:
            if os.path.lexists(x): os.remove(x)
    vacias(p, d["tope"]); print("{}")
elif op == "mover":
    pares = [(dentro(a), dentro(b)) for a, b in d["pares"]]
    for a, b in pares:
        if os.path.lexists(b): sys.exit("ya existe: " + b)
    for a, b in pares:
        os.makedirs(os.path.dirname(b), exist_ok=True); os.rename(a, b)
    if d.get("tope"): vacias(pares[0][0], d["tope"])
    print("{}")
''' % (cat.VIDEO_EXTS,)


class Error(Exception):
    pass


@dataclass
class Unidad:
    servidor: str
    ruta: str
    tope: str              # carpeta del tipo (o de la cola, en juegos): lo de dentro es relativo a ella
    carpeta: bool
    entradas: list[cat.Entrada]
    torrents: list[dict] = field(default_factory=list)
    destino: str = ""      # ruta final, al mover

    @property
    def nombre(self) -> str:
        return os.path.basename(self.ruta)

    @property
    def tam(self) -> int:
        return sum(e.tamano for e in self.entradas)


_uno = threading.Lock()              # una operación cada vez
tareas: list[dict] = []              # las últimas, para la web


def _ssh(t: ModuleType, servidor: str) -> list[str]:
    return ["ssh", *t.DOCTRINA_SSH_OPTS] if servidor == "doctrina" else ["ssh", "-F", t.SSH_CONFIG]


def _equipo(t: ModuleType, servidor: str) -> str:
    return t.DOCTRINA_SSH if servidor == "doctrina" else t.SSH_HOST


def _opera(t: ModuleType, servidor: str, **datos) -> object:
    cmd = ["python3", "-c", OPERA]
    if servidor != "pepecono":
        cmd = [*_ssh(t, servidor), _equipo(t, servidor), "python3 -c " + shlex.quote(OPERA)]
    r = subprocess.run(cmd, input=json.dumps({"base": biblioteca._base(t, servidor),
                                       "otras": [t.DISCO2_HOST] if servidor == "pepecono" and t.DISCO2_HOST else [],
                                       **datos}),
                       capture_output=True, text=True, timeout=300)
    if r.returncode == 255:
        raise Error(f"{servidor} no responde")
    if r.returncode:
        raise Error((r.stderr.strip().splitlines() or [f"error {r.returncode} en {servidor}"])[-1])
    return json.loads(r.stdout)


def _dentro(ruta: str | None, de: str) -> bool:
    ruta = (ruta or "").rstrip("/")
    return ruta == de or ruta.startswith(de + "/")


# --- plan ---

def _unidades(t: ModuleType, conn, elegidos: list) -> tuple[list[Unidad], list[tuple[cat.Entrada, bool]]]:
    """Agrupa lo elegido. Devuelve también todas las entradas con «¿se ha elegido?»."""
    marca = {(str(s), str(r)) for s, r in elegidos}
    jobs = t.jobs_por_nombre(conn)
    grupos: dict[tuple[str, str], list[tuple[cat.Entrada, bool]]] = {}
    todas = []
    for r in conn.execute("SELECT * FROM medios"):
        s, base = r["servidor"], biblioteca._base(t, r["servidor"])
        e = biblioteca._entrada(t, s, f"{r['tamano']}\t{r['ruta'][len(base) + 1:]}", jobs)
        if e is None:
            continue
        x = (e, (s, e.ruta) in marca)
        todas.append(x)
        tope = f"{base}/{e.zona}" if s == "juegos" else f"{base}/{cat.ENANOS + '/' if e.enanos else ''}{cat.TIPO_DIR[e.tipo]}"
        grupos.setdefault((s, tope, e.item), []).append(x)
    if sum(m for _, m in todas) != len(marca) or not marca:
        raise Error("Algo de lo elegido ya no está en la biblioteca. Pulsa ↻ y vuelve a elegir.")
    unidades = []
    for (s, tope, item), xs in grupos.items():
        sel = [e for e, m in xs if m]
        if not sel:
            continue
        ruta = f"{tope}/{item}"
        if len(sel) == len(xs) and sel[0].ruta != ruta:
            unidades.append(Unidad(s, ruta, tope, True, sel))
        else:
            unidades += [Unidad(s, e.ruta, tope, False, [e]) for e in sel]
    return unidades, todas


def planea(t: ModuleType, conn, op: str, elegidos: list, servidor: str = "", carpeta: str = "") -> dict:
    """{unidades, errores, avisos}. No cambia nada."""
    if op not in ("borrar", "mover"):
        raise Error("Acción desconocida.")
    unidades, todas = _unidades(t, conn, elegidos)
    errores, avisos = [], []
    if any(u.servidor == "pepecono" for u in unidades):
        try:
            torrents = t.QBittorrentClient(t.QBIT_WEBUI_URL, t.QBIT_WEBUI_USER, t.QBIT_WEBUI_PASS).list_torrents()
        except Exception as exc:
            raise Error(f"qBittorrent no responde y no sé qué se está compartiendo: {exc}")
        for u in (u for u in unidades if u.servidor == "pepecono"):
            for x in torrents:
                c = t.translate_container_path(x["content_path"]).rstrip("/")
                if _dentro(c, u.ruta):
                    u.torrents.append({"hash": x["hash"], "ruta": c})
                elif _dentro(u.ruta, c):
                    errores.append(f"{u.nombre}: es parte del torrent «{x['name']}». Elige el pack entero.")
            if u.torrents and (op == "borrar" or servidor not in ("", "pepecono")):
                avisos.append(f"Deja de compartirse en qBittorrent: {u.nombre}")
    if any(u.servidor == "juegos" for u in unidades):
        import web  # aquí y no arriba: web importa este módulo
        td = web.tdarr_estado()
        if not td["ok"]:
            raise Error(f"No puedo saber si Tdarr está usando esos ficheros: {td['error']}")
        for u in (u for u in unidades if u.servidor == "juegos"):
            if any(_dentro(w["fichero"], web.ruta_tdarr(u.ruta)) for w in td["trabajos"]):
                errores.append(f"{u.nombre}: Tdarr lo está convirtiendo ahora.")
            elif _jobs_de_juegos(t, conn, u):
                avisos.append(f"Está en la cola de conversión y sale de ella: {u.nombre}")
    for u in unidades:
        if u.servidor == "pepecono" and (op == "borrar" or servidor not in ("", "pepecono")):
            for r in conn.execute("SELECT * FROM jobs WHERE status='copied_back' AND delete_after IS NOT NULL"):
                if _dentro(r["tdarr_out_path"], u.ruta) and not any(_dentro(r["content_path"], v.ruta) for v in unidades):
                    avisos.append(f"Se cancela el borrado previsto del original: {r['torrent_name']}")
    if op == "borrar":
        clave = lambda e: (cat.clave(e.item, e.tipo), e.episodio)
        quedan = {clave(e) for e, m in todas if not m}
        unicos = sum(clave(e) not in quedan for e, m in todas if m)
        if unicos:
            avisos.insert(0, f"⚠️ {unicos} fichero(s) no tienen otra copia en ningún servidor.")
    else:
        _destinos(t, unidades, servidor, carpeta, errores)
    return {"unidades": unidades, "errores": errores, "avisos": avisos}


def _destinos(t: ModuleType, unidades: list[Unidad], servidor: str, carpeta: str, errores: list[str]) -> None:
    if servidor not in ("pepecono", "doctrina") or (carpeta and carpeta not in CARPETAS):
        raise Error("Destino no válido.")
    if servidor == "doctrina" and not t.DOCTRINA_SSH:
        raise Error("La copia a doctrina está desactivada.")
    base = biblioteca._base(t, servidor)
    for u in unidades:
        e = u.entradas[0]
        c = carpeta or f"{cat.ENANOS + '/' if e.enanos else ''}{cat.TIPO_DIR[e.tipo]}"
        u.destino = f"{base}/{c}/{u.ruta[len(u.tope) + 1:]}"
        if u.servidor == servidor and u.destino == u.ruta:
            errores.append(f"{u.nombre}: ya está en esa carpeta.")
        elif u.servidor == "juegos" and servidor == "doctrina":
            errores.append(f"{u.nombre}: de juegos a doctrina no se puede directamente; pásalo antes a pepecono.")
        elif u.servidor == servidor and any(x["ruta"] != u.ruta for x in u.torrents):
            errores.append(f"{u.nombre}: dentro de la carpeta hay torrents sueltos; muévelos en qBittorrent.")
    if len({u.destino for u in unidades}) < len(unidades):
        errores.append("Hay dos ficheros elegidos que acabarían en la misma ruta.")
    if errores:
        return
    v = _opera(t, servidor, op="mirar", rutas=[u.destino for u in unidades])
    errores += [f"{os.path.basename(p)}: ya hay uno igual en {servidor}. Si este sobra, bórralo." for p in v["existen"]]
    hace_falta = sum(u.tam for u in unidades if u.servidor != servidor)
    if hace_falta and v["libre"] < hace_falta + MARGEN:
        errores.append(f"No cabe en {servidor}: hacen falta {cat.fmt_size(hace_falta)} y quedan {cat.fmt_size(v['libre'])}.")


def resumen(plan: dict) -> dict:
    return {"ok": not plan["errores"], "errores": plan["errores"], "avisos": list(dict.fromkeys(plan["avisos"])),
            "tam": sum(u.tam for u in plan["unidades"]),
            "unidades": [{"srv": u.servidor, "nombre": u.nombre, "ruta": u.ruta, "destino": u.destino, "carpeta": u.carpeta,
                          "ficheros": len(u.entradas), "tam": u.tam} for u in plan["unidades"]]}


# --- lo que cambia en la cola del bot ---

def _jobs_de_juegos(t: ModuleType, conn, u: Unidad) -> list:
    """Trabajos en cola cuyo origen o salida en juegos es esta unidad (la salida puede cambiar de extensión)."""
    if u.servidor != "juegos" or (not u.carpeta and os.path.dirname(u.ruta) != u.tope):
        return []
    n = lambda p: cat.sin_ext(os.path.basename(p.rstrip("/")))
    return [r for r in conn.execute("SELECT * FROM jobs WHERE status='queued_tdarr' AND tdarr_src_path IS NOT NULL")
            if n(r["tdarr_src_path"]) == n(u.ruta)]


def _olvida(t: ModuleType, conn, u: Unidad) -> None:
    """La unidad ya no está en su servidor: que el bot no la espere ni borre la otra versión."""
    biblioteca.baja(conn, u.servidor, u.ruta)
    nota = "quitado desde la web"
    if u.servidor == "juegos":
        for r in _jobs_de_juegos(t, conn, u):
            t.touch(conn, r["id"], status="declined", notes=nota)
        for r in conn.execute("SELECT * FROM vistos WHERE estado='copiada'").fetchall():
            if cat.sin_ext(os.path.basename(r["path"])) == cat.sin_ext(u.nombre):
                t.vistos_set(conn, r["id"], estado="mantener", notes=nota)
    if u.servidor != "pepecono":
        return
    for r in conn.execute("SELECT * FROM jobs WHERE status NOT IN ('deleted', 'declined')").fetchall():
        if _dentro(r["content_path"], u.ruta):
            if r["status"] == "copied_back":
                t.touch(conn, r["id"], status="deleted", notes=nota)
            elif not r["tdarr_src_path"]:
                t.touch(conn, r["id"], status="declined", notes=nota)
        elif _dentro(r["tdarr_out_path"], u.ruta):  # se va el convertido: el original se queda
            t.touch(conn, r["id"], delete_after=None, delete_confirmed=0)
    for r in conn.execute("SELECT * FROM vistos WHERE estado NOT IN ('mantener', 'borrado')").fetchall():
        if _dentro(r["path"], u.ruta):
            t.vistos_set(conn, r["id"], estado="borrado", notes=nota)
        elif _dentro(r["out_path"], u.ruta):
            t.vistos_set(conn, r["id"], estado="mantener", notes=nota)


def _renombra(t: ModuleType, conn, u: Unidad) -> None:
    """Movida dentro del mismo servidor: la misma ruta nueva en la biblioteca, los trabajos y los vistos."""
    biblioteca.movido(conn, u.servidor, u.ruta, u.destino)
    if u.servidor != "pepecono":
        return
    partes = os.path.relpath(u.destino, biblioteca._base(t, "pepecono")).split("/")
    enanos = partes[0] == cat.ENANOS
    tipo = cat.DIR_TIPO[partes[1 if enanos else 0]]
    for tabla, col in (("jobs", "content_path"), ("jobs", "tdarr_out_path"), ("vistos", "path"), ("vistos", "out_path")):
        for r in conn.execute(f"SELECT id, {col} AS p FROM {tabla}").fetchall():
            if not _dentro(r["p"], u.ruta):
                continue
            conn.execute(f"UPDATE {tabla} SET {col}=? WHERE id=?", (u.destino + r["p"].rstrip("/")[len(u.ruta):], r["id"]))
            if col == "content_path":  # si no, el bot lo devolvería a su carpeta de antes
                conn.execute("UPDATE jobs SET category_type=?, category_age=CASE WHEN category_age IS NULL AND ?=0 THEN NULL "
                             "ELSE ? END WHERE id=?", (tipo, enanos, "enanos" if enanos else "adultos", r["id"]))
    conn.commit()


# --- ejecución ---

def _espera(condicion, segundos: int) -> bool:
    fin = time.time() + segundos
    while not condicion():
        if time.time() > fin:
            return False
        time.sleep(0.5)
    return True


def _borra(t: ModuleType, conn, u: Unidad) -> None:
    if u.torrents:
        client = t.QBittorrentClient(t.QBIT_WEBUI_URL, t.QBIT_WEBUI_USER, t.QBIT_WEBUI_PASS)
        for x in u.torrents:
            client.delete_torrent(x["hash"], delete_files=True)
        _espera(lambda: not any(os.path.exists(x["ruta"]) for x in u.torrents), 20)
    _opera(t, u.servidor, op="borrar", ruta=u.ruta, tope=u.tope)  # lo que quede: .nfo, subtítulos, carpetas
    _olvida(t, conn, u)


def _mueve_dentro(t: ModuleType, conn, u: Unidad) -> None:
    extras = [] if u.carpeta else _opera(t, u.servidor, op="extras", ruta=u.ruta)
    dir_a = os.path.dirname(u.destino)
    pares = [[x, f"{dir_a}/{os.path.basename(x)}"] for x in extras]
    if u.torrents:
        client = t.QBittorrentClient(t.QBIT_WEBUI_URL, t.QBIT_WEBUI_USER, t.QBIT_WEBUI_PASS)
        carpeta = os.path.relpath(dir_a, biblioteca._base(t, "pepecono"))
        categoria = carpeta.replace(cat.ENANOS + "/", t.ENANOS_PREFIX)
        for x in u.torrents:
            if t.en_disco2(x["ruta"]):  # se queda en su disco
                client.move_to_category(x["hash"], categoria + t.DISCO2_SUFIJO, f"{t.DISCO2_QBIT}/{carpeta}")
            else:
                client.move_to_category(x["hash"], categoria, f"{t.CONTAINER_DOWNLOADS_PREFIX}/{carpeta}")
        if not _espera(lambda: os.path.exists(u.destino) and not os.path.exists(u.ruta), 60):
            raise Error("qBittorrent no lo ha movido todavía; míralo allí y pulsa ↻")
    else:
        pares.insert(0, [u.ruta, u.destino])
    if pares:
        _opera(t, u.servidor, op="mover", pares=pares, tope=u.tope)
    _renombra(t, conn, u)


def _mueve_fuera(t: ModuleType, conn, u: Unidad, servidor: str) -> None:
    fuentes = [u.ruta] + ([] if u.carpeta else _opera(t, u.servidor, op="extras", ruta=u.ruta))
    # nombre fijo para el mismo destino: si se corta, al repetirlo sigue donde iba
    paso = f"{biblioteca._base(t, servidor)}/.moviendo/{hashlib.sha1(u.destino.encode()).hexdigest()[:12]}"
    remoto = u.servidor if servidor == "pepecono" else servidor
    equipo = _equipo(t, remoto)
    if servidor == "pepecono":
        os.makedirs(paso, exist_ok=True)
        origen, destino = [f"{equipo}:{f}" for f in fuentes], paso + "/"
    else:
        r = subprocess.run([*_ssh(t, remoto), equipo, f"mountpoint -q {shlex.quote(biblioteca._base(t, servidor))} && mkdir -p {shlex.quote(paso)}"],
                           capture_output=True, text=True, timeout=60)
        if r.returncode:
            raise Error(f"{servidor} no responde o no tiene el disco montado")
        origen, destino = fuentes, f"{equipo}:{paso}/"
    rsync = ["rsync", "-a", "--partial", "--timeout=120", "--protect-args", "-e", shlex.join(_ssh(t, remoto))]
    r = subprocess.run([*rsync, *origen, destino], capture_output=True, text=True)
    if r.returncode:
        raise Error("la copia ha fallado (el original sigue en su sitio): " + (r.stderr.strip().splitlines() or ["?"])[-1])
    r = subprocess.run([*rsync, "-n", "--size-only", "--no-perms", "--no-owner", "--no-group", "--omit-dir-times",
                        "--no-times", "--out-format=%n", *origen, destino], capture_output=True, text=True)
    if r.returncode or [x for x in r.stdout.splitlines() if x and not x.endswith("/")]:
        raise Error("la copia no coincide con el original, que sigue en su sitio")
    dir_a = os.path.dirname(u.destino)
    _opera(t, servidor, op="mover", tope=f"{biblioteca._base(t, servidor)}/.moviendo",
           pares=[[f"{paso}/{os.path.basename(f)}", f"{dir_a}/{os.path.basename(f)}"] for f in fuentes])
    biblioteca.copiado(conn, u.servidor, u.ruta, servidor, u.destino)
    _borra(t, conn, u)


def _ejecuta(t: ModuleType, op: str, plan: dict, servidor: str, quien: str, tarea: dict) -> None:
    hechos, fallos = [], []
    with _uno:
        conn = t.get_conn()
        try:
            for i, u in enumerate(plan["unidades"], 1):
                tarea["texto"] = f"{'Borrando' if op == 'borrar' else 'Moviendo'} {i} de {len(plan['unidades'])}: {u.nombre}"
                try:
                    if op == "borrar":
                        _borra(t, conn, u)
                    elif u.servidor == servidor:
                        _mueve_dentro(t, conn, u)
                    else:
                        _mueve_fuera(t, conn, u, servidor)
                    hechos.append(u)
                except Exception as exc:
                    if not isinstance(exc, Error):
                        traceback.print_exc()
                    fallos.append(f"{u.nombre}: {exc}")
        finally:
            conn.close()
    lineas = [f"• {u.nombre} ({u.servidor}{' → ' + servidor + ' · ' + os.path.dirname(u.destino) if op == 'mover' else ''})" for u in hechos]
    titulo = f"{'🗑️ Borrado' if op == 'borrar' else '🚚 Movido'} desde la web ({quien}): {len(hechos)}, {cat.fmt_size(sum(u.tam for u in hechos)) or '0 B'}"
    tarea.update(fin=time.time(), error=bool(fallos),
                 texto="; ".join(fallos) if fallos else f"{'Borrado' if op == 'borrar' else 'Movido'}: {len(hechos)} elemento(s)")
    print(f"[gestion] {titulo} {lineas} fallos={fallos}", file=sys.stderr)
    try:
        partes = ([titulo] + lineas[:20] + ([f"… y {len(lineas) - 20} más"] if len(lineas) > 20 else [])) if hechos else []
        t.send_notification("\n".join(partes + [f"⚠️ {f}" for f in fallos[:10]])[:4000])
    except Exception:
        traceback.print_exc()


def pide(t: ModuleType, conn, datos: dict, quien: str) -> dict:
    """Punto de entrada de la web. Sin «confirmado», solo devuelve el plan."""
    op, servidor = str(datos.get("op", "")), str(datos.get("servidor", ""))
    try:
        plan = planea(t, conn, op, datos.get("elegidos") or [], servidor, str(datos.get("carpeta", "")))
    except Error as exc:
        return {"ok": False, "errores": [str(exc)], "avisos": [], "unidades": [], "tam": 0}
    if plan["errores"] or not datos.get("confirmado"):
        return resumen(plan)
    tarea = {"texto": "En espera", "inicio": time.time(), "fin": 0, "error": False}
    tareas[:] = [x for x in tareas if not x["fin"] or time.time() - x["fin"] < 3600][-9:] + [tarea]
    hilo = threading.Thread(target=_ejecuta, args=(t, op, plan, servidor, quien, tarea), daemon=True, name="gestion")
    hilo.start()
    hilo.join(6)  # lo rápido se contesta ya; lo largo sigue solo
    return {"ok": not tarea["error"], "mensaje": tarea["texto"] if tarea["fin"] else "En marcha; te aviso por Telegram al acabar"}
