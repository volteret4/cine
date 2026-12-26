"""Catálogo de vídeos en los tres servidores (pepecono, juegos, doctrina).

Lógica pura, sin E/S: el orquestador lista los ficheros (find local o por ssh), se los
pasa a Inventario y usa lo que devuelve para /status (páginas por servidor) y /catalogo
(botones paginados por título y ficha con calidad, carátula y argumento).

Cada fichero de vídeo es una Entrada. Las entradas se agrupan en Títulos por una clave
normalizada del nombre (sin etiquetas [..], sin calidad, sin SxxEyy, sin « [convertido]»),
así que el original, su convertido y la copia de doctrina caen en el mismo título.
"""
from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass, field

VIDEO_EXTS = ("mkv", "mp4", "avi", "m4v", "mov", "ts", "m2ts", "wmv", "mpg", "mpeg", "webm", "iso")

SERVIDORES = ("pepecono", "juegos", "doctrina")
ICONO_SERVIDOR = {"pepecono": "🗄️", "juegos": "🖥️", "doctrina": "🏠"}
ICONO_QBIT, ICONO_CONV, ICONO_DUP = "🧲", "🔄", "👯"
TIPOS = ("pelicula", "serie", "documental")
TIPO_DIR = {"pelicula": "pelis", "serie": "series", "documental": "documentales"}
DIR_TIPO = {v: k for k, v in TIPO_DIR.items()}
ICONO_TIPO = {"pelicula": "🎬", "serie": "📺", "documental": "📽️"}
NOMBRE_TIPO = {"pelicula": "Pelis", "serie": "Series", "documental": "Docs"}
ENANOS = "Enanos"

LEYENDA = (f"{ICONO_SERVIDOR['pepecono']} pepecono  {ICONO_SERVIDOR['juegos']} juegos  "
           f"{ICONO_SERVIDOR['doctrina']} doctrina  {ICONO_CONV} original + convertido  "
           f"{ICONO_DUP} repetido en el mismo sitio  {ICONO_QBIT} sigue en qBittorrent\n"
           "<b>Negrita</b>: tiene copias o duplicados.")

# Lo que hay a partir de aquí en un nombre es calidad/fuente, no título.
_TECNICO = re.compile(
    r"\b(2160p\d*|1080[pi]\d*|720p\d*|576p|480p|4k|uhd|hdo|hdolimpo|hd-olimpo|repack|proper|bdremux|bdrip|brrip|bluray|blu-ray|web-?dl|webrip|hdtv|"
    r"dvdrip|x264|x265|h\.?264|h\.?265|hevc|avc|remux|fullbd|bd50|bd25|bd50-\S*|hdr10\+?|dv)\b", re.I)
_EPISODIO = re.compile(r"\b(S(\d{1,2})(?:E(\d{1,3}))?(?:-?E\d{1,3})*|(\d{1,2})x(\d{2,3})|temporada\s*\d+)\b", re.I)
_ETIQUETA = re.compile(r"\[[^\]]*\]|\{[^}]*\}")
_VERSION = re.compile(r"\[(convertido|1080p)\]", re.I)
_ANIO = re.compile(r"\((19\d\d|20\d\d)\)")


def sin_ext(nombre: str) -> str:
    base, punto, ext = nombre.rpartition(".")
    return base if punto and ext.lower() in VIDEO_EXTS else nombre


def _limpio(nombre: str) -> str:
    """Nombre sin extensión, sin etiquetas [..] y cortado donde empieza la calidad."""
    s = _ETIQUETA.sub(" ", sin_ext(nombre))
    if " " not in s.strip() and "." in s:  # Nombre.Con.Puntos.2019.1080p
        s = s.replace(".", " ")
    s = s.replace("_", " ")
    m = _TECNICO.search(s)
    if m and m.start() > 0:
        s = s[: m.start()]
    s = re.sub(r"\(\s*\)", " ", s)
    if s.count("(") > s.count(")"):  # «Daft Punk - Alive 2007 (2160p60 …» cortado a medias
        s = s[: s.rfind("(")]
    return re.sub(r"\s+", " ", s).strip(" -–·.,(")


def episodio(nombre: str) -> str:
    """«S03E01», «S01» (pack de temporada) o «»."""
    m = _EPISODIO.search(_ETIQUETA.sub(" ", nombre))
    if not m:
        return ""
    if m.group(2):
        return f"S{int(m.group(2)):02d}" + (f"E{int(m.group(3)):02d}" if m.group(3) else "")
    if m.group(4):
        return f"S{int(m.group(4)):02d}E{int(m.group(5)):02d}"
    return "S" + re.sub(r"\D", "", m.group(1)).zfill(2)


def titulo_visible(nombre: str) -> str:
    s = _limpio(nombre)
    m = _EPISODIO.search(s)
    if m and m.start() > 0:
        s = s[: m.start()]
    return re.sub(r"\s+", " ", s).strip(" -–·.,(") or sin_ext(nombre)


def clave(nombre: str, tipo: str = "") -> str:
    """Clave para agrupar copias. En series sin el año: los episodios sueltos no suelen llevarlo."""
    s = titulo_visible(nombre)
    if tipo == "serie":
        s = re.sub(r"\((19|20)\d\d(-(19|20)?\d\d)?\)", " ", s)
    s = unicodedata.normalize("NFKD", s.lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return re.sub(r"^(the|el|la|los|las) ", "", s)


def anio(nombre: str) -> str:
    m = _ANIO.search(nombre)
    return m.group(1) if m else ""


def version(nombre: str) -> str:
    m = _VERSION.search(nombre)
    return m.group(1).lower() if m else "orig"


def calidad(nombre: str, ancho: int = 0) -> str:
    """«4K HEVC DV», «1080p AVC», «BD»… a partir del nombre (o del ancho si se sabe)."""
    n = nombre.lower()
    if ancho:
        res = "4K" if ancho > 2000 else "1080p" if ancho > 1300 else "720p" if ancho > 1000 else "SD"
    elif re.search(r"2160p|\b4k\b|\buhd\b", n):
        res = "4K"
    elif "[1080p]" in n or re.search(r"1080[pi]", n):
        res = "1080p"
    elif "720p" in n:
        res = "720p"
    elif re.search(r"fullbd|bd50|bd25|\.iso$", n):
        res = "BD"
    elif re.search(r"480p|576p|dvd", n):
        res = "SD"
    else:
        res = ""
    codec = ("HEVC" if re.search(r"hevc|x265|h\.?265", n) else "AVC" if re.search(r"\bavc\b|x264|h\.?264", n)
             else "AV1" if re.search(r"\bav1\b", n) else "")
    hdr = ("DV" if re.search(r"\bdv\b|dolby.?vision", n) else
           "HDR10+" if "hdr10+" in n else "HDR" if "hdr" in n else "")
    return " ".join(p for p in (res, codec, hdr) if p)


def fmt_size(n: float | None) -> str:
    if not n:
        return ""
    for unidad in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unidad == "TB":
            return (f"{n:.0f} {unidad}" if unidad in ("B", "KB", "MB") else f"{n:.1f} {unidad}").replace(".", ",")
        n /= 1024
    return ""


def esc(s: str) -> str:
    return html.escape(s, quote=False)


def recorta(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def recorta_medio(s: str, n: int) -> str:
    """Corta por el medio: el final del nombre ([convertido], extensión) también distingue."""
    return s if len(s) <= n else s[: n * 2 // 3 - 1] + "…" + s[-(n - n * 2 // 3):]


@dataclass
class Entrada:
    servidor: str
    ruta: str            # completa, en su servidor
    item: str            # primer nivel bajo la carpeta del tipo (fichero o carpeta)
    fichero: str         # nombre del fichero de vídeo
    tamano: int
    tipo: str
    enanos: bool = False
    zona: str = ""       # en juegos: incoming_gpu, transcoded…

    @property
    def version(self) -> str:
        return version(self.item) if version(self.item) != "orig" else version(self.fichero)

    @property
    def episodio(self) -> str:
        return episodio(self.fichero) or episodio(self.item)

    @property
    def calidad(self) -> str:
        return calidad(self.item + " " + self.fichero)


@dataclass
class Titulo:
    clave: str
    tipo: str
    nombre: str
    anio: str = ""
    enanos: bool = False
    entradas: list[Entrada] = field(default_factory=list)
    qbit: bool = False

    def en(self, servidor: str) -> list[Entrada]:
        return [e for e in self.entradas if e.servidor == servidor]

    @property
    def servidores(self) -> list[str]:
        return [s for s in SERVIDORES if self.en(s)]

    def convertido(self, servidor: str) -> bool:
        versiones = {e.version for e in self.en(servidor)}
        return "orig" in versiones and len(versiones) > 1

    def duplicado(self, servidor: str) -> bool:
        """Dos «items» distintos con el mismo episodio y versión (p. ej. en Enanos y en adultos)."""
        vistos: dict[tuple, str] = {}
        for e in self.en(servidor):
            k = (e.episodio, e.version)
            if vistos.setdefault(k, e.item) != e.item:
                return True
        return False

    def iconos(self, servidor: str | None = None) -> str:
        """Dónde más está. Con servidor, sin su propio icono."""
        i = [ICONO_SERVIDOR[s] for s in self.servidores if s != servidor]
        sitios = [servidor] if servidor else self.servidores
        if any(self.convertido(s) for s in sitios):
            i.append(ICONO_CONV)
        if any(self.duplicado(s) for s in sitios):
            i.append(ICONO_DUP)
        if self.qbit:
            i.append(ICONO_QBIT)
        return "".join(i)

    def resaltado(self, servidor: str | None = None) -> bool:
        """Negrita: está en más de un servidor, o hay original y convertido, o repetido.
        Seguir en qBittorrent no cuenta: el torrent comparte el mismo fichero de pepecono."""
        sitios = [servidor] if servidor else self.servidores
        return len(self.servidores) > 1 or any(self.convertido(s) or self.duplicado(s) for s in sitios)

    def calidades(self, servidor: str | None = None) -> str:
        ents = self.en(servidor) if servidor else self.entradas
        vistas: list[str] = []
        for e in ents:
            c = e.calidad.split(" ")[0] if e.calidad else ""
            if c and c not in vistas:
                vistas.append(c)
        return "/".join(vistas)

    def tamano(self, servidor: str | None = None) -> int:
        return sum(e.tamano for e in (self.en(servidor) if servidor else self.entradas))

    @property
    def etiqueta(self) -> str:
        return f"{self.nombre} ({self.anio})" if self.anio and self.anio not in self.nombre else self.nombre


def tipo_por_nombre(nombre: str) -> str:
    return "serie" if episodio(nombre) else "pelicula"


def parse_linea_biblioteca(servidor: str, base: str, linea: str) -> Entrada | None:
    """«<bytes>\\t<ruta relativa a base>» de pepecono o doctrina (pelis/…, Enanos/series/…)."""
    tam, _, rel = linea.partition("\t")
    partes = rel.strip("/").split("/")
    enanos = partes[0] == ENANOS
    if enanos:
        partes = partes[1:]
    if len(partes) < 2 or partes[0] not in DIR_TIPO or not tam.isdigit():
        return None
    return Entrada(servidor, f"{base.rstrip('/')}/{rel}", partes[1], partes[-1], int(tam), DIR_TIPO[partes[0]], enanos)


def parse_linea_proxmox(base: str, linea: str, jobs: dict[str, tuple[str | None, str | None]]) -> Entrada | None:
    """En juegos no hay carpetas por tipo: zona/<item>. El tipo sale de la cola (jobs) si está."""
    tam, _, rel = linea.partition("\t")
    partes = rel.strip("/").split("/")
    if len(partes) < 2 or not tam.isdigit() or any(p.startswith("tdarr-workDir") for p in partes):
        return None
    item = partes[1]
    edad, tipo = jobs.get(item) or jobs.get(sin_ext(item)) or (None, None)
    return Entrada("juegos", f"{base.rstrip('/')}/{rel}", item, partes[-1], int(tam),
                   tipo or tipo_por_nombre(item), edad == "enanos", partes[0])


class Inventario:
    def __init__(self, entradas: list[Entrada], torrents: list[str] = (), errores: dict[str, str] | None = None,
                 meta: dict | None = None):
        self.errores = errores or {}          # servidor -> «no responde»…
        self.meta = meta or {}                # clave -> datos de Kodi (título, año, argumento, carátula)
        por_clave: dict[tuple[str, str], Titulo] = {}
        for e in entradas:
            k = clave(e.item, e.tipo)
            # una peli y una serie pueden llamarse igual: el tipo también es parte de la clave
            t = por_clave.get((e.tipo, k))
            if t is None:
                t = por_clave[(e.tipo, k)] = Titulo(k, e.tipo, titulo_visible(e.item), anio(e.item))
            t.entradas.append(e)
            t.enanos = t.enanos or e.enanos
            t.anio = t.anio or anio(e.item)
        claves_qbit = {clave(n, tipo_por_nombre(n)) for n in torrents} | {clave(n) for n in torrents}
        for t in por_clave.values():
            t.qbit = t.clave in claves_qbit
            t.entradas.sort(key=lambda e: (SERVIDORES.index(e.servidor), e.item, e.fichero))
        self.titulos = sorted(por_clave.values(), key=lambda t: (t.clave, t.tipo))

    def filtra(self, servidor: str | None = None, tipo: str | None = None) -> list[int]:
        """Índices (estables dentro de este inventario) de los títulos que cumplen el filtro."""
        return [i for i, t in enumerate(self.titulos)
                if (servidor in (None, "todos") or t.en(servidor)) and (tipo is None or t.tipo == tipo)]

    # --- /status: una página (o varias si no cabe) por servidor ---

    def paginas_servidor(self, servidor: str, limite: int = 3600) -> list[str]:
        cab = f"{ICONO_SERVIDOR[servidor]} <b>{servidor}</b>"
        if servidor in self.errores:
            return [f"{cab}\n\n⚠️ {esc(self.errores[servidor])}"]
        bloques: list[str] = []
        total = 0
        for tipo in TIPOS:
            idx = self.filtra(servidor, tipo)
            if not idx:
                continue
            tam = sum(self.titulos[i].tamano(servidor) for i in idx)
            total += tam
            lineas = [f"{ICONO_TIPO[tipo]} <b>{NOMBRE_TIPO[tipo]}</b>: {len(idx)} ({fmt_size(tam)})"]
            for i in idx:
                lineas.append(self.linea(self.titulos[i], servidor))
            bloques.append("\n".join(lineas))
        if not bloques:
            return [f"{cab}\n\n(vacío)"]
        cab += f" · {fmt_size(total)}"
        # trocear por líneas para no pasar del límite de Telegram (4096)
        paginas, actual = [], cab
        for bloque in bloques:
            for n, linea in enumerate(bloque.split("\n")):
                sep = "\n\n" if n == 0 else "\n"
                if len(actual) + len(sep) + len(linea) > limite:
                    paginas.append(actual)
                    actual = f"{cab} (sigue)"
                    sep = "\n\n"
                actual += sep + linea
        paginas.append(actual)
        return paginas

    def linea(self, t: Titulo, servidor: str) -> str:
        nombre = esc(recorta(t.etiqueta, 60))
        if t.resaltado(servidor):
            nombre = f"<b>{nombre}</b>"
        extra = []
        ents = t.en(servidor)
        if t.tipo == "serie":
            n = len({e.episodio or e.fichero for e in ents if e.version == "orig"}) or len(ents)
            extra.append(f"{n} ep.")
        elif len({e.item for e in ents}) > 1:
            extra.append(" + ".join(sorted({e.version for e in ents}, key=lambda v: v != "orig"))
                         if t.convertido(servidor) else f"{len({e.item for e in ents})} copias")
        if t.calidades(servidor):
            extra.append(t.calidades(servidor))
        extra.append(fmt_size(t.tamano(servidor)))
        zonas = sorted({e.zona for e in t.en(servidor) if e.zona})
        if zonas:
            extra.append(", ".join(zonas))
        iconos = t.iconos(servidor)
        return (f"  • {'👶 ' if t.enanos else ''}{nombre} <i>({esc(' · '.join(x for x in extra if x))})</i>"
                + (f" {iconos}" if iconos else ""))

    # --- /catalogo: ficha de un título ---

    def ficha(self, i: int) -> tuple[str, str, str]:
        """(cabecera+ficheros en HTML, argumento en texto plano, URL de la carátula o «»)."""
        t = self.titulos[i]
        m = self.meta.get((t.tipo, t.clave)) or self.meta.get(("*", t.clave)) or {}
        titulo = m.get("titulo") or t.nombre
        a = m.get("anio") or t.anio
        cab = [f"{ICONO_TIPO[t.tipo]} <b>{esc(titulo)}</b>" + (f" ({a})" if a and a not in titulo else "")]
        sub = [NOMBRE_TIPO[t.tipo].rstrip("s") if t.tipo != "serie" else "Serie"]
        if t.enanos:
            sub.append("👶 Enanos")
        if t.qbit:
            sub.append(f"{ICONO_QBIT} en qBittorrent")
        cab.append(" · ".join(sub))
        for s in t.servidores:
            ents = t.en(s)
            cab.append(f"\n{ICONO_SERVIDOR[s]} <b>{s}</b> ({fmt_size(t.tamano(s))})"
                       + (f" {ICONO_CONV}" if t.convertido(s) else "") + (f" {ICONO_DUP}" if t.duplicado(s) else ""))
            por_item: dict[str, list[Entrada]] = {}
            for e in ents:
                por_item.setdefault(e.item, []).append(e)
            items = list(por_item.items())
            for item, es in items[:6]:
                q = calidad(item + " " + es[0].fichero, (m.get("anchos") or {}).get(es[0].ruta, 0)) or "?"
                info = [q, fmt_size(sum(e.tamano for e in es))]
                if len(es) > 1:
                    info.append(f"{len(es)} ficheros")
                if es[0].version != "orig":
                    info.append(es[0].version)
                if es[0].zona:
                    info.append(es[0].zona)
                if es[0].enanos:
                    info.append("Enanos")
                cab.append(f"  • <b>{esc(' · '.join(info))}</b>\n    <code>{esc(recorta_medio(item, 70))}</code>")
            if len(items) > 6:
                cab.append(f"  … y {len(items) - 6} más")
        return "\n".join(cab), m.get("argumento", ""), m.get("caratula", "")


def ficha_completa(cabecera: str, argumento: str, limite: int) -> str | None:
    """Cabecera + argumento sin pasar del límite (1024 en pies de foto, 4096 en mensajes).
    El argumento se recorta; si ni la cabecera cabe, None (no se corta HTML a medias)."""
    if len(cabecera) > limite:
        return None
    if not argumento:
        return cabecera
    n = limite - len(cabecera) - 12
    while n >= 80:
        texto = f"{cabecera}\n\n<i>{esc(recorta(argumento, n))}</i>"
        if len(texto) <= limite:
            return texto
        n -= 20
    return cabecera
