# tdarr_bot

Bot de Telegram y web de la cola de conversión: qBittorrent (pepecono) → Tdarr (juegos) → biblioteca de pepecono → doctrina.

- `tdarr_orchestrator.py`: el bot. Vigila las descargas, pregunta categoría y motor, copia a juegos por ssh,
  detecta lo convertido, lo devuelve a la biblioteca, lo manda a doctrina y gestiona el borrado diferido.
- `web.py` + `web/index.html`: la web de la cola, detrás de un proxy con login (SWAG + tinyauth; el contenedor
  está en la red `swag` y no publica el puerto 8801). Muestra cada trabajo
  con su paso, formato, tamaños y el progreso de Tdarr, y tiene los mismos botones que el bot (avisan por Telegram),
  más la prioridad en la cola de Tdarr (`bumped`) y pausar o reanudar el nodo. El sitio de SWAG es
  `swag/config/nginx/site-confs/cola-tdarr.conf` en pepecono.
- `biblioteca.py`: pestaña «Biblioteca» de la web: los vídeos de cada servidor con sus códecs reales y filtros.
  Sale de la tabla `medios` de la base, que el bot actualiza al copiar, convertir, mover o borrar. `ffprobe` lee
  cada vídeo una vez, en el servidor que lo tiene; las copias heredan los datos. Una vez al día (o con ↻) se
  comparan nombres y tamaños con el disco, por lo que se toque a mano. El HDR10+ sale del nombre.
- `gestion.py`: borrar y mover vídeos desde esa pestaña (otra carpeta, o entre pepecono y doctrina; de juegos, solo a
  pepecono). Exige el usuario de tinyauth que pone SWAG. Los torrents van por qBittorrent, y entre servidores se copia
  y se comprueba antes de borrar el origen.
- `catalogo.py`: inventario de los tres servidores para `/status` y `/catalogo`.
- `tdarr_plugins/`: plugins locales de Tdarr (copiar a juegos `~/contenedores/tdarr/server/Tdarr/Plugins/Local/`).
  `Tdarr_Plugin_pollo_hevc_1080` (ffmpeg, las cuatro colas) y `Tdarr_Plugin_pollo_iso` (HandBrake: película principal
  de un ISO de Blu-ray o DVD a MKV x265 10 bits, audio es+en+und copiado). Las bibliotecas las crea
  `proxmox_migration/contenedores/tdarr/bibliotecas.py`; tras crear una, reiniciar Tdarr para que vigile su carpeta.

Colas (motor del bot, `MOTORES_1080=1`): `cpu`, `gpu`, `cpu1080`, `gpu1080`, y `iso`, que no se pregunta: lo que es un
ISO va solo a `incoming_iso`.

Producción: pepecono `~/Scripts/utilities/tdarr` (sin git). La base y los secretos (`state/`, `*.encrypted.env`)
solo están allí.

Despliegue:

```bash
rsync -a --exclude .git --exclude .gitignore ./ pepecono:Scripts/utilities/tdarr/ && ssh pepecono 'cd ~/Scripts/utilities/tdarr && docker compose up -d --build'
```

En juegos, la cola de Tdarr es `/mnt/nas/tdarr` (= `/mnt/pelis` dentro del contenedor `tdarr`). Las variables
`PROXMOX_*` conservan el nombre de cuando Tdarr estaba en Proxmox.
