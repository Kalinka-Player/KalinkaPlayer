"""Runs on the streamer, in the server's own environment: prints every
database's health and contents, and the saved settings, as one JSON document.

It changes nothing. Databases are read from a copy taken with SQLite's backup,
so a server at work is neither blocked nor caught mid-write. Credentials leave
as salted hashes: enough to tell whether one is still the same.
"""

import contextlib
import hashlib
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

STATE_DIR = Path("/var/lib/kalinka")
CONFIG = Path("/etc/kalinka/kalinka_conf.cfg")
#: Downloaded, 2.2 GB as published, and nobody's own data.
MUSICBRAINZ_COPY = "musicbrainz.db"


def load_vector_tables(connection):
    """Without sqlite-vec's tables, which only Smart Search brings, there is nothing to load."""
    try:
        import sqlite_vec
    except ImportError:
        return
    connection.enable_load_extension(True)
    sqlite_vec.load(connection)
    connection.enable_load_extension(False)


def plain(value):
    if isinstance(value, bytes):
        return f"blob:{len(value)}:{hashlib.sha256(value).hexdigest()[:16]}"
    return value


def read_table(connection, name):
    columns = connection.execute(f'PRAGMA table_info("{name}")').fetchall()
    key = [column[1] for column in sorted(columns, key=lambda c: c[5]) if column[5]]
    rows = [[plain(value) for value in row] for row in connection.execute(f'SELECT * FROM "{name}"')]
    return {"columns": [column[1] for column in columns], "key": key, "rows": rows}


def read_database(path):
    with tempfile.TemporaryDirectory(dir="/var/tmp") as directory:
        copy = Path(directory) / path.name
        with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as source:
            with contextlib.closing(sqlite3.connect(copy)) as target:
                source.backup(target)
        with contextlib.closing(sqlite3.connect(copy)) as connection:
            load_vector_tables(connection)
            objects = connection.execute("SELECT type, name, sql FROM sqlite_master").fetchall()
            virtual = [name for kind, name, sql in objects
                       if kind == "table" and sql.upper().startswith("CREATE VIRTUAL TABLE")]
            shadows = {name for kind, name, _ in objects
                       if kind == "table" and any(name.startswith(f"{table}_") for table in virtual)}
            tables = [name for kind, name, _ in objects if kind == "table"
                      and name not in virtual and name not in shadows and not name.startswith("sqlite_")]
            return {
                "integrity": [row[0] for row in connection.execute("PRAGMA integrity_check")],
                "foreign_keys": [list(row[:3]) for row in connection.execute("PRAGMA foreign_key_check")],
                "indexes": sorted(name for kind, name, sql in objects if kind == "index" and sql),
                "virtual_tables": {name: connection.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                                   for name in virtual},
                "tables": {name: read_table(connection, name) for name in tables},
            }


def read_saved_settings(salt):
    # load_overrides would also rewrite a file from an older version.
    from kalinka_server.config_overrides import read_settings
    from kalinka_server.credential_names import is_credential_name
    from kalinka_server.device_secrets import unseal

    def hide(name, value):
        if isinstance(value, dict):
            return {key: hide(key, inner) for key, inner in value.items()}
        if isinstance(value, list):
            return [hide(name, inner) for inner in value]
        if value and is_credential_name(name, False):
            return "secret:" + hashlib.sha256((salt + str(value)).encode()).hexdigest()[:16]
        return value

    if not CONFIG.exists():
        return {}
    values, _ = unseal(CONFIG, read_settings(CONFIG))
    return {path: hide(path.rsplit(".", 1)[-1], value) for path, value in values.items()}


def main():
    salt = (STATE_DIR / "server_id").read_text().strip()
    files = {}
    for name in ("kalinka_state.json", "renderers.json"):
        path = STATE_DIR / name
        files[name] = json.loads(path.read_text()) if path.exists() else None
    json.dump(
        {
            "server_id": salt,
            "databases": {str(path.relative_to(STATE_DIR)): read_database(path)
                          for path in sorted(STATE_DIR.rglob("*.db")) if path.name != MUSICBRAINZ_COPY},
            "settings": read_saved_settings(salt),
            "files": files,
        },
        sys.stdout,
        ensure_ascii=False,
    )


main()
