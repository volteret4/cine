"""Trakt: qué has visto ya (para no proponerlo) y apuntar lo que des por visto.

Se conecta con el flujo de dispositivo (código en https://trakt.tv/activate), sin client secret:
basta TRAKTV_CLIENT_ID en el .env. El token se guarda en la tabla que se le pase.
"""
import os
import threading
import time

import requests

API = "https://api.trakt.tv"
OOB = "urn:ietf:wg:oauth:2.0:oob"


class Prefijo:
    """La tabla de ajustes con las claves de una cuenta: get/put("token") → "trakt_token" o "trakt_doctrina_token"."""
    def __init__(self, tabla, prefijo):
        self.t, self.p = tabla, prefijo

    def get(self, k, defecto=None):
        return self.t.get(self.p + k, defecto)

    def put(self, k, v):
        self.t.put(self.p + k, v)


class Trakt:
    def __init__(self, tabla, cuenta="", client_id=None, secreto=None):
        """cuenta: "" la tuya; otro nombre (p. ej. "doctrina") = otra cuenta de Trakt, con su token aparte."""
        self.tabla = Prefijo(tabla, "trakt" + (f"_{cuenta}" if cuenta else "") + "_")
        self.cuenta = cuenta
        self.cid = client_id or os.environ.get("TRAKTV_CLIENT_ID", "")
        self.secreto = secreto or os.environ.get("TRAKTV_CLIENT_SECRET", "")
        self.conectando = None                      # {"codigo", "url", "hasta"} mientras se espera al usuario
        self.error = ""

    # ---------------------------------------------------------- token
    @property
    def activo(self):
        return bool(self.cid)

    @property
    def token(self):
        return self.tabla.get("token")

    def _cuerpo(self, **kw):
        return {"client_id": self.cid, **({"client_secret": self.secreto} if self.secreto else {}), **kw}

    def _guardar(self, r):
        r = r.json()
        r["caduca"] = r.get("created_at", time.time()) + r.get("expires_in", 7 * 86400)
        self.tabla.put("token", r)
        self.tabla.put("usuario", self._usuario(r["access_token"]))

    def conectar(self):
        """Pide un código de dispositivo y espera en segundo plano a que se active."""
        r = requests.post(f"{API}/oauth/device/code", json={"client_id": self.cid}, headers=self._cab(), timeout=20)
        r.raise_for_status()
        d = r.json()
        self.conectando = {"codigo": d["user_code"], "url": d["verification_url"], "hasta": time.time() + d["expires_in"]}
        self.error = ""
        threading.Thread(target=self._esperar, args=(d,), daemon=True).start()
        return self.conectando

    def _esperar(self, d):
        espera = d.get("interval", 5)
        while time.time() < self.conectando["hasta"]:
            time.sleep(espera)
            r = requests.post(f"{API}/oauth/device/token", json=self._cuerpo(code=d["device_code"]),
                              headers=self._cab(), timeout=20)
            if r.status_code == 200:
                self._guardar(r)
                break
            if r.status_code == 429:
                espera += 2
            elif r.status_code != 400:              # 400 = aún no; 404/409/410/418 = no va a llegar
                self.error = {410: "el código caducó: vuelve a conectar", 418: "denegado en Trakt"}.get(
                    r.status_code, f"Trakt respondió {r.status_code}")
                break
        else:
            self.error = "el código caducó: vuelve a conectar"
        self.conectando = None

    def _refrescar(self, t):
        r = requests.post(f"{API}/oauth/token", headers=self._cab(), timeout=20, json=self._cuerpo(
            refresh_token=t["refresh_token"], grant_type="refresh_token", redirect_uri=OOB))
        if r.status_code != 200:
            self.error = f"no se pudo renovar el token ({r.status_code}): reconecta"
            self.tabla.put("token", None)
            return None
        self._guardar(r)
        return self.token

    def desconectar(self):
        self.tabla.put("token", None)
        self.tabla.put("usuario", None)

    # ---------------------------------------------------------- llamadas
    def _cab(self, acceso=None):
        c = {"Content-Type": "application/json", "trakt-api-version": "2", "trakt-api-key": self.cid,
             "User-Agent": "cine/1.0"}
        if acceso:
            c["Authorization"] = f"Bearer {acceso}"
        return c

    def _usuario(self, acceso):
        try:
            r = requests.get(f"{API}/users/settings", headers=self._cab(acceso), timeout=20)
            return r.json()["user"]["username"]
        except Exception:
            return "?"

    def _pedir(self, metodo, ruta, **kw):
        t = self.token
        if not t:
            return None
        if time.time() > t["caduca"] - 86400:
            t = self._refrescar(t)
            if not t:
                return None
        r = requests.request(metodo, f"{API}{ruta}", headers=self._cab(t["access_token"]), timeout=60, **kw)
        if r.status_code == 401:
            self.error = "Trakt rechazó el token: reconecta"
            self.tabla.put("token", None)
            return None
        r.raise_for_status()
        return r.json()

    def estado(self):
        return {"activo": self.activo, "conectado": bool(self.token), "usuario": self.tabla.get("usuario"),
                "conectando": self.conectando, "error": self.error,
                "ultima": (self.tabla.get("vistos") or {}).get("cuando")}

    def actividad(self):
        """Marca de la última vez que cambió algo (visto o valorado) en la cuenta; None sin conexión."""
        d = self._pedir("GET", "/sync/last_activities")
        if d is None:
            return None
        return "|".join(str((d.get(x) or {}).get(y)) for x in ("movies", "episodes", "shows")
                        for y in ("watched_at", "rated_at"))

    # ---------------------------------------------------------- lo que usa la cola
    def vistos(self):
        """{"movie:603": {...}, "tv:1396": {"completa": bool, "ultimo": [s, e], "valorada": n, "temporadas": {s: n}}}
        (con "titulo" y "año"), o None sin conexión."""
        pelis = self._pedir("GET", "/sync/watched/movies")
        if pelis is None:
            return None
        series = self._pedir("GET", "/sync/watched/shows") or []
        notas, objetos = {}, {}
        for tipo in ("movies", "shows"):
            for x in self._pedir("GET", f"/sync/ratings/{tipo}") or []:
                o = x.get("movie") or x.get("show") or {}
                if tid := (o.get("ids") or {}).get("tmdb"):
                    k = f"{'movie' if tipo == 'movies' else 'tv'}:{tid}"
                    notas[k], objetos[k] = x.get("rating"), o
        out = {}
        for x in pelis:
            if tid := x["movie"]["ids"].get("tmdb"):
                out[f"movie:{tid}"] = {"completa": True, "valorada": notas.get(f"movie:{tid}"),
                                       "titulo": x["movie"].get("title"), "año": x["movie"].get("year")}
        for x in series:
            ids = x["show"]["ids"]
            if not ids.get("tmdb"):
                continue
            # el historial no trae ya las temporadas: el progreso de cada serie sí
            pr = self._pedir("GET", f"/shows/{ids['trakt']}/progress/watched") or {}
            temporadas = {str(t["number"]): t.get("completed", 0) for t in pr.get("seasons", []) if t["number"] > 0}
            eps = {str(t["number"]): [e["number"] for e in t.get("episodes", []) if e.get("completed")]
                   for t in pr.get("seasons", []) if t["number"] > 0}
            ultimo = pr.get("last_episode") or {}
            out[f"tv:{ids['tmdb']}"] = {
                "completa": bool(pr.get("aired")) and pr.get("completed", 0) >= pr["aired"], "temporadas": temporadas, "eps": eps,
                "ultimo": [ultimo["season"], ultimo["number"]] if ultimo.get("season") else None,
                "valorada": notas.get(f"tv:{ids['tmdb']}"), "titulo": x["show"].get("title"), "año": x["show"].get("year")}
        for k, n in notas.items():                 # valorada sin historial (p. ej. importada de IMDb)
            out.setdefault(k, {"completa": True, "valorada": n, "titulo": objetos[k].get("title"),
                               "año": objetos[k].get("year")})
        self.tabla.put("vistos", {"cuando": time.strftime("%Y-%m-%d %H:%M"), "n": len(out)})
        return out

    def apuntar_visto(self, tipo, tmdb, ahora=False):
        """Al historial, con fecha de hoy o desconocida (la vi hace tiempo). Una serie = todos sus capítulos."""
        clave = "movies" if tipo == "movie" else "shows"
        cuando = "now" if ahora else ("unknown" if tipo == "movie" else "released")
        return self._pedir("POST", "/sync/history", json={clave: [{"ids": {"tmdb": int(tmdb)}, "watched_at": cuando}]})

    def valorar(self, tipo, tmdb, nota):
        """Nota de 1 a 10 (Trakt la usa para recomendarte); None la quita."""
        clave = "movies" if tipo == "movie" else "shows"
        item = {"ids": {"tmdb": int(tmdb)}}
        if nota is None:
            return self._pedir("POST", "/sync/ratings/remove", json={clave: [item]})
        return self._pedir("POST", "/sync/ratings", json={clave: [item | {"rating": int(nota)}]})
