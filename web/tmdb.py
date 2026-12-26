"""Cliente mínimo de TMDB (https://developer.themoviedb.org): búsqueda y ficha normalizada.

Acepta TMDB_API_KEY (clave v3) o TMDB_TOKEN (token de lectura v4, «Bearer»). Datos en español
(TMDB_IDIOMA, es-ES) y, si la sinopsis no está traducida, la inglesa.
"""
import difflib
import re
import threading
import time
import unicodedata

import requests

BASE = "https://api.themoviedb.org/3"
IMG = "https://image.tmdb.org/t/p/"
DOCUMENTAL = 99            # id del género «Documental» (películas y series)


def norma(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ")
    return " ".join(re.findall(r"[a-z0-9]+", s))


def parecido(a, b):
    a, b = norma(a), norma(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    r = difflib.SequenceMatcher(None, a, b).ratio()
    if a in b or b in a:                       # «Dune» frente a «Dune: Parte uno»
        r = max(r, 0.8 if min(len(a), len(b)) >= 4 else r)
    return r


class TMDB:
    def __init__(self, clave="", token="", idioma="es-ES"):
        self.idioma = idioma
        self.http = requests.Session()
        self.params = {}
        if token:
            self.http.headers["Authorization"] = f"Bearer {token}"
        elif clave:
            self.params["api_key"] = clave
        self.activo = bool(token or clave)
        self._generos = {}
        self._cerrojo = threading.Lock()
        self._ultima = 0.0

    # ------------------------------------------------------------ peticiones
    def get(self, ruta, **params):
        if not self.activo:
            raise RuntimeError("falta TMDB_API_KEY o TMDB_TOKEN en el .env")
        with self._cerrojo:                    # como mucho ~20 peticiones por segundo
            espera = self._ultima + 0.05 - time.time()
            if espera > 0:
                time.sleep(espera)
            self._ultima = time.time()
        for intento in range(4):
            r = self.http.get(BASE + ruta, params={**self.params, "language": self.idioma, **params}, timeout=30)
            if r.status_code == 429:
                time.sleep(int(r.headers.get("Retry-After", "2")) + intento)
                continue
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return r.json()
        r.raise_for_status()

    def generos(self, tipo):
        if tipo not in self._generos:
            d = self.get(f"/genre/{tipo}/list") or {}
            self._generos[tipo] = {g["id"]: g["name"] for g in d.get("genres", [])}
        return self._generos[tipo]

    # ------------------------------------------------------------ búsqueda
    def _buscar(self, tipo, titulo, año=None):
        params = {"query": titulo, "include_adult": "false"}
        if año:
            params["primary_release_year" if tipo == "movie" else "first_air_date_year"] = año
        d = self.get(f"/search/{tipo}", **params) or {}
        return [dict(r, media_type=tipo) for r in d.get("results", [])]

    def puntuar(self, r, titulo, año):
        nombres = [r.get("title") or r.get("name") or "", r.get("original_title") or r.get("original_name") or ""]
        p = max(parecido(titulo, n) for n in nombres)
        fecha = r.get("release_date") or r.get("first_air_date") or ""
        if año and fecha[:4].isdigit():
            dif = abs(int(fecha[:4]) - int(año))
            p += 0.25 if dif == 0 else 0.1 if dif == 1 else -0.15
        p += min(r.get("vote_count") or 0, 2000) / 20000          # desempate: la más conocida
        return p

    def buscar(self, titulo, año=None, pista=None):
        """Mejor coincidencia: {"tipo": "movie"|"tv", "id", "puntos", "dudosa"} o None.
        pista: "serie" si el pie habla de temporadas o capítulos (se busca antes en series)."""
        if not titulo:
            return None
        orden = ["tv", "movie"] if pista == "serie" else ["movie", "tv"]
        resultados = []
        for tipo in orden:
            if año:
                resultados += self._buscar(tipo, titulo, año)
            if not año or not resultados:
                resultados += self._buscar(tipo, titulo)
            if resultados and max(self.puntuar(r, titulo, año) for r in resultados) >= 1.0:
                break                       # ya hay una buena en el primer tipo
        if not resultados:
            return None
        for r in resultados:
            r["_p"] = self.puntuar(r, titulo, año) + (0.05 if r["media_type"] == orden[0] else 0)
        mejor = max(resultados, key=lambda r: r["_p"])
        if mejor["_p"] < 0.45:
            return None
        return {"tipo": mejor["media_type"], "id": mejor["id"], "puntos": round(mejor["_p"], 2),
                "dudosa": mejor["_p"] < 0.85}

    def candidatos(self, q, año=None):
        """Para corregir a mano: películas y series que coinciden con q."""
        params = {"query": q, "include_adult": "false"}
        d = self.get("/search/multi", **params) or {}
        out = []
        for r in d.get("results", []):
            if r.get("media_type") not in ("movie", "tv"):
                continue
            fecha = r.get("release_date") or r.get("first_air_date") or ""
            out.append({"tipo": r["media_type"], "id": r["id"], "titulo": r.get("title") or r.get("name"),
                        "original": r.get("original_title") or r.get("original_name"), "año": fecha[:4],
                        "poster": IMG + "w154" + r["poster_path"] if r.get("poster_path") else None,
                        "sinopsis": (r.get("overview") or "")[:300]})
        if año:
            out.sort(key=lambda x: x["año"] != str(año))
        return out[:20]

    # ------------------------------------------------------------ ficha
    def ficha(self, tipo, tid):
        d = self.get(f"/{tipo}/{tid}", append_to_response="credits,external_ids")
        if not d:
            return None
        sinopsis = d.get("overview") or ""
        if not sinopsis and self.idioma[:2] != "en":
            en = self.get(f"/{tipo}/{tid}", language="en-US") or {}
            sinopsis = en.get("overview") or ""
        generos = [g["name"] for g in d.get("genres", [])]
        ids_gen = [g["id"] for g in d.get("genres", [])]
        creditos = d.get("credits") or {}
        if tipo == "movie":
            direccion = [c["name"] for c in creditos.get("crew", []) if c.get("job") == "Director"]
            fecha = d.get("release_date") or ""
            duracion = d.get("runtime") or None
        else:
            direccion = [c["name"] for c in d.get("created_by", [])] or \
                        [c["name"] for c in creditos.get("crew", []) if c.get("job") in ("Director", "Executive Producer")][:3]
            fecha = d.get("first_air_date") or ""
            duracion = (d.get("episode_run_time") or [None])[0]
        guion = []
        for c in creditos.get("crew", []):
            if c.get("department") == "Writing" and c["name"] not in guion:
                guion.append(c["name"])
        clase = "documental" if DOCUMENTAL in ids_gen else ("serie" if tipo == "tv" else "pelicula")
        imdb = (d.get("external_ids") or {}).get("imdb_id") or d.get("imdb_id")
        return {
            "tmdb": f"{tipo}/{tid}", "tipo_tmdb": tipo, "id": tid, "clase": clase,
            "titulo": d.get("title") or d.get("name") or "",
            "original": d.get("original_title") or d.get("original_name") or "",
            "fecha": fecha, "año": int(fecha[:4]) if fecha[:4].isdigit() else None,
            "generos": generos, "sinopsis": sinopsis, "lema": d.get("tagline") or "",
            "direccion": direccion, "guion": guion[:6],
            "reparto": [{"nombre": c["name"], "papel": c.get("character") or ""}
                        for c in sorted(creditos.get("cast", []), key=lambda c: c.get("order", 99))[:12]],
            "duracion": duracion, "nota": round(d.get("vote_average") or 0, 1), "votos": d.get("vote_count") or 0,
            "paises": [p.get("iso_3166_1") for p in d.get("production_countries", [])] or d.get("origin_country") or [],
            "idioma": d.get("original_language") or "",
            "temporadas": d.get("number_of_seasons"), "episodios": d.get("number_of_episodes"),
            "estado": d.get("status") or "",
            "poster": IMG + "w342" + d["poster_path"] if d.get("poster_path") else None,
            "fondo": IMG + "w780" + d["backdrop_path"] if d.get("backdrop_path") else None,
            "imdb": imdb,
            "url": f"https://www.themoviedb.org/{tipo}/{tid}",
            "buscado": time.strftime("%Y-%m-%d"),
        }
