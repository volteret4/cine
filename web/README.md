# Películas desde Telegram

Web que lee un grupo de Telegram (con tu cuenta, no un bot) y monta un catálogo de películas, series y documentales.

- Cada **foto con pie** es una ficha; los vídeos que vienen detrás (hasta la siguiente foto con pie) son sus archivos. Un vídeo con pie suelto también abre ficha.
- Del pie se saca el **título**, que va al principio, antes de los corchetes y demás de la calidad (`pie.py`): `El Padrino (1972) [BDRip 1080p][Castellano]` → «El Padrino», 1972, calidad `BDRip 1080p`, `Castellano`. También entiende nombres de escena (`Dune.Part.Two.2024.2160p.WEB-DL`) y series (`Temporada 2`, `S01E03`, `2x05`).
- Con el título y el año se busca la ficha en **TMDB** (`tmdb.py`): sinopsis, reparto, dirección, guion, géneros, nota, duración, póster, enlace a IMDb. Lo que es la misma película en TMDB se junta en una entrada con varias copias.
- En la web: buscador (título, título original, director, actores), filtro por tipo (película, serie, documental), géneros (varios a la vez), años y nota mínima; orden por fecha de subida, año, título, nota o duración; agrupación por género, década, año, tipo o director; vista de carteles o de lista.
- Si la ficha de TMDB no es la buena («¿es esta?» en las dudosas), se corrige a mano buscando en TMDB o pegando `movie/123`.
- Con `PELIS_DESCARGAS` también descarga los vídeos a `<carpeta>/<Título (año)>/`.

## Dónde corre

En el mismo equipo que el cliente de torrents: los `.torrent` van a su carpeta vigilada (`PELIS_TORRENTS`) o, desde la
cola, por su API. Servicio de usuario `peliculas` (`peliculas.service`). No tiene login propio si va detrás de un proxy
con login (`PELIS_PROXY=1`): que escuche solo donde llega el proxy (p. ej. la puerta de enlace de la red Docker del
proxy), para que nadie se lo salte.

## Puesta en marcha

```bash
cp .env.example .env
pip install telethon flask requests pyyaml
python tg_login.py
cp peliculas.service ~/.config/systemd/user/ && systemctl --user daemon-reload && systemctl --user enable --now peliculas
```

`tg_login.py` crea una sesión propia (`~/.local/state/peliculas/telegram.session`, distinta de la de cómics) y lista los grupos para elegir `TG_CHAT`. El estado (mensajes leídos, fichas de TMDB, correcciones, descargas) queda en una base SQLite, `~/.local/state/peliculas/peliculas.db`; las fotos en `~/.cache/peliculas/`. El botón «Base de datos» dice cuánto ocupa y la reduce a los MB que se le digan: enseña antes qué borraría (los mensajes más antiguos y las fichas de TMDB que ya no use ninguno) y lo borra al confirmar; las correcciones, descargas y .torrent guardados se quedan.

La primera lectura trae solo los últimos `PELIS_PRIMERA` mensajes del grupo (3000); «Más antiguos» trae otro tramo igual hacia atrás, hasta llegar al principio (`PELIS_PRIMERA=0` lo lee todo de una vez). Después solo lee lo nuevo cada `PELIS_CADA` minutos. «Actualizar» lee al momento.

## Cola: recomendaciones → descargas → comida y cena

Pestaña **🍿 Cola** (`/cola`, `cola.py`). Cada `COLA_CADA` minutos (30):

- **Bandeja**: notas de `~/wiki/10 Recomendaciones/{Películas,Series}` (de `wiki_auto/recs.py`) con `estado: pendiente` y las peticiones del addon de Kodi (`pedidas.json`). Se mira si están en HD-Olimpo (cada una, una vez al día).
- **Cola**: lo aceptado, por prioridad. Se mantienen `COLA_PELIS` (5) pelis bajadas y, de las `COLA_SERIES` (3) primeras series, la temporada por la que vas; cuando has visto más de un tercio y quedan `COLA_ADELANTO` (3) capítulos, también la siguiente. Temporada emitida: el pack (o uno de varias temporadas o de la serie completa). En emisión: capítulos sueltos según salen (fecha de TMDB; ese día y el siguiente el tracker se mira cada hora).
- **Versión**: la eliges tú, entre todas las del tracker (resolución, tipo, tamaño, semillas, idioma): en la web («Por elegir», o «Versiones…» en cualquier título) o con los botones que manda el bot del orquestador por Telegram. De una serie en emisión eliges el primer capítulo y los siguientes del mismo release (resolución, tipo y grupo) bajan solos; si no sale uno igual, vuelve a preguntar.
- **Descarga**: por la API de qBittorrent (`QBIT_*`), igual que por la carpeta vigilada: sigue el camino del orquestador (Enanos/Adultos, Tdarr). Si no cabe en el primer disco (deja `COLA_RESERVA_GB` libres) y `PELIS2_ACTIVO=1`, va al segundo (`COLA_DISCO2`, que qBittorrent ve como `COLA_QBIT_DISCO2`).
- **Visto**: del calendario `cine` que escribe rumbo-cine. Peli → `estado: visto` en su nota; serie → avanza al capítulo siguiente.
- **Comida y cena**: propuesta de 7 días con lo ya bajado (capítulo en la comida y entre semana; peli las cenas de `COLA_DIAS_PELI`, 4,5 = viernes y sábado). Lo no visto vuelve a salir; si se vio otra cosa, el hueco queda hecho con eso. Lo fijado a mano (📌) se respeta. Va al calendario de Radicale «Comida y cena» (`comida_cena`) con el escritor de rumbo (`radicale_local.py`).
- **Trakt** (`trakt.py`, `TRAKTV_CLIENT_ID`; se conecta con «Conectar Trakt» en `/cola`, con un código de dispositivo, sin secret): cada 6 h se leen tus vistas y valoraciones. Lo visto sale de la bandeja y de la cola («vista · Trakt»); de una serie a medias, la cola sigue por el capítulo siguiente al último visto. «Ya vista» (bandeja) y «Vista» (cola) lo apuntan en tu historial de Trakt. Al darla por vista se puede poner nota (1-10), y en «Vistas» cambiarla: va a tus valoraciones de Trakt, que es lo que usa para recomendarte; las notas que pongas en Trakt se ven aquí. Para meter lo valorado en IMDb: en trakt.tv, *Settings → Import*, con el CSV de IMDb.
- En la nota de Obsidian solo se escriben `cola:` (en cola, descargada, descartada) y, al verla, `estado: visto`.
- `/api/cola/hoy`: lo de hoy y lo bajado, para Kodi y Home Assistant.

Variables: `COLA_WIKI`, `COLA_RADICALE` (carpeta `collection-root/pollo`), `COLA_PEDIDAS` (rutas de `pedidas.json` separadas por `:`), `COLA_HORA_COMIDA`/`COLA_HORA_CENA`, y las de arriba.
