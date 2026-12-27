"""Cliente mínimo de la Web API de qBittorrent (login + consulta + borrado).

Usado tanto por el bucle principal de tdarr_orchestrator.py como por su
subcomando --deferred-delete-once. Ver el diseño completo en
el diseño del orquestador.
"""
from __future__ import annotations

import requests


class QBittorrentError(RuntimeError):
    pass


class QBittorrentClient:
    def __init__(self, base_url: str, username: str, password: str, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self._login(username, password)

    def _login(self, username: str, password: str) -> None:
        resp = self.session.post(
            f"{self.base_url}/api/v2/auth/login",
            data={"username": username, "password": password},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        if resp.text.strip() != "Ok.":
            raise QBittorrentError(f"login rechazado por qBittorrent: {resp.text!r}")

    def torrent_exists(self, info_hash: str) -> bool:
        """True si qBittorrent todavía conoce ese torrent (por hash)."""
        resp = self.session.get(
            f"{self.base_url}/api/v2/torrents/info",
            params={"hashes": info_hash},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return len(resp.json()) > 0

    def torrent_info(self, info_hash: str) -> dict | None:
        """Datos completos de un torrent por hash (incluye 'name' y 'content_path'),
        o None si ya no existe en qBittorrent."""
        resp = self.session.get(
            f"{self.base_url}/api/v2/torrents/info",
            params={"hashes": info_hash},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        return data[0] if data else None

    def list_completed_torrents(self) -> list[dict]:
        """Todos los torrents ya completados (100%), tal cual los devuelve la Web API
        (incluye al menos 'hash', 'name', 'completion_on')."""
        resp = self.session.get(
            f"{self.base_url}/api/v2/torrents/info",
            params={"filter": "completed"},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    def list_torrents(self) -> list[dict]:
        """Todos los torrents, también los que se están descargando."""
        resp = self.session.get(f"{self.base_url}/api/v2/torrents/info", timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def delete_torrent(self, info_hash: str, delete_files: bool = True) -> None:
        """Borra el torrent (y opcionalmente sus archivos) vía la Web API,
        para que el estado interno de qBittorrent (seeding/ratio) quede
        consistente en vez de borrar el archivo por fuera con rm."""
        resp = self.session.post(
            f"{self.base_url}/api/v2/torrents/delete",
            data={"hashes": info_hash, "deleteFiles": "true" if delete_files else "false"},
            timeout=self.timeout,
        )
        resp.raise_for_status()

    def add_torrent(self, datos: bytes, nombre: str, category: str, save_path: str) -> None:
        """Añade un .torrent con su categoría (la crea con save_path si no existe) y lo guarda en save_path."""
        resp = self.session.post(
            f"{self.base_url}/api/v2/torrents/createCategory",
            data={"category": category, "savePath": save_path},
            timeout=self.timeout,
        )
        if resp.status_code != 409:  # 409 = ya existe
            resp.raise_for_status()
        resp = self.session.post(
            f"{self.base_url}/api/v2/torrents/add",
            files={"torrents": (nombre + ".torrent", datos)},
            data={"category": category, "savepath": save_path, "autoTMM": "false"},
            timeout=60,
        )
        resp.raise_for_status()
        if resp.text.strip() != "Ok.":
            raise QBittorrentError(f"qBittorrent no lo ha añadido ({resp.text.strip() or resp.status_code}: ¿ya lo tiene?)")

    def move_to_category(self, info_hash: str, category: str, save_path: str) -> None:
        """Cambia la categoría (la crea si no existe); con la gestión automática activada,
        qBittorrent mueve los ficheros a save_path y sigue compartiéndolos."""
        resp = self.session.post(
            f"{self.base_url}/api/v2/torrents/createCategory",
            data={"category": category, "savePath": save_path},
            timeout=self.timeout,
        )
        if resp.status_code != 409:  # 409 = ya existe
            resp.raise_for_status()
        # primero la categoría: con la gestión automática activada sin categoría, qBittorrent
        # lo llevaría antes a la carpeta por defecto (/downloads), aunque esté llena
        for accion, datos in (
            ("setCategory", {"category": category}),
            ("setAutoManagement", {"enable": "true"}),
        ):
            resp = self.session.post(
                f"{self.base_url}/api/v2/torrents/{accion}",
                data={"hashes": info_hash, **datos},
                timeout=self.timeout,
            )
            resp.raise_for_status()
