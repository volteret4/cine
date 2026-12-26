"""Del pie de una foto (o de un vídeo) saca título, año, calidad y si es una serie.

El título va normalmente al principio, antes de corchetes y demás que indican la calidad:
  «El Padrino (1972) [BDRip 1080p][Castellano]»   -> El Padrino, 1972, [BDRip 1080p, Castellano]
  «Dune.Part.Two.2024.2160p.WEB-DL.x265»          -> Dune Part Two, 2024, [2160p, WEB-DL, x265]
  «🎬 Título: Alien | 4K HDR»                      -> Alien, [4K HDR]
  «The Bear - Temporada 2 [720p]»                  -> The Bear, serie, temporada 2
"""
import re

AÑO = re.compile(r"(?<!\d)(19[0-9]{2}|20[0-9]{2})(?!\d)")
# Lo que marca el final del título en los nombres «de escena» (palabras separadas por puntos)
CALIDAD = re.compile(
    r"\b(2160p|1080p|1080i|720p|576p|480p|4k|uhd|hdr10?\+?|hdr|dv|dolby\s*vision|sdr|bluray|blu-ray|bdrip|brrip|bdremux|"
    r"remux|web-?dl|web-?rip|webrip|hdtv|hdrip|dvdrip|dvd|dvd5|dvd9|dvdscr|microhd|m1080p|hd|fullhd|full\s*hd|"
    r"x264|x265|h\.?264|h\.?265|hevc|avc|xvid|divx|aac|ac3|dts(?:-hd)?|truehd|atmos|e-?ac3|ddp?5\.?1|5\.1|7\.1|"
    r"castellano|español|espanol|latino|spanish|vose|vos|v\.o\.s\.?e?|dual|multi|subs?|subtitulad[ao]s?|"
    r"extended|extendida|unrated|remastered|remasterizad[ao]|imax|proper|repack|10bit|8bit|sdr)\b", re.I)
SERIE = re.compile(r"\b(temporadas?|season|capítulos?|capitulos?|episodios?|episodes?|miniserie|serie|"
                   r"s\d{1,2}\s*e\d{1,3}|s\d{1,2}|t\d{1,2}|\d{1,2}x\d{2})\b", re.I)
TEMPORADA = re.compile(r"\b(?:temporada|season)\s*0*(\d{1,2})\b|\b[st]0*(\d{1,2})(?=e\d|\b)|\b(\d{1,2})x\d{2}\b", re.I)
DOCUMENTAL = re.compile(r"\bdocumental(es)?\b|\bdocumentary\b|\bdocuserie\b", re.I)
ROTULO_TITULO = re.compile(r"^(t[ií]tulo|title|pel[ií]cula|nombre|serie)\s*(original)?\s*:\s*", re.I)
ROTULO = re.compile(r"^[\w ]{2,25}:\s*")
EMOJI_INICIO = re.compile(r"^[^\w¿¡«\"'(\[]+")


def limpia(linea):
    linea = re.sub(r"[*_`~]{2,}|(?<!\w)[*_](?=\w)|(?<=\w)[*_](?!\w)", "", linea)   # Markdown
    linea = re.sub(r"https?://\S+", "", linea)
    return EMOJI_INICIO.sub("", linea).strip()


def _de_escena(s):
    """«Dune.Part.Two.2024.2160p» -> «Dune Part Two 2024 2160p» si apenas hay espacios."""
    if s.count(" ") < 2 and (s.count(".") >= 2 or s.count("_") >= 2):
        s = re.sub(r"(?<!\d)\.(?!\d)|_", " ", s)
        s = re.sub(r"(?<=\D)\.(?=\d)|(?<=\d)\.(?=\D)", " ", s)
    return s


def titulo_de(linea):
    """Título, año, calidad y pistas de una línea (la primera del pie, o el nombre de un archivo)."""
    s = ROTULO_TITULO.sub("", limpia(linea))
    s = _de_escena(s)
    calidad = [c.strip() for c in re.findall(r"[\[{【]([^\]}】]+)[\]}】]", s) if c.strip()]
    año = None
    # El año entre paréntesis o corchetes manda; si no, el primero que haya detrás del título
    m = re.search(r"[\[(]\s*(19\d{2}|20\d{2})\s*[\])]", s)
    if m:
        año = int(m.group(1))
    # El título acaba en el primer corchete, paréntesis, barra, o en el año o la calidad sueltos
    corte = len(s)
    for patron in (r"[\[({【|]", r"\s[-–—]\s*(?=[\[(]|\d|temporada|season|cap|episod)", r"\s[-–—]\s*$"):
        x = re.search(patron, s, re.I)
        if x and x.start() > 0:
            corte = min(corte, x.start())
    x = CALIDAD.search(s)
    if x and x.start() > 2:
        corte = min(corte, x.start())
    x = SERIE.search(s)
    serie = bool(x)
    if x and x.start() > 2:
        corte = min(corte, x.start())
    for x in ([] if m else AÑO.finditer(s)):     # con «(2017)», «Blade Runner 2049» es título
        if x.start() > 2:                     # «1917» al principio es el título
            if x.start() <= corte:
                corte = x.start()
                año = año or int(x.group(1))
            break
    titulo = s[:corte]
    if not año:
        x = AÑO.search(s[corte:])
        año = int(x.group(1)) if x else None
    resto = s[corte:]
    for x in CALIDAD.finditer(resto):
        if not any(x.group(0).lower() in c.lower() for c in calidad):
            calidad.append(x.group(0))
    titulo = re.sub(r"\s+", " ", titulo).strip(" -–—:.,|")
    temporada = TEMPORADA.search(s)
    return {"titulo": titulo, "año": año, "calidad": calidad[:8], "serie": serie,
            "temporada": int(next(g for g in temporada.groups() if g)) if temporada and serie else None,
            "documental": bool(DOCUMENTAL.search(s))}


def analizar(texto):
    """Pie completo -> {titulo, año, calidad, serie, temporada, documental, resto (texto que sobra), etiquetas}."""
    lineas = [l for l in (texto or "").splitlines()]
    etiquetas = re.findall(r"#(\w+)", texto or "")
    primera, resto = "", []
    # Si hay una línea «Título: …», manda esa
    for i, l in enumerate(lineas):
        if ROTULO_TITULO.match(limpia(l)):
            primera, resto = l, lineas[:i] + lineas[i + 1:]
            break
    else:
        for i, l in enumerate(lineas):
            if limpia(l) and not limpia(l).startswith("#"):
                primera, resto = l, lineas[i + 1:]
                break
    d = titulo_de(primera) if primera else {"titulo": "", "año": None, "calidad": [], "serie": False,
                                            "temporada": None, "documental": False}
    resto_txt = "\n".join(resto).strip()
    if not d["año"]:
        x = re.search(r"(a[ñn]o|year|estreno|fecha)\s*:?\s*(19\d{2}|20\d{2})", resto_txt, re.I)
        if x:
            d["año"] = int(x.group(2))
    if not d["serie"] and re.search(r"\b(temporada|season|cap[ií]tulos?|episodios?)\b", resto_txt, re.I):
        d["serie"] = True
    if not d["documental"] and DOCUMENTAL.search(resto_txt + " " + " ".join(etiquetas)):
        d["documental"] = True
    d["resto"] = resto_txt
    d["etiquetas"] = etiquetas
    return d


if __name__ == "__main__":
    import sys
    for linea in sys.argv[1:] or sys.stdin.read().split("\n\n"):
        print(repr(linea), "->", analizar(linea))
