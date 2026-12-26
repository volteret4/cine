"""Tracker UNIT3D (HD-Olimpo): datos de un torrent y descarga del .torrent con la API.

La API se usa con el token de la cuenta (Ajustes > API key en la web del tracker). El enlace de descarga
que devuelve ya lleva la clave RSS de la cuenta, así que no hace falta guardar la passkey aparte.
"""
import re
import time
from urllib.parse import urlparse

import requests


class Tracker:
    def __init__(self, url, token):
        self.url = (url or "").rstrip("/")
        self.token = (token or "").strip()
        self.host = urlparse(self.url).netloc.lower().removeprefix("www.")
        self.s = requests.Session()
        self.s.headers.update({"Accept": "application/json", "User-Agent": "peliculas/1.0"})
        self._cache = {}

    @property
    def activo(self):
        return bool(self.url and self.token)

    def id_en(self, texto):
        """Id del torrent en un enlace del pie (https://<tracker>/torrents/123)."""
        if not self.host:
            return None
        for m in re.finditer(r"https?://(?:www\.)?([^/\s]+)/torrents?/(\d+)", texto or ""):
            if m.group(1).lower() == self.host:
                return int(m.group(2))
        return None

    def enlace(self, tid):
        return f"{self.url}/torrents/{tid}"

    def _get(self, ruta, **params):
        r = self.s.get(f"{self.url}/api/{ruta}", params={"api_token": self.token, **params}, timeout=30)
        if r.status_code in (401, 403):
            raise RuntimeError("el tracker rechaza el token (HDO_TOKEN)")
        if r.status_code == 404:
            return None
        if r.status_code == 429:
            raise RuntimeError("el tracker pide esperar (demasiadas peticiones)")
        r.raise_for_status()
        return r.json()

    @staticmethod
    def _limpio(x):
        a = x.get("attributes", x)
        return {"id": int(x.get("id") or a.get("id")), "nombre": a.get("name", ""), "bytes": a.get("size") or 0,
                "tipo": a.get("type", ""), "resolucion": a.get("resolution", ""), "categoria": a.get("category", ""),
                "semillas": a.get("seeders"), "descargas": a.get("times_completed"),
                "freeleech": a.get("freeleech"), "fecha": (a.get("created_at") or "")[:10],
                "descarga": a.get("download_link"), "tmdb": a.get("tmdb_id")}

    def torrent(self, tid):
        """Datos de un torrent (cacheados 10 min)."""
        c = self._cache.get(tid)
        if c and time.time() - c[0] < 600:
            return c[1]
        d = self._get(f"torrents/{tid}")
        if d is None:
            raise RuntimeError(f"el torrent {tid} ya no está en el tracker")
        t = self._limpio(d.get("data", d))
        self._cache[tid] = (time.time(), t)
        return t

    def por_tmdb(self, tmdb_id, serie=False):
        """Todas las versiones de una película o serie en el tracker."""
        d = self._get("torrents/filter", tmdbId=tmdb_id, perPage=100,
                      sortField="size", sortDirection="desc") or {}
        out = [self._limpio(x) for x in d.get("data", [])]
        for t in out:
            self._cache[t["id"]] = (time.time(), t)
        # el filtro no distingue película de serie con el mismo número de TMDB: se quita lo que no cuadra
        es_serie = lambda t: bool(re.search(r"tv|serie", str(t["categoria"]), re.I))
        return [t for t in out if not t["categoria"] or es_serie(t) == serie] or out

    def bajar_torrent(self, tid):
        """Bytes del .torrent y su nombre."""
        t = self.torrent(tid)
        if not t["descarga"]:
            raise RuntimeError("la API no da el enlace de descarga de ese torrent")
        r = self.s.get(t["descarga"], timeout=60, headers={"Accept": "application/x-bittorrent"})
        r.raise_for_status()
        if not r.content.startswith(b"d"):
            raise RuntimeError("el tracker no ha devuelto un .torrent (¿token o permisos?)")
        return r.content, t["nombre"] or str(tid)
