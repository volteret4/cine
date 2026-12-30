# cine

Todo el cine de casa, de la recomendación a la tele:

**[Instalación](#instalación)** · **[Uso](#uso)** · [Documentación](https://volteret4.github.io/docs/proyectos/cine/)

```
recomendaciones (Obsidian)  ─┐
peticiones desde Kodi       ─┼─► web: bandeja → cola → eliges versión (web o Telegram) ─► qBittorrent
canal de Telegram del tracker┘                                                            │
                                                                                          ▼
     Kodi ◄── biblioteca (disco 1, o disco 2 con enlace) ◄── Tdarr (HEVC) ◄── orquestador (bot)
       │
       └─► lo visto (rumbo-cine, calendario «cine») ─► la cola avanza; comida y cena en Radicale
```

| Carpeta | Qué es |
|---|---|
| [`web/`](web/) | Web en Flask. Catálogo de lo que sale en un grupo de Telegram de un tracker UNIT3D (HD-Olimpo) con fichas de TMDB y, en la pestaña **Cola** (`cola.py`), las recomendaciones y peticiones: bandeja, cola con prioridad, versión a elegir entre todas las del tracker, descarga por la API de qBittorrent, series por temporadas (packs y capítulos sueltos según la fecha de emisión de TMDB) y propuesta de comida y cena en un calendario de Radicale. |
| [`orquestador/`](orquestador/) | Bot de Telegram y web en Docker. Vigila qBittorrent, pregunta Enanos/Adultos, manda a convertir con Tdarr, devuelve lo convertido a la biblioteca, copia a un segundo servidor y borra lo viejo con confirmación. Atiende los botones de la cola (`cola:e:<id>`) y las búsquedas en el tracker de las peticiones de Kodi. |
| [`kodi/plugin.video.peticiones`](kodi/plugin.video.peticiones/) | Addon de Kodi «Pedir pelis y series»: catálogo de TMDB, peticiones por Telegram y `pedidas.json`, que la cola lee. |

## Uso

1. Añade una recomendación en Obsidian, pide un título desde Kodi o búscalo en la web.
2. En la pestaña **Cola**, ordénalo y elige qué versión descargar (también desde Telegram).
3. El orquestador lo descarga, lo convierte y lo deja en la biblioteca de Kodi. Te pregunta por Telegram cuando hay algo que decidir.

## Dos discos

Si el primer disco no tiene sitio, la cola manda la descarga al segundo (`PELIS2_ACTIVO=1`, `COLA_DISCO2`). El
orquestador la deja allí (categorías de qBittorrent con sufijo `-2`), devuelve allí lo convertido y pone un enlace
simbólico en la misma ruta del primer disco, así que Kodi, Jellyfin o Plex no cambian sus fuentes. Al borrar un
enlace se borra también lo enlazado. Los contenedores que lean la biblioteca tienen que ver el segundo disco en la
misma ruta que el host.

## Instalación

```bash
git clone https://github.com/volteret4/cine.git && cd cine
```

Cada pieza se instala por separado:

- Web: [`web/README.md`](web/README.md) (`.env.example`).
- Orquestador: [`orquestador/README.md`](orquestador/README.md); copia `docker-compose.example.yml` a
  `docker-compose.yml` y `ssh_config_juegos.example` a `ssh_config_juegos`, y pon tus rutas y equipos. Los secretos
  van cifrados con [sops](https://github.com/getsops/sops) + age.
- Addon: cópialo a `~/.kodi/addons/`; necesita `TMDB_API_KEY`, `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID` en su
  `config.json` (ver `default.py`).

Piezas de fuera que se usan si están: [Radicale](https://radicale.org) (calendarios), una bóveda de Obsidian con las
recomendaciones en `10 Recomendaciones/` (una nota por obra, con `id: tmdb:movie:<id>` y `estado: pendiente`) y
rumbo-cine, que apunta en Radicale lo que se ve en Kodi.
