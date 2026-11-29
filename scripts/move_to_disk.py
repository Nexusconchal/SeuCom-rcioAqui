"""Copia o SeuComercioAqui do Supabase (PostgreSQL + fotos do Storage) para o disco do servidor.

Rode no Shell do Render com o disco já montado em /data e o site ainda usando o Supabase:

    python scripts/move_to_disk.py

Ele lê tudo de uma vez só (foto instantânea do banco, só leitura), grava um SQLite novo, baixa as
fotos para a pasta de uploads e troca os links do Storage por /media/<arquivo>. O banco só ganha
o nome final no fim, depois de conferir as contagens. Depois ligue DATA_ON_DISK=1 no serviço.
Nada de cliente é impresso: só nomes de tabelas, contagens e nomes de arquivos de foto.
"""
import argparse
import os
import re
import sqlite3
import sys
import urllib.request
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row, tuple_row

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from database import SCHEMA_NAME, initialize, tls_options  # noqa: E402

APP_UID = 10001  # usuário commerce do Dockerfile


def plain(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, memoryview):
        return bytes(value)
    return value


def fetch_photo(url, timeout=30):
    request = urllib.request.Request(url, headers={"User-Agent": "SeuComercioAqui/move-to-disk"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 (só o Storage do próprio projeto)
        body = response.read(8 * 1024 * 1024 + 1)
    if len(body) > 8 * 1024 * 1024 or body[:4] != b"RIFF" or body[8:12] != b"WEBP":
        raise ValueError("não é uma foto WebP")
    return body


def copy_database(url, schema, tmp, photo):
    """Copia todas as tabelas do schema para o SQLite novo; devolve contagens e as fotos achadas."""
    wanted, counts = {}, {}

    def swap(match):
        wanted[match.group(1)] = match.group(0)
        return "/media/" + match.group(1)

    initialize({"DATABASE_URL": "", "DATABASE_PATH": str(tmp)})
    lite = sqlite3.connect(tmp)
    lite.execute("PRAGMA foreign_keys=OFF")
    lite_tables = {r[0] for r in lite.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    for table in lite_tables:  # começa vazio: só o que veio do Supabase
        lite.execute(f'DELETE FROM "{table}"')
    with psycopg.connect(url, autocommit=True, connect_timeout=15, prepare_threshold=None, row_factory=dict_row,
                         **tls_options({"DATABASE_SSLMODE": os.getenv("DATABASE_SSLMODE", "require")})) as pg:
        pg.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        with pg.transaction():
            pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            tables = [r["tablename"] for r in pg.execute("SELECT tablename FROM pg_tables WHERE schemaname=%s ORDER BY tablename", (schema,))]
            missing = [t for t in tables if t not in lite_tables]
            if missing:
                raise SystemExit("Tabelas que o SQLite não tem (nada foi trocado): " + ", ".join(missing))
            for table in tables:
                pg_cols = [r["column_name"] for r in pg.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position", (schema, table))]
                lite_cols = {r[1] for r in lite.execute(f'PRAGMA table_info("{table}")')}
                lost = [c for c in pg_cols if c not in lite_cols]
                if lost:
                    raise SystemExit(f"Colunas de {table} que o SQLite não tem (nada foi trocado): " + ", ".join(lost))
                names = ",".join(f'"{c}"' for c in pg_cols)
                insert = f'INSERT INTO "{table}" ({names}) VALUES ({",".join("?" * len(pg_cols))})'
                cursor = pg.cursor(row_factory=tuple_row)
                cursor.execute(sql.SQL("SELECT {} FROM {}").format(sql.SQL(",").join(map(sql.Identifier, pg_cols)), sql.Identifier(table)))
                total = 0
                while batch := cursor.fetchmany(500):
                    rows = []
                    for row in batch:
                        values = [plain(v) for v in row]
                        if photo is not None:
                            values = [photo.sub(swap, v) if isinstance(v, str) else v for v in values]
                        rows.append(values)
                    lite.executemany(insert, rows)
                    total += len(rows)
                counts[table] = total
    lite.commit()
    for table, total in counts.items():
        got = lite.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        if got != total:
            raise SystemExit(f"Contagem diferente em {table}: Supabase {total}, disco {got}. Nada foi trocado.")
    check = lite.execute("PRAGMA integrity_check").fetchone()[0]
    if check != "ok":
        raise SystemExit("O SQLite novo não passou na conferência: " + check)
    orphans = len(lite.execute("PRAGMA foreign_key_check").fetchall())
    lite.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    lite.close()
    return counts, wanted, orphans


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--to", default=os.getenv("DATABASE_PATH", "/data/seucomercio.sqlite3"))
    parser.add_argument("--uploads", default=os.getenv("UPLOAD_DIR", "/data/uploads"))
    parser.add_argument("--force", action="store_true", help="substitui um banco que já exista no destino")
    parser.add_argument("--ignore-missing-photos", action="store_true")
    args = parser.parse_args()

    url, schema = os.environ.get("DATABASE_URL", ""), os.getenv("DATABASE_SCHEMA", "seucomercio")
    public = os.getenv("STORAGE_PUBLIC_URL", "").rstrip("/")
    if not url:
        raise SystemExit("DATABASE_URL vazio: rode no serviço que ainda usa o Supabase.")
    if not SCHEMA_NAME.fullmatch(schema):
        raise SystemExit("DATABASE_SCHEMA inválido.")
    target, uploads = Path(args.to), Path(args.uploads)
    if target.exists() and not args.force:
        raise SystemExit(f"{target} já existe. Use --force para substituir.")
    target.parent.mkdir(parents=True, exist_ok=True)
    uploads.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".copiando")
    for leftover in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
        leftover.unlink(missing_ok=True)

    photo = re.compile(re.escape(public) + r"/\d+/([a-f0-9]{32}\.webp)") if public else None
    counts, wanted, orphans = copy_database(url, schema, tmp, photo)
    print(f"Banco copiado: {len(counts)} tabelas, {sum(counts.values())} linhas.")
    for table, total in sorted(counts.items()):
        if total:
            print(f"  {table}: {total}")
    if orphans:
        print(f"Aviso: {orphans} referências sem par (já existiam no Supabase).")

    failed = []
    for name, link in sorted(wanted.items()):
        path = uploads / name
        if path.exists():
            continue
        try:
            body = fetch_photo(link)
            part = path.with_name(name + ".parte")
            part.write_bytes(body)
            part.replace(path)
        except Exception as error:  # noqa: BLE001 (relata e segue; decide no fim)
            failed.append(f"{name} ({type(error).__name__})")
    print(f"Fotos: {len(wanted)} no banco, {len(wanted) - len(failed)} no disco.")
    if failed:
        print("Fotos que não baixaram: " + ", ".join(failed))
        if not args.ignore_missing_photos:
            tmp.unlink(missing_ok=True)
            raise SystemExit("Nada foi trocado. Tente de novo ou use --ignore-missing-photos.")
    if public:
        lite = sqlite3.connect(tmp)
        left = 0
        for (table,) in lite.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
            for (col, kind) in [(r[1], r[2]) for r in lite.execute(f'PRAGMA table_info("{table}")')]:
                if "TEXT" in (kind or "").upper():
                    left += lite.execute(f'SELECT COUNT(*) FROM "{table}" WHERE "{col}" LIKE ?', ("%" + public + "%",)).fetchone()[0]
        lite.close()
        if left:
            print(f"Aviso: {left} campos ainda apontam para o Storage do Supabase (formato diferente de foto de produto).")

    tmp.replace(target)
    if os.name != "nt" and os.geteuid() == 0:  # Shell como root: o site roda como commerce
        for path in [target.parent, target, uploads, *uploads.iterdir()]:
            os.chown(path, APP_UID, APP_UID)
    print(f"Pronto: {target}. Agora ligue DATA_ON_DISK=1 no serviço.")


if __name__ == "__main__":
    main()
