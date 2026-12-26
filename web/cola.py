"""Cola de lo que ver: recomendaciones de Obsidian y peticiones de Kodi → HD-Olimpo → qBittorrent → comida y cena.

- Bandeja: las notas de `10 Recomendaciones/{Películas,Series}` (wiki_auto/recs.py) con `estado: pendiente` y las
  peticiones del addon de Kodi (pedidas.json) que aún no se han aceptado ni descartado.
- Cola: lo aceptado, en orden de prioridad. Se mantienen descargadas COLA_PELIS películas sin ver y, de las primeras
  COLA_SERIES series, la temporada por la que vas; cuando has visto más de un tercio y quedan COLA_ADELANTO capítulos,
  también la siguiente. Temporada ya emitida: un pack. Temporada en emisión: capítulos sueltos según salen (por TMDB se
  sabe qué día sale cada uno; hasta entonces no se busca en el tracker; ese día y el siguiente, sin caché).
- Versión: la eliges tú, entre todas las del tracker, en la web («Por elegir») o con los botones que manda el bot del
  orquestador por Telegram (callback cola:e:<id>, que el orquestador pasa a /api/cola/elegir). De una serie en emisión
  eliges el primer capítulo; los siguientes del mismo release (resolución, tipo y grupo) bajan solos.
- Descarga: el .torrent va a qBittorrent por su API, igual que por la carpeta vigilada (el orquestador de Tdarr
  pregunta Enanos/Adultos). Si no cabe en el primer disco y PELIS2_ACTIVO=1, va al segundo.
- Visto: lo que apunta rumbo-cine en el calendario `cine` de Radicale. La peli pasa a vista (y su nota a
  `estado: visto`); la serie avanza al capítulo siguiente al último visto.
- Comida y cena: propuesta de los próximos días con lo ya descargado (capítulo en la comida y entre semana, peli las
  noches de COLA_DIAS_PELI). Lo que no se ve vuelve a salir el día siguiente; si se ve otra cosa, la comida o cena queda
  hecha con lo visto. Las que se fijan a mano en la web se respetan. Todo va al calendario «Comida y cena».

En la nota de Obsidian solo se toca `cola:` (en cola, descargada, descartada) y, al verla, `estado: visto`.
"""
import datetime as dt
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import threading
import time
import traceback
from pathlib import Path

import requests
import yaml

from tmdb import norma, parecido
from trakt import Trakt

ENV = os.environ.get
PELIS = int(ENV("COLA_PELIS", "5"))
SERIES = int(ENV("COLA_SERIES", "3"))
ADELANTO = int(ENV("COLA_ADELANTO", "3"))      # capítulos que quedan cuando se pide la temporada siguiente
DIAS_VISTA = int(ENV("COLA_DIAS_PLAN", "7"))
DIAS_PELI = {int(x) for x in ENV("COLA_DIAS_PELI", "4,5").split(",") if x.strip()}   # 0 = lunes: viernes y sábado
COMIDAS = {"comida": ENV("COLA_HORA_COMIDA", "14:30"), "cena": ENV("COLA_HORA_CENA", "21:30")}
RESERVA_GB = float(ENV("COLA_RESERVA_GB", "40"))       # lo que se deja libre en cada disco
DISCO1 = ENV("COLA_DISCO1", "/mnt/NFS/Pelis")           # visto desde aquí / desde qBittorrent
DISCO2 = ENV("COLA_DISCO2", "/mnt/ssd-kingston/Pelis2")
QBIT_DISCO2 = ENV("COLA_QBIT_DISCO2", "/config/Pelis2")
PELIS2 = ENV("PELIS2_ACTIVO", "") == "1"
TG_MAX = int(ENV("COLA_TG_MAX", "40"))                 # botones por mensaje de Telegram
CASTELLANO = re.compile(r"\b(es|esp|spa|castellano|español|dual|multi)\b", re.I)
RE_EP = re.compile(r"\bS(\d{1,2})\s?E(\d{1,3})(?:\s?-\s?E?(\d{1,3}))?\b|\b(\d{1,2})x(\d{2,3})\b", re.I)
RE_VARIAS = re.compile(r"\bS(\d{1,2})\s?-\s?S?(\d{1,2})\b|temporadas?\s*(\d{1,2})\s*(?:-|a)\s*(\d{1,2})", re.I)
RE_COMPLETA = re.compile(r"serie completa|complete series|completa\]|\bcompleta\b", re.I)
RE_TEMP = re.compile(r"\bS(\d{1,2})\b|\btemporada\s*(\d{1,2})\b", re.I)
RE_SERIE_KODI = re.compile(r"^📺\s*(.+?)\s+(\d+)x(\d+)")
RE_PELI_KODI = re.compile(r"^🎬\s*(.+?)(?:\s+\((\d{4})\))?$")
CARPETAS = {"movie": "Películas", "tv": "Series"}
CAL = "comida_cena"
CAL_PROPS = {"D:displayname": "Comida y cena", "C:supported-calendar-component-set": "VEVENT",
             "ICAL:calendar-color": "#0ea5e9ff", "tag": "VCALENDAR"}


def hoy():
    return dt.date.today()


def ahora():
    return dt.datetime.now()


def ep(s, e):
    return f"S{int(s):02d}E{int(e):02d}"


# ------------------------------------------------------------------ .torrent → infohash
def _bdecode_span(b, i):
    """Fin del valor bencode que empieza en i."""
    c = b[i:i + 1]
    if c == b"i":
        return b.index(b"e", i) + 1
    if c in (b"l", b"d"):
        i += 1
        while b[i:i + 1] != b"e":
            i = _bdecode_span(b, i)
        return i + 1
    dos = b.index(b":", i)
    return dos + 1 + int(b[i:dos])


def infohash(datos):
    """sha1 del diccionario «info» de un .torrent."""
    i = 1
    while datos[i:i + 1] != b"e":
        fin_k = _bdecode_span(datos, i)
        k = datos[datos.index(b":", i) + 1:fin_k]
        fin_v = _bdecode_span(datos, fin_k)
        if k == b"info":
            return hashlib.sha1(datos[fin_k:fin_v]).hexdigest()
        i = fin_v
    raise ValueError("el .torrent no tiene «info»")


# ------------------------------------------------------------------ qBittorrent
class Qbit:
    def __init__(self, url, usuario, clave):
        self.url, self.usuario, self.clave = (url or "").rstrip("/"), usuario, clave
        self.s = requests.Session()
        self.dentro = False

    @property
    def activo(self):
        return bool(self.url)

    def _pedir(self, metodo, ruta, **kw):
        for _ in range(2):
            if not self.dentro:
                r = self.s.post(f"{self.url}/api/v2/auth/login", data={"username": self.usuario, "password": self.clave},
                                timeout=20)
                if r.text.strip() != "Ok.":
                    raise RuntimeError("qBittorrent no acepta el usuario o la clave (QBIT_*)")
                self.dentro = True
            r = self.s.request(metodo, f"{self.url}/api/v2/{ruta}", timeout=60, **kw)
            if r.status_code == 403:
                self.dentro = False
                continue
            r.raise_for_status()
            return r
        raise RuntimeError("qBittorrent rechaza la sesión")

    def info(self, hashes):
        if not hashes:
            return {}
        r = self._pedir("GET", "torrents/info", params={"hashes": "|".join(hashes)})
        return {t["hash"]: t for t in r.json()}

    def añadir(self, datos, nombre, carpeta=None):
        data = {"savepath": carpeta, "autoTMM": "false"} if carpeta else {}
        self._pedir("POST", "torrents/add", files={"torrents": (nombre + ".torrent", datos)}, data=data)


# ------------------------------------------------------------------ Obsidian
def leer_nota(p):
    texto = p.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n", texto, re.S)
    try:
        return (yaml.safe_load(m.group(1)) or {}) if m else {}
    except yaml.YAMLError:
        return {}


def poner_en_nota(p, campo, valor):
    """Cambia (o añade) un campo del frontmatter sin tocar lo demás."""
    try:
        texto = p.read_text(encoding="utf-8")
    except OSError:
        return
    m = re.match(r"^---\n(.*?)\n---\n", texto, re.S)
    if not m:
        return
    cab = m.group(1)
    linea = f"{campo}: {json.dumps(valor, ensure_ascii=False)}" if valor is not None else None
    if re.search(rf"^{campo}:.*$", cab, re.M):
        nueva = re.sub(rf"^{campo}:.*$\n?", (linea + "\n") if linea else "", cab + "\n", count=1, flags=re.M).rstrip("\n")
    elif linea:
        nueva = cab + "\n" + linea
    else:
        return
    if nueva != cab:
        tmp = p.with_name("." + p.name + ".cola")
        tmp.write_text(f"---\n{nueva}\n---\n" + texto[m.end():], encoding="utf-8")
        os.replace(tmp, p)


# ------------------------------------------------------------------ elegir versión
def ordenar(versiones):
    """4K, 1080p, 720p y lo demás; dentro, con más semillas antes."""
    orden = {"2160p": 0, "1080p": 1, "1080i": 1, "720p": 2}
    return sorted(versiones, key=lambda t: (orden.get(t["resolucion"], 3), -(t.get("semillas") or 0)))


def etiqueta(t):
    """«1080p · WEB-DL · 12,3 GB · 🌱45 · ES» para un botón."""
    partes = [t["resolucion"] or "?", t["tipo"] or "", f"{t['bytes'] / 2**30:.1f} GB".replace(".", ","),
              f"🌱{t.get('semillas') or 0}"]
    if CASTELLANO.search(t["nombre"]):
        partes.append("ES")
    if t.get("freeleech") and str(t["freeleech"]) not in ("0", "0%", "False"):
        partes.append("FL")
    return " · ".join(p for p in partes if p)[:60]


def firma(t):
    """Lo que hace que dos capítulos sean «del mismo release»: resolución, tipo y grupo."""
    grupo = re.findall(r"[\[(]([^\[\]()]+)[\])]|-(\w+)$", t["nombre"].strip())
    g = (grupo[-1][0] or grupo[-1][1]) if grupo else ""
    return f"{t['resolucion']}|{t['tipo']}|{g}".lower()


def temporadas_de(t, info, terminada):
    """Temporadas que trae un torrent (pack de una, de varias o serie completa)."""
    q = que_trae(t["nombre"])
    if not q:                                      # sin marca: la serie entera, si es de una temporada o ya acabó
        return list(info["temporadas"]) if terminada or len(info["temporadas"]) == 1 else []
    if q[0] == "temp":
        return [q[1]]
    if q[0] != "varias":
        return []
    if q[2] is None and not terminada:
        return []                                  # «completa» de una serie que sigue: no se sabe hasta dónde
    ult = q[2] or max(info["temporadas"], default=0)
    return [x for x in info["temporadas"] if q[1] <= x <= ult]


def que_trae(nombre):
    """("ep", temporada, primero, último) | ("temp", temporada) | ("varias", primera, última | None = todas) | None,
    según el nombre del torrent."""
    if m := RE_VARIAS.search(nombre):
        a, b = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        return ("varias", int(a), int(b))
    if RE_COMPLETA.search(nombre):
        return ("varias", 1, None)
    if m := RE_EP.search(nombre):
        if m.group(1):
            s, e1, e2 = int(m.group(1)), int(m.group(2)), int(m.group(3) or m.group(2))
        else:
            s, e1 = int(m.group(4)), int(m.group(5))
            e2 = e1
        return ("ep", s, e1, e2)
    if m := RE_TEMP.search(nombre):
        return ("temp", int(m.group(1) or m.group(2)))
    return None


# ------------------------------------------------------------------ la cola
class Cola:
    def __init__(self, bd, tmdb, tracker, en_canal=None):
        self.tmdb, self.tracker, self.en_canal = tmdb, tracker, en_canal or (lambda: {})
        self.items = bd.tabla("cola", cache=True)        # "movie:123" | "tv:123" -> item
        self.plan = bd.tabla("cola_plan", cache=True)    # "AAAA-MM-DD/comida" -> hueco
        self.ajustes = bd.tabla("cola_ajustes")
        self.wiki = Path(os.path.expanduser(ENV("COLA_WIKI", "~/wiki"))) / "10 Recomendaciones"
        self.radicale = Path(os.path.expanduser(ENV("COLA_RADICALE", "")))
        self.pedidas = [Path(os.path.expanduser(p)) for p in ENV(
            "COLA_PEDIDAS", "~/.kodi/userdata/addon_data/plugin.video.peticiones/pedidas.json").split(":") if p]
        self.trakt = Trakt(self.ajustes)
        # otras cuentas de Trakt, solo para ver qué se ha visto allí (COLA_TRAKT_OTRAS=doctrina,…)
        self.trakts = {"yo": self.trakt} | {c: Trakt(self.ajustes, c) for c in
                                            ENV("COLA_TRAKT_OTRAS", "doctrina").split(",") if c.strip()}
        self.qbit = Qbit(ENV("QBIT_URL"), ENV("QBIT_USUARIO", "admin"), ENV("QBIT_CLAVE", ""))
        self.cerrojo = threading.RLock()
        self.estado = {"ultima": None, "error": "", "log": []}

    def apuntar(self, texto):
        self.estado["log"] = ([time.strftime("%d/%m %H:%M ") + texto] + self.estado["log"])[:40]
        print("cola:", texto, flush=True)

    # -------------------------------------------------------------- entradas
    def leer_bandeja(self):
        """Mete en la bandeja lo nuevo de Obsidian y de Kodi; pone al día lo que ya está."""
        for tipo, carpeta in CARPETAS.items():
            for p in sorted((self.wiki / carpeta).glob("*.md")):
                d = leer_nota(p)
                m = re.fullmatch(r"tmdb:(movie|tv):(\d+)", str(d.get("id") or ""))
                if not m:
                    continue
                k = f"{m[1]}:{m[2]}"
                it = self.items.get(k)
                if it is None:
                    if d.get("estado") != "pendiente":
                        continue
                    it = self.nuevo(m[1], int(m[2]), d.get("titulo"), d.get("año"), d.get("portada"))
                    it["estado"] = {"descartada": "descartada", "en cola": "cola", "descargada": "cola"}.get(
                        d.get("cola"), "bandeja")
                it["nota"] = str(p.relative_to(self.wiki.parent))
                it["recomendado_por"] = [re.sub(r"^\[\[|\]\]$", "", str(x)) for x in d.get("recomendado_por") or []]
                it["titulo_original"] = d.get("titulo_original") or it.get("titulo_original")
                if d.get("estado") == "visto" and it["estado"] not in ("vista",) and tipo == "movie":
                    it["estado"] = "vista"
                self.items.put(k, it)
        for f in self.pedidas:
            try:
                pedidas = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            for clave, v in pedidas.items():
                tipo, tid = ("tv", clave[3:]) if clave.startswith("tv:") else ("movie", clave)
                if not tid.isdigit():
                    continue
                k = f"{tipo}:{tid}"
                it = self.items.get(k)
                origen = f"Kodi ({v.get('perfil') or '?'})"
                if it is None:
                    poster = v.get("poster")
                    it = self.nuevo(tipo, int(tid), v.get("titulo"), (v.get("fecha_estreno") or "")[:4] or None,
                                    f"https://image.tmdb.org/t/p/w342{poster}" if poster else None)
                if origen not in it["recomendado_por"]:
                    it["recomendado_por"].append(origen)
                    self.items.put(k, it)

    def nuevo(self, tipo, tid, titulo, año, portada):
        return {"tipo": tipo, "tmdb": tid, "titulo": titulo or str(tid), "año": año, "portada": portada,
                "estado": "bandeja", "prioridad": time.time(), "recomendado_por": [], "nota": None,
                "añadido": time.strftime("%Y-%m-%d"), "torrent": None, "caps": {}, "siguiente": [1, 1],
                "proximo": None, "hdo": None, "aviso": ""}

    def nota_de(self, it):
        return self.wiki.parent / it["nota"] if it.get("nota") else None

    def marcar_nota(self, it, campo, valor):
        if p := self.nota_de(it):
            poner_en_nota(p, campo, valor)

    # -------------------------------------------------------------- lo que pide la web
    def accion(self, k, que, **datos):
        with self.cerrojo:
            it = self.items.get(k)
            if not it:
                raise KeyError(k)
            if que == "aceptar":
                it["estado"] = "cola"
                it["prioridad"] = max([i["prioridad"] for i in self.items.todo().values() if i["estado"] == "cola"]
                                      + [0]) + 1
                self.marcar_nota(it, "cola", "en cola")
            elif que == "descartar":
                it["estado"] = "descartada"
                self.marcar_nota(it, "cola", "descartada")
            elif que == "devolver":                         # a la bandeja
                it["estado"] = "bandeja"
                self.marcar_nota(it, "cola", None)
            elif que == "vista":                            # {"antes": true} = la vi hace tiempo
                self.dar_por_vista(it, "ya vista" if datos.get("antes") else "")
                self.a_trakt(it, ahora=not datos.get("antes"))
                if datos.get("nota") and self.trakt.token:
                    try:
                        self.valorar(it, datos["nota"])
                    except Exception as e:
                        self.apuntar(f"Trakt: no se pudo valorar {it['titulo']}: {e}")
            elif que == "nota":                             # {"nota": 1-10 | null}
                self.valorar(it, datos.get("nota"))
            elif que == "mover":                            # {"antes_de": clave | None (al final)}
                en_cola = sorted((i for kk, i in self.items.todo().items() if i["estado"] == "cola" and kk != k),
                                 key=lambda i: i["prioridad"])
                otro = self.items.get(datos.get("antes_de") or "")
                if otro and otro in en_cola:
                    j = en_cola.index(otro)
                    antes = en_cola[j - 1]["prioridad"] if j else otro["prioridad"] - 2
                    it["prioridad"] = (antes + otro["prioridad"]) / 2
                else:
                    it["prioridad"] = (en_cola[-1]["prioridad"] + 1) if en_cola else 1
            elif que == "capitulo":                         # {"temporada", "episodio"}: por dónde vas
                it["siguiente"] = [int(datos["temporada"]), int(datos["episodio"])]
            else:
                raise ValueError(f"acción desconocida: {que}")
            self.items.put(k, it)
            return it

    def dar_por_vista(self, it, motivo=""):
        it["estado"] = "vista"
        it["vista"] = time.strftime("%Y-%m-%d")
        it["motivo"] = motivo
        self.marcar_nota(it, "estado", "visto")
        self.marcar_nota(it, "cola", None)

    # -------------------------------------------------------------- Trakt
    def a_trakt(self, it, ahora):
        k = f"{it['tipo']}:{it['tmdb']}"
        if not self.trakt.token or k in self.ajustes.get("trakt_ids", []):
            return
        try:
            self.trakt.apuntar_visto(it["tipo"], it["tmdb"], ahora=ahora)
            self.apuntar(f"Trakt: apuntada {it['titulo']}")
        except Exception as e:
            self.apuntar(f"Trakt: no se pudo apuntar {it['titulo']}: {e}")

    def valorar(self, it, nota):
        nota = int(nota) if nota else None
        if nota is not None and not 1 <= nota <= 10:
            raise ValueError("la nota va de 1 a 10")
        if not self.trakt.token:
            raise ValueError("Trakt no está conectado")
        try:
            self.trakt.valorar(it["tipo"], it["tmdb"], nota)
        except Exception as e:
            raise ValueError(f"Trakt: {e}") from e
        it["nota_trakt"] = nota
        self.apuntar(f"Trakt: {it['titulo']} → {nota or 'sin nota'}")

    def titulos_tmdb(self, k, v):
        """Títulos (inglés de Trakt, castellano y original de TMDB) y capítulos por temporada; cacheado 7 días."""
        c = self.ajustes.get(f"tmdbtit:{k}")
        if not c or time.time() - c["cuando"] > 7 * 86400:
            tipo, tid = k.split(":")
            d = self.tmdb.get(f"/{tipo}/{tid}") or {}
            c = {"cuando": time.time(),
                 "titulos": [t for t in (d.get("title") or d.get("name"), d.get("original_title") or d.get("original_name"))
                             if t],
                 "temporadas": {str(x["season_number"]): x.get("episode_count") or 0 for x in d.get("seasons", [])
                                if x.get("season_number")}}
            self.ajustes.put(f"tmdbtit:{k}", c)
        return c

    def detalle_trakt(self, cuenta, vistos):
        """Lo visto en una cuenta, para la pestaña de conversión (comparar servidores)."""
        items = []
        for k, v in vistos.items():
            c = self.titulos_tmdb(k, v)
            x = {"k": k, "tipo": k.split(":")[0], "año": v.get("año"), "nota": v.get("valorada"),
                 "titulos": list(dict.fromkeys([t for t in [v.get("titulo"), *c["titulos"]] if t])),
                 "completa": v.get("completa")}
            if x["tipo"] == "tv":
                x["temporadas"] = {s: [v.get("temporadas", {}).get(s, 0), n] for s, n in c["temporadas"].items()}
                x["eps"] = v.get("eps") or {}
            items.append(x)
        self.ajustes.put(f"trakt_detalle:{cuenta}", {"cuando": time.strftime("%Y-%m-%d %H:%M"), "items": items})

    def vistos_cuentas(self):
        out = {}
        for c, t in self.trakts.items():
            d = self.ajustes.get(f"trakt_detalle:{c}") or {}
            out[c] = {"usuario": t.tabla.get("usuario"), "conectado": bool(t.token), "cuando": d.get("cuando"),
                      "items": d.get("items", [])}
        return out

    def cambio_trakt(self, c, t, horas):
        """¿Toca leerlo todo? Cada pasada se mira si ha cambiado algo en la cuenta (barato); si no, cada `horas`."""
        try:
            marca = t.actividad()
        except Exception:
            marca = None
        clave = "trakt_actividad" + ("" if c == "yo" else f":{c}")
        if marca and marca != self.ajustes.get(clave):
            self.ajustes.put(clave, marca)
            return True
        return time.time() - self.ajustes.get("trakt_mirado" + ("" if c == "yo" else f":{c}"), 0) >= horas * 3600

    def mirar_otras(self, horas=6):
        for c, t in self.trakts.items():
            if c == "yo" or not t.token or not self.cambio_trakt(c, t, horas):
                continue
            vistos = t.vistos()
            if vistos is not None:
                self.ajustes.put(f"trakt_mirado:{c}", time.time())
                self.detalle_trakt(c, vistos)
                self.apuntar(f"Trakt ({c}): {len(vistos)} vistas")

    def mirar_trakt(self, horas=6):
        """Saca de la bandeja y de la cola lo que Trakt dice que ya has visto; en series, sigue por donde vas."""
        self.mirar_otras(horas)
        if not self.trakt.token or not self.cambio_trakt("yo", self.trakt, horas):
            return
        vistos = self.trakt.vistos()
        if vistos is None:
            return
        self.ajustes.put("trakt_mirado", time.time())
        self.detalle_trakt("yo", vistos)
        self.ajustes.put("trakt_ids", sorted(vistos))
        for k, it in self.items.todo().items():
            v = vistos.get(k)
            if v and v.get("valorada") != it.get("nota_trakt"):
                it["nota_trakt"] = v.get("valorada")
                self.items.put(k, it)
            if not v or it["estado"] not in ("bandeja", "cola"):
                continue
            if it["tipo"] == "movie" or (v["completa"] and not it["caps"]):
                if it["tipo"] == "movie" and it.get("torrent") and it["estado"] == "cola":
                    continue                        # ya bajada a propósito: quizá quieres repetir
                self.dar_por_vista(it, "Trakt")
                self.apuntar(f"Trakt: ya vista {it['titulo']}")
            elif v.get("ultimo") and [v["ultimo"][0], v["ultimo"][1] + 1] > it["siguiente"]:
                it["siguiente"] = [v["ultimo"][0], v["ultimo"][1] + 1]
                self.apuntar(f"Trakt: {it['titulo']} sigue en {ep(*it['siguiente'])}")
            self.items.put(k, it)

    # -------------------------------------------------------------- series: capítulos y fechas
    def temporada(self, tid, s):
        """[{"e", "fecha"}] de una temporada (de TMDB, cacheado un día)."""
        c = self.ajustes.get(f"temp:{tid}:{s}")
        if c and c["dia"] == str(hoy()):
            return c["eps"]
        d = self.tmdb.get(f"/tv/{tid}/season/{s}") or {}
        eps = [{"e": e["episode_number"], "fecha": e.get("air_date")} for e in d.get("episodes", [])]
        self.ajustes.put(f"temp:{tid}:{s}", {"dia": str(hoy()), "eps": eps})
        return eps

    def serie(self, tid):
        c = self.ajustes.get(f"tv:{tid}")
        if c and c["dia"] == str(hoy()):
            return c["d"]
        d = self.tmdb.get(f"/tv/{tid}") or {}
        d = {"temporadas": [x["season_number"] for x in d.get("seasons", []) if x.get("season_number")],
             "estado": d.get("status"), "proximo": d.get("next_episode_to_air")}
        self.ajustes.put(f"tv:{tid}", {"dia": str(hoy()), "d": d})
        return d

    def al_dia(self, it):
        """Pone en el item lo que dice TMDB: próximo capítulo que se emite y si la serie ha terminado."""
        info = self.serie(it["tmdb"])
        p = info["proximo"]
        it["proximo"] = p and {"temporada": p["season_number"], "episodio": p["episode_number"], "fecha": p["air_date"]}
        it["terminada"] = info["estado"] in ("Ended", "Canceled")
        return info

    # -------------------------------------------------------------- descargar
    def disco(self, bytes_):
        """Carpeta de qBittorrent donde cabe (None = la de siempre) o RuntimeError si no cabe en ninguno."""
        hace_falta = bytes_ + RESERVA_GB * 2**30
        if shutil.disk_usage(DISCO1).free >= hace_falta:
            return None
        if PELIS2 and shutil.disk_usage(DISCO2).free >= hace_falta:
            return QBIT_DISCO2
        raise RuntimeError(f"no hay sitio para {bytes_ / 2**30:.0f} GB"
                           + ("" if PELIS2 else " (Pelis2 está desactivado: PELIS2_ACTIVO)"))

    def bajar(self, t):
        """Manda el torrent t (del tracker) a qBittorrent. Da {"tid", "hash", "nombre", "bytes", "fecha", "disco"}."""
        carpeta = self.disco(t["bytes"])
        datos, nombre = self.tracker.bajar_torrent(t["id"])
        h = infohash(datos)
        self.qbit.añadir(datos, nombre, carpeta)
        self.apuntar(f"descargando {nombre} ({t['bytes'] / 2**30:.1f} GB{', Pelis2' if carpeta else ''})")
        return {"tid": t["id"], "hash": h, "nombre": nombre, "bytes": t["bytes"], "fecha": time.strftime("%Y-%m-%d"),
                "disco": "Pelis2" if carpeta else "Pelis", "listo": False}

    def versiones(self, it):
        """Lo que hay en el tracker (cacheado 6 h)."""
        h = it.get("hdo") or {}
        if h.get("hora", 0) > time.time() - 6 * 3600:
            return h["versiones"]
        vs = self.tracker.por_tmdb(it["tmdb"], serie=it["tipo"] == "tv")
        it["hdo"] = {"hora": time.time(), "versiones": vs, "n": len(vs)}
        return vs

    def mirar_bandeja(self, max_=25):
        """¿Está en HD-Olimpo lo de la bandeja? (una vez al día cada uno; como mucho max_ por pasada)."""
        viejas = sorted((i for i in self.items.todo().values() if i["estado"] == "bandeja"
                         and (i.get("hdo") or {}).get("hora", 0) < time.time() - 86400),
                        key=lambda i: (i.get("hdo") or {}).get("hora", 0))[:max_]
        for it in viejas:
            try:
                self.versiones(it)
            except RuntimeError as e:
                self.apuntar(f"tracker: {e}")
                return
            self.items.put(f"{it['tipo']}:{it['tmdb']}", it)

    # -------------------------------------------------------------- elegir versión (tú, en la web o por Telegram)
    def pedir(self, it, que, candidatos, texto):
        """Deja la elección pendiente con todas las versiones que valen para `que` ("peli", "S01", "S01E03") y avisa
        por Telegram una vez. Si ya había una pendiente para lo mismo, solo pone al día las versiones."""
        ids = [t["id"] for t in ordenar(candidatos)]
        prev = it.get("eleccion") or {}
        if prev.get("que") == que:
            prev["ids"] = ids
            return
        it["eleccion"] = {"que": que, "ids": ids, "desde": time.strftime("%Y-%m-%d"), "texto": texto}
        self.apuntar(f"por elegir: {it['titulo']} {texto}")
        try:
            self.avisar_eleccion(it)
        except Exception as e:                         # sin Telegram se elige en la web
            self.apuntar(f"telegram: {e}")

    def avisar_eleccion(self, it):
        bot = self.telegram()
        if not bot:
            return
        el = it["eleccion"]
        porid = {t["id"]: t for t in self.versiones(it)}
        vs = [porid[i] for i in el["ids"] if i in porid]
        teclado = [[{"text": etiqueta(t), "callback_data": f"cola:e:{t['id']}"}] for t in vs[:TG_MAX]]
        de = f" · de {', '.join(it['recomendado_por'])}" if it.get("recomendado_por") else ""
        texto = (f"🍿 Elige versión\n{'📺' if it['tipo'] == 'tv' else '🎬'} {it['titulo']}"
                 f"{' (' + str(it['año']) + ')' if it.get('año') else ''} {el['texto']}{de}\n"
                 f"{len(vs)} versiones" + (f" (las {TG_MAX} primeras; todas en la web)" if len(vs) > TG_MAX else ""))
        r = requests.post(f"https://api.telegram.org/bot{bot[0]}/sendMessage", timeout=30, data={
            "chat_id": bot[1], "text": texto, "reply_markup": json.dumps({"inline_keyboard": teclado})})
        r.raise_for_status()

    def telegram(self):
        """(token, chat) del bot del orquestador: COLA_TG_TOKEN y COLA_TG_CHAT, o el .env cifrado con sops de
        COLA_TG_SOPS (TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID)."""
        if getattr(self, "_tg", None) is None:
            tok, chat = ENV("COLA_TG_TOKEN", ""), ENV("COLA_TG_CHAT", "")
            if not tok and ENV("COLA_TG_SOPS"):
                r = subprocess.run(["sops", "-d", "--output-type", "dotenv", os.path.expanduser(ENV("COLA_TG_SOPS"))],
                                   capture_output=True, text=True, timeout=30)
                d = dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l)
                tok, chat = d.get("TELEGRAM_BOT_TOKEN", ""), d.get("TELEGRAM_CHAT_ID", "")
            self._tg = (tok, chat) if tok and chat else False
        return self._tg or None

    def elegir(self, tid, clave=None):
        """Baja la versión tid (del tracker) para lo que esté pendiente de elegir, o para `clave` desde la web."""
        with self.cerrojo:
            todos = self.items.todo()
            k = clave or next((k for k, i in todos.items() if tid in ((i.get("eleccion") or {}).get("ids") or [])), None)
            it = todos.get(k) and self.items.get(k)
            if not it:
                raise KeyError(f"nadie espera la versión {tid}")
            t = next((t for t in self.versiones(it) if t["id"] == tid), None) or self.tracker.torrent(tid)
            tor = self.bajar(t)
            if it["tipo"] == "movie":
                it["torrent"] = tor
                self.marcar_nota(it, "cola", "descargada")
            else:
                q = que_trae(t["nombre"]) or ("temp", it["siguiente"][0])
                if q[0] == "ep":
                    for y in range(q[2], q[3] + 1):
                        it["caps"][ep(q[1], y)] = tor
                    it.setdefault("release", {})[str(q[1])] = firma(t)   # los siguientes de la temporada, solos
                else:
                    info = self.serie(it["tmdb"])
                    temps = [q[1]] if q[0] == "temp" else \
                        [x for x in info["temporadas"] if q[1] <= x <= (q[2] or max(info["temporadas"], default=0))]
                    for x in temps:
                        for e_ in self.temporada(it["tmdb"], x):
                            if e_["fecha"] and e_["fecha"] <= str(hoy()):
                                it["caps"].setdefault(ep(x, e_["e"]), tor)
            if it["estado"] == "bandeja":
                it["estado"] = "cola"
                it["prioridad"] = time.time()
            it["eleccion"] = None
            it["aviso"] = ""
            self.items.put(k, it)
            return {"clave": k, "titulo": it["titulo"], "nombre": tor["nombre"], "disco": tor["disco"]}

    def rellenar(self):
        """Pide elegir versión de lo siguiente de la cola hasta tener PELIS pelis (bajadas o por elegir) y las
        temporadas de las primeras SERIES series."""
        en_cola = sorted((i for i in self.items.todo().values() if i["estado"] == "cola"), key=lambda i: i["prioridad"])
        pelis = [i for i in en_cola if i["tipo"] == "movie"]
        ocupadas = sum(1 for i in pelis if i.get("torrent") or i.get("eleccion"))
        for it in pelis:
            if it.get("torrent") or it.get("eleccion") or ocupadas >= PELIS:
                continue
            try:
                vs = self.versiones(it)
                if vs:
                    self.pedir(it, "peli", vs, "")
                    ocupadas += 1
                    it["aviso"] = ""
                else:
                    it["aviso"] = "no está en HD-Olimpo"
            except RuntimeError as e:
                it["aviso"] = str(e)
            self.items.put(f"movie:{it['tmdb']}", it)
        for it in [i for i in en_cola if i["tipo"] == "tv"][:SERIES]:
            try:
                self.rellenar_serie(it)
            except RuntimeError as e:
                it["aviso"] = str(e)
            self.items.put(f"tv:{it['tmdb']}", it)

    def rellenar_serie(self, it):
        """La temporada por la que vas y, cuando has visto más de un tercio y quedan ADELANTO capítulos, la siguiente."""
        info = self.al_dia(it)
        s, e = it["siguiente"]
        if s not in info["temporadas"]:
            it["aviso"] = "serie terminada" if it["terminada"] else (
                f"{s}x01 sale el {it['proximo']['fecha']}" if it["proximo"] else "sin temporada nueva")
            return
        eps = self.temporada(it["tmdb"], s)
        avisos = [self.asegurar_temporada(it, s, eps)]
        quedan = sum(1 for x in eps if x["e"] >= e)
        if eps and quedan <= ADELANTO and (e - 1) >= len(eps) / 3 and s + 1 in info["temporadas"] \
                and not it.get("eleccion"):
            avisos.append(self.asegurar_temporada(it, s + 1, self.temporada(it["tmdb"], s + 1)))
        it["aviso"] = " · ".join(a for a in avisos if a)

    def asegurar_temporada(self, it, s, eps):
        """Que esté pedida la temporada s. Ya emitida: eliges entre los packs (de la temporada, de varias o de la
        serie). En emisión: eliges el primer capítulo suelto y los siguientes del mismo release bajan solos; si no
        aparece uno igual, vuelve a preguntar. Da un aviso o ""."""
        hoy_ = str(hoy())
        salidos = [x["e"] for x in eps if x["fecha"] and x["fecha"] <= hoy_]
        siguiente = next((x for x in eps if not x["fecha"] or x["fecha"] > hoy_), None)
        pendiente = f"{s}x{siguiente['e']:02d} sale el {siguiente['fecha']}" if siguiente and siguiente["fecha"] else ""
        if not salidos:
            return pendiente or f"temporada {s} sin fecha"
        faltan = [x for x in salidos if ep(s, x) not in it["caps"]]
        if not faltan or it.get("eleccion"):
            return pendiente
        # el día que sale un capítulo y el siguiente, el tracker se mira cada hora y no cada 6
        recien = {str(hoy() - dt.timedelta(days=d)) for d in (0, 1)}
        if it.get("hdo") and any(x["fecha"] in recien for x in eps) and time.time() - it["hdo"]["hora"] > 3600:
            it["hdo"]["hora"] = 0
        vs = self.versiones(it)
        info = self.serie(it["tmdb"])
        if len(salidos) == len(eps):                   # emitida entera
            packs = [t for t in vs if s in temporadas_de(t, info, it.get("terminada"))]
            if packs:
                self.pedir(it, f"S{s:02d}", packs, f"temporada {s}")
                return ""
        release = (it.get("release") or {}).get(str(s))
        for x in faltan:
            if ep(s, x) in it["caps"]:
                continue
            sueltos = [t for t in vs if (q := que_trae(t["nombre"])) and q[0] == "ep" and q[1] == s and q[2] <= x <= q[3]]
            igual = [t for t in sueltos if release and firma(t) == release]
            if igual:
                tor = self.bajar(max(igual, key=lambda t: t.get("semillas") or 0))
                q = que_trae(tor["nombre"])
                for y in range(q[2], q[3] + 1):
                    it["caps"].setdefault(ep(s, y), tor)
                continue
            if sueltos:
                self.pedir(it, ep(s, x), sueltos, f"{s}x{x:02d}")
                return ""
            return f"{s}x{x:02d} aún no está en HD-Olimpo" if len(salidos) < len(eps) else \
                f"temporada {s} aún no está en HD-Olimpo"
        return pendiente

    def comprobar_descargas(self):
        """Marca listo lo que qBittorrent ya ha terminado."""
        todos = self.items.todo()
        hashes = {t["hash"] for it in todos.values() for t in [it.get("torrent"), *it["caps"].values()]
                  if t and not t.get("listo")}
        if not hashes or not self.qbit.activo:
            return
        info = self.qbit.info(sorted(hashes))
        for k, it in todos.items():
            cambio = False
            for t in [it.get("torrent"), *it["caps"].values()]:
                if t and not t.get("listo") and (q := info.get(t["hash"])) and q.get("progress", 0) >= 1:
                    t["listo"], t["ruta"] = True, q.get("content_path")
                    cambio = True
            if cambio:
                self.items.put(k, it)

    # -------------------------------------------------------------- visto (rumbo-cine)
    def vistos_kodi(self, desde):
        """[(inicio, resumen, entera)] del calendario cine desde la fecha dada."""
        out = []
        carpeta = self.radicale / "cine"
        if not carpeta.is_dir():
            return out
        lim = desde.strftime("%Y%m%d")
        for p in carpeta.glob("cine-*.ics"):
            if p.name[5:13] < lim:
                continue
            t = p.read_text(encoding="utf-8", errors="replace").replace("\r\n ", "").replace("\n ", "")
            resumen = re.search(r"^SUMMARY:(.*)$", t, re.M)
            ini = re.search(r"^DTSTART[^:]*:(\d{8}T\d{6}Z?)", t, re.M)
            if not (resumen and ini):
                continue
            i = dt.datetime.strptime(ini[1][:15], "%Y%m%dT%H%M%S")
            if ini[1].endswith("Z"):
                i = i.replace(tzinfo=dt.timezone.utc).astimezone().replace(tzinfo=None)
            out.append((i, resumen[1].replace("\\,", ",").strip(), "Hasta el final" in t))
        return sorted(out)

    def casar(self, resumen):
        """(item, temporada, episodio) de lo que se vio, o (None, ...)."""
        candidatos = [i for i in self.items.todo().values() if i["estado"] in ("cola", "bandeja")]
        if m := RE_SERIE_KODI.match(resumen):
            nombre, s, e = m[1], int(m[2]), int(m[3])
            tipo = "tv"
        elif m := RE_PELI_KODI.match(resumen):
            nombre, s, e, tipo = m[1], None, None, "movie"
        else:
            return None, None, None
        mejor_i = max((i for i in candidatos if i["tipo"] == tipo),
                      key=lambda i: max(parecido(nombre, i["titulo"]), parecido(nombre, i.get("titulo_original") or "")),
                      default=None)
        if mejor_i and max(parecido(nombre, mejor_i["titulo"]),
                           parecido(nombre, mejor_i.get("titulo_original") or "")) >= 0.85:
            return mejor_i, s, e
        return None, s, e

    def apuntar_vistos(self, sesiones):
        hecho = set(self.ajustes.get("vistos_hechos", []))
        for ini, resumen, entera in sesiones:
            marca = f"{ini:%Y%m%d%H%M}|{resumen}"
            if marca in hecho or not entera:
                continue
            hecho.add(marca)
            it, s, e = self.casar(resumen)
            if not it:
                continue
            k = f"{it['tipo']}:{it['tmdb']}"
            if it["tipo"] == "movie":
                self.dar_por_vista(it)
                self.apuntar(f"vista: {it['titulo']}")
            elif [s, e + 1] > it["siguiente"]:
                it["siguiente"] = [s, e + 1]
                self.apuntar(f"vista: {it['titulo']} {s}x{e:02d}")
            self.items.put(k, it)
        self.ajustes.put("vistos_hechos", sorted(hecho)[-3000:])

    # -------------------------------------------------------------- comida y cena
    def hueco(self, dia, comida):
        h, m = map(int, COMIDAS[comida].split(":"))
        return dt.datetime.combine(dia, dt.time(h, m))

    def disponibles(self):
        """Lo que se puede proponer: pelis bajadas y, por serie, sus capítulos bajados en orden."""
        en_cola = sorted((i for i in self.items.todo().values() if i["estado"] == "cola"), key=lambda i: i["prioridad"])
        pelis = [i for i in en_cola if i["tipo"] == "movie" and (i.get("torrent") or {}).get("listo")]
        series = []
        for it in en_cola:
            if it["tipo"] != "tv":
                continue
            s, e = it["siguiente"]
            caps = []
            while (t := it["caps"].get(ep(s, e))) and t.get("listo"):
                caps.append((s, e))
                e += 1
                if not it["caps"].get(ep(s, e)) and it["caps"].get(ep(s + 1, 1)):
                    s, e = s + 1, 1
            if caps:
                series.append((it, caps))
        return pelis, series

    def proponer(self):
        """Repasa lo pasado (visto, otra cosa o nada) y rehace los huecos futuros que no estén fijados."""
        pasado_lim = ahora() - dt.timedelta(hours=4)
        sesiones = self.vistos_kodi(hoy() - dt.timedelta(days=15))
        plan = self.plan.todo()
        for k, h in list(plan.items()):
            dia, comida = k.split("/")
            ini = self.hueco(dt.date.fromisoformat(dia), comida)
            if h["estado"] != "propuesto" or ini > ahora():
                continue
            ventana = [s for s in sesiones if ini - dt.timedelta(minutes=90) <= s[0] <= ini + dt.timedelta(hours=3)]
            if ventana:
                propio = h.get("clave") and any(self.casar(s[1])[0] and
                                                 f"{self.casar(s[1])[0]['tipo']}:{self.casar(s[1])[0]['tmdb']}" == h["clave"]
                                                 for s in ventana)
                h = h | {"estado": "visto" if propio else "otro", "real": [s[1] for s in ventana]}
            elif ini < pasado_lim:
                h = h | {"estado": "no"}
            else:
                continue
            self.plan.put(k, h)
        # futuro
        pelis, series = self.disponibles()
        usados_p, punteros = set(), {id(it): 0 for it, _ in series}
        for k, h in plan.items():                 # lo fijado a mano ya gasta su peli o capítulo
            if h.get("fijado") and h["estado"] == "propuesto":
                usados_p.add(h.get("clave"))
        turno = 0
        for d in range(DIAS_VISTA):
            dia = hoy() + dt.timedelta(days=d)
            for comida in COMIDAS:
                k = f"{dia}/{comida}"
                h = self.plan.get(k)
                if self.hueco(dia, comida) + dt.timedelta(hours=1) < ahora() or (h and (h.get("fijado") or h["estado"] != "propuesto")):
                    continue
                nuevo = None
                if comida == "cena" and dia.weekday() in DIAS_PELI:
                    p = next((p for p in pelis if f"movie:{p['tmdb']}" not in usados_p), None)
                    if p:
                        usados_p.add(f"movie:{p['tmdb']}")
                        nuevo = {"clave": f"movie:{p['tmdb']}", "titulo": p["titulo"], "cap": None}
                if not nuevo and series:
                    for _ in range(len(series)):
                        it, caps = series[turno % len(series)]
                        turno += 1
                        if punteros[id(it)] < len(caps):
                            s, e = caps[punteros[id(it)]]
                            punteros[id(it)] += 1
                            nuevo = {"clave": f"tv:{it['tmdb']}", "titulo": it["titulo"], "cap": [s, e]}
                            break
                if not nuevo and pelis:
                    p = next((p for p in pelis if f"movie:{p['tmdb']}" not in usados_p), None)
                    if p:
                        usados_p.add(f"movie:{p['tmdb']}")
                        nuevo = {"clave": f"movie:{p['tmdb']}", "titulo": p["titulo"], "cap": None}
                self.plan.put(k, (nuevo or {"clave": None, "titulo": None, "cap": None})
                              | {"estado": "propuesto", "fijado": False})
        # lo muy viejo fuera
        for k in list(self.plan.todo()):
            if k[:10] < str(hoy() - dt.timedelta(days=60)):
                self.plan.quitar(k)

    def fijar(self, k, clave, cap=None):
        dia, comida = k.split("/")
        dt.date.fromisoformat(dia)
        if comida not in COMIDAS:
            raise ValueError(comida)
        if clave:
            it = self.items.get(clave)
            if not it:
                raise KeyError(clave)
            h = {"clave": clave, "titulo": it["titulo"], "cap": cap, "estado": "propuesto", "fijado": True}
        elif clave is None and cap == "auto":
            h = {"clave": None, "titulo": None, "cap": None, "estado": "propuesto", "fijado": False}
        else:
            h = {"clave": None, "titulo": None, "cap": None, "estado": "propuesto", "fijado": True}   # nada ese día
        self.plan.put(k, h)
        self.proponer()
        self.escribir_calendario()
        return h

    def texto_hueco(self, h):
        if not h.get("titulo"):
            return None
        return h["titulo"] + (f" {h['cap'][0]}x{h['cap'][1]:02d}" if h.get("cap") else "")

    def escribir_calendario(self):
        rl = self._radicale_local()
        if not rl:
            return
        poner, quedan = {}, set()
        for k, h in self.plan.todo().items():
            dia, comida = k.split("/")
            texto = self.texto_hueco(h)
            if h["estado"] in ("visto", "otro"):
                titulo = ("✔ " + texto) if h["estado"] == "visto" else ("↺ " + " · ".join(h.get("real") or []))
            elif h["estado"] == "no":
                titulo = f"✗ {texto}" if texto else None
            else:
                titulo = f"{'📌 ' if h.get('fijado') else ''}{texto}" if texto else None
            if not titulo:
                continue
            ini = self.hueco(dt.date.fromisoformat(dia), comida)
            uid = f"cola-{dia.replace('-', '')}-{comida}"
            quedan.add(uid)
            desc = {"visto": "Visto lo propuesto", "otro": f"Propuesto: {texto or 'nada'}",
                    "no": "No se vio: vuelve a salir otro día"}.get(h["estado"], "Propuesta de la cola de películas")
            poner[uid] = ics(uid, f"{'🍽' if comida == 'comida' else '🌙'} {titulo}", ini,
                             ini + dt.timedelta(minutes=45 if not (h.get("clave") or "").startswith("movie") else 120), desc)
        antes = set(self.ajustes.get("cal_uids", []))
        previo = self.ajustes.get("cal_ics", {})
        cambian = {u: v for u, v in poner.items() if previo.get(u) != hashlib.sha1(v.encode()).hexdigest()}
        borrar = sorted(antes - quedan)
        if cambian or borrar:
            rl.escribir(CAL, cambian, borrar)
        self.ajustes.put("cal_uids", sorted(quedan))
        self.ajustes.put("cal_ics", {u: hashlib.sha1(v.encode()).hexdigest() for u, v in poner.items()})

    def _radicale_local(self):
        """El escritor de Radicale de rumbo (mismo cerrojo y usuario del contenedor), con este calendario."""
        if getattr(self, "_rl", None) is None:
            ruta = Path(os.path.expanduser(ENV("COLA_RUMBO", "~/gits/pollo/rumbo"))) / "radicale_local.py"
            if not ruta.exists():
                self.apuntar(f"sin {ruta}: no se escribe en Radicale")
                self._rl = False
                return None
            spec = importlib.util.spec_from_file_location("radicale_local_rumbo", ruta)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.CALENDARIOS[CAL] = CAL_PROPS
            self._rl = mod
        return self._rl or None

    # -------------------------------------------------------------- pasada
    def pasada(self):
        with self.cerrojo:
            try:
                self.leer_bandeja()
                try:
                    self.mirar_trakt()
                except Exception as e:
                    self.apuntar(f"Trakt: {type(e).__name__}: {e}")
                self.apuntar_vistos(self.vistos_kodi(hoy() - dt.timedelta(days=15)))
                self.comprobar_descargas()
                if self.tracker.activo:
                    self.rellenar()
                    self.mirar_bandeja()
                self.comprobar_descargas()
                self.proponer()
                self.escribir_calendario()
                self.estado["error"] = ""
            except Exception as e:                     # que una pasada mala no pare el hilo
                traceback.print_exc()
                self.estado["error"] = f"{type(e).__name__}: {e}"
            self.estado["ultima"] = time.strftime("%Y-%m-%d %H:%M")

    def bucle(self, minutos=30):
        while True:
            self.pasada()
            time.sleep(minutos * 60)

    # -------------------------------------------------------------- para la web y Kodi
    def vista(self):
        canal = self.en_canal()
        items = []
        for k, it in self.items.todo().items():
            x = {kk: v for kk, v in it.items() if kk not in ("hdo",)} | {"clave": k}
            x["en_hdo"] = (it.get("hdo") or {}).get("n")
            x["en_canal"] = canal.get(k)
            x["caps_listos"] = sorted(c for c, t in it["caps"].items() if t.get("listo"))
            x["caps_bajando"] = sorted(c for c, t in it["caps"].items() if not t.get("listo"))
            if it.get("eleccion"):
                porid = {t["id"]: t for t in (it.get("hdo") or {}).get("versiones", [])}
                x["eleccion"] = it["eleccion"] | {"versiones": [self.ficha_version(porid[i]) for i in it["eleccion"]["ids"]
                                                                if i in porid]}
            items.append(x)
        plan = [{"hueco": k} | h for k, h in sorted(self.plan.todo().items())]
        return {"items": items, "plan": plan, "estado": self.estado, "trakt": self.trakt.estado(),
                "trakt_otras": {c: t.estado() for c, t in self.trakts.items() if c != "yo"},
                "disco": {n: round(shutil.disk_usage(p).free / 2**30) for n, p in (("Pelis", DISCO1), ("Pelis2", DISCO2))
                          if os.path.isdir(p)},
                "ajustes": {"pelis": PELIS, "series": SERIES, "adelanto": ADELANTO, "pelis2": PELIS2,
                            "comidas": COMIDAS, "dias_peli": sorted(DIAS_PELI)}}

    def ficha_version(self, t):
        return {k: t.get(k) for k in ("id", "nombre", "bytes", "resolucion", "tipo", "semillas", "fecha", "freeleech")} \
            | {"etiqueta": etiqueta(t), "enlace": self.tracker.enlace(t["id"])}

    def todas_versiones(self, k):
        """Todas las versiones del tracker de un título (para elegir desde la web cuando quieras)."""
        it = self.items.get(k)
        if not it:
            raise KeyError(k)
        vs = ordenar(self.versiones(it))
        self.items.put(k, it)
        return [self.ficha_version(t) for t in vs]

    def hoy_toca(self):
        """La propuesta de hoy y lo demás que hay bajado (para Kodi y Home Assistant)."""
        pelis, series = self.disponibles()
        huecos = {c: self.plan.get(f"{hoy()}/{c}") for c in COMIDAS}
        return {"fecha": str(hoy()), "huecos": {c: (h | {"texto": self.texto_hueco(h)}) if h else None
                                               for c, h in huecos.items()},
                "pelis": [{"clave": f"movie:{p['tmdb']}", "titulo": p["titulo"], "ruta": p["torrent"].get("ruta"),
                           "portada": p.get("portada")} for p in pelis],
                "series": [{"clave": f"tv:{it['tmdb']}", "titulo": it["titulo"], "portada": it.get("portada"),
                            "capitulos": [{"temporada": s, "episodio": e, "ruta": it["caps"][ep(s, e)].get("ruta")}
                                          for s, e in caps]} for it, caps in series]}


def ics(uid, titulo, ini, fin, desc):
    def f(x):                                  # hora local → UTC (sin VTIMEZONE)
        return x.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    def esc(s):
        return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    return "\r\n".join([
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//pollo//peliculas-cola//ES", "BEGIN:VEVENT",
        f"UID:{uid}", f"DTSTAMP:{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%SZ}",
        f"DTSTART:{f(ini)}", f"DTEND:{f(fin)}",
        f"SUMMARY:{esc(titulo)}", f"DESCRIPTION:{esc(desc)}", "TRANSP:TRANSPARENT",
        "END:VEVENT", "END:VCALENDAR", ""])
