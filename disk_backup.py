"""Cópia de segurança do banco no disco (modo SQLite, DATA_ON_DISK=1 no Render).

Uma cópia por dia (horário de Brasília) em <pasta do banco>/backups, guardando as últimas KEEP.
A cópia nova é feita pela API de backup do SQLite (consistente com o site rodando) e só substitui
as antigas depois de pronta; se o disco estiver apertado, não faz e não apaga as que já existem.
O dono da plataforma baixa um .zip (banco + fotos) pelo painel, para guardar fora do servidor.
"""
import os
import shutil
import sqlite3
import tempfile
import threading
import zipfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("America/Sao_Paulo")
KEEP = 7
PREFIX = "seucomercio-"
CHECK_SECONDS = 3600
SPARE_BYTES = 50 * 1024 * 1024  # folga mínima que fica livre no disco depois da cópia


def enabled(config):
    return not config.get("DATABASE_URL") and Path(config["DATABASE_PATH"]).is_file()


def folder(config):
    return Path(config["DATABASE_PATH"]).parent / "backups"


def copies(config):
    return sorted(folder(config).glob(PREFIX + "????-??-??.sqlite3"))


def copy_database(source, destination):
    """Cópia consistente do SQLite em uso para um arquivo novo."""
    original, target = sqlite3.connect(source, timeout=15), sqlite3.connect(destination)
    try:
        original.backup(target)
    finally:
        target.close()
        original.close()


def make_daily(config, now=None):
    """Faz a cópia do dia se ainda não existe. Devolve o caminho criado, ou None."""
    if not enabled(config):
        return None
    day = (now or datetime.now(ZONE)).astimezone(ZONE).date().isoformat()
    base = folder(config)
    base.mkdir(parents=True, exist_ok=True)
    final = base / f"{PREFIX}{day}.sqlite3"
    if final.exists():
        return None
    size = Path(config["DATABASE_PATH"]).stat().st_size
    if shutil.disk_usage(base).free < size + SPARE_BYTES:
        return None  # disco apertado: mantém as cópias antigas e tenta de novo na próxima rodada
    part = base / (final.name + ".parte")
    part.unlink(missing_ok=True)
    try:
        copy_database(config["DATABASE_PATH"], part)
        part.replace(final)
    finally:
        part.unlink(missing_ok=True)
    for old in copies(config)[:-KEEP]:
        old.unlink(missing_ok=True)
    return final


def info(config):
    if not enabled(config):
        return {"enabled": False}
    found = copies(config)
    last = found[-1] if found else None
    return {"enabled": True, "keep": KEEP, "count": len(found),
            "free": shutil.disk_usage(Path(config["DATABASE_PATH"]).parent).free,
            "last": {"name": last.name, "size": last.stat().st_size,
                     "at": datetime.fromtimestamp(last.stat().st_mtime, ZONE).isoformat(timespec="seconds")} if last else None}


def build_zip(config):
    """Arquivo .zip temporário com uma cópia do banco agora e as fotos. Quem chama apaga o arquivo."""
    work = Path(tempfile.mkdtemp(prefix="sca-backup-"))
    try:
        db = work / "seucomercio.sqlite3"
        copy_database(config["DATABASE_PATH"], db)
        stamp = datetime.now(ZONE).strftime("%Y-%m-%d-%H%M")
        archive = Path(tempfile.gettempdir()) / f"seucomercio-backup-{stamp}.zip"
        uploads = Path(config["UPLOAD_DIR"])
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as out:
            out.write(db, "seucomercio.sqlite3")
            if uploads.is_dir():
                for photo in sorted(uploads.iterdir()):
                    if photo.is_file():
                        out.write(photo, "uploads/" + photo.name, compress_type=zipfile.ZIP_STORED)
        return archive
    finally:
        shutil.rmtree(work, ignore_errors=True)


def install_backups(app):
    """Rodada de hora em hora no próprio site (1 processo no Render): faz a cópia do dia quando falta."""
    lock, stopped = threading.Lock(), threading.Event()
    app.extensions["backup_stop"] = stopped

    def loop():
        while not stopped.is_set():
            try:
                if make_daily(app.config):
                    app.logger.info("Cópia de segurança do dia feita.")
            except Exception:
                app.logger.error("Falha na cópia de segurança do banco.")
            stopped.wait(CHECK_SECONDS)

    @app.before_request
    def ensure_backups():
        if app.testing or not enabled(app.config) or os.getenv("BACKUP_DISABLED") == "1":
            return
        with lock:
            thread = app.extensions.get("backup_thread")
            if thread and thread.is_alive():
                return
            thread = threading.Thread(target=loop, daemon=True, name="daily-backup")
            app.extensions["backup_thread"] = thread
            thread.start()
