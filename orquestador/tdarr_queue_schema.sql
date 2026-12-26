-- Estado de la cola de conversión qBittorrent -> Telegram -> Tdarr -> borrado diferido.

PRAGMA journal_mode = WAL;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS jobs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    info_hash        TEXT NOT NULL,
    content_path     TEXT NOT NULL,          -- ruta ya traducida a host (/mnt/NFS/Pelis/...)
    torrent_name     TEXT NOT NULL,
    completed_at     TIMESTAMP NOT NULL DEFAULT (datetime('now')),

    telegram_chat_id INTEGER,
    telegram_msg_id  INTEGER,

    status           TEXT NOT NULL DEFAULT 'pending_category'
                      CHECK (status IN (
                          'pending_category', 'pending_type', 'declined',
                          'queued_tdarr', 'converted', 'copied_back',
                          'deleted', 'error'
                      )),

    category_age     TEXT CHECK (category_age IN ('enanos', 'adultos')),
    category_type    TEXT CHECK (category_type IN ('serie', 'pelicula', 'documental')),

    tdarr_src_path   TEXT,   -- ruta de origen en la máquina de Tdarr
    tdarr_out_path   TEXT,   -- ruta detectada en /mnt/pve/datos/shared/pelis/transcoded

    delete_after     TIMESTAMP,   -- completed_at + RETENTION_DAYS, se fija al llegar a copied_back
    notes            TEXT,

    created_at       TIMESTAMP NOT NULL DEFAULT (datetime('now')),
    updated_at       TIMESTAMP NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_delete_after ON jobs(status, delete_after);
CREATE INDEX IF NOT EXISTS idx_jobs_info_hash ON jobs(info_hash);
