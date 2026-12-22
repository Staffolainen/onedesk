"""Full export and restore of the database, plus the uploaded files.

The table list comes from ``db.metadata.sorted_tables``, never from a handwritten
list, so a new table (association tables included) is part of the backup from the
day it is added to models.py.

Format, version 2:
    version, exported_at
    tables   {key: row count}, lets the receiver verify that everything arrived
    files    [{path, size, sha256}], every uploaded file; path = its name in the zip
    data     {key: [row, ...]}
Version 1 had only the 11 tables in LEGACY_KEYS, and neither ``tables`` nor ``files``.
"""
import hashlib
import json
import os
import zipfile
from datetime import date, datetime

from sqlalchemy import Date, DateTime, select

from models import db

BACKUP_VERSION = 2

# Table name -> key for the tables in version 1. Every other table uses its own name.
LEGACY_KEYS = {
    "client": "clients",
    "internal_code": "internal_codes",
    "project": "projects",
    "purchase_order": "purchase_orders",
    "po_hour_type": "po_hour_types",
    "invoice": "invoices",
    "time_entry": "time_entries",
    "expense": "expenses",
    "mileage_entry": "mileage_entries",
    "settings": "settings",
    "user": "users",
}


class BackupError(Exception):
    """The backup can't be restored. The message never contains row data."""


def table_key(table):
    return LEGACY_KEYS.get(table.name, table.name)


# ── Export ────────────────────────────────────────────────────────────────────

def _to_json(value):
    return value.isoformat() if isinstance(value, (datetime, date)) else value


def export_tables():
    """Every row of every table as {key: [row, ...]}, read from one snapshot."""
    data = {}
    with db.engine.connect() as conn:
        if conn.dialect.name == "sqlite":
            # pysqlite opens no transaction for SELECTs; without this a write between
            # two tables could give a payslip without its lines.
            conn.exec_driver_sql("BEGIN")
        for table in db.metadata.sorted_tables:
            rows = conn.execute(select(table).order_by(*table.primary_key.columns))
            data[table_key(table)] = [
                {name: _to_json(value) for name, value in row.items()}
                for row in rows.mappings()
            ]
    return data


def export_files(roots, archive=None):
    """List every file under roots, and add it to the open zip if one is given.

    roots is [(name in the backup, folder on disk)]. Each file is read once, so the
    checksum always describes exactly the bytes that went into the zip.
    """
    listing = []
    for prefix, folder in roots:
        for current, dirs, names in os.walk(folder):
            dirs.sort()
            for name in sorted(names):
                full = os.path.join(current, name)
                if os.path.islink(full):
                    continue
                try:
                    with open(full, "rb") as fh:
                        content = fh.read()   # uploads are capped at 16 MB each
                except FileNotFoundError:
                    continue   # deleted in the app since os.walk listed it
                relative = os.path.relpath(full, folder).replace(os.sep, "/")
                path = f"{prefix}/{relative}"
                if archive is not None:
                    archive.writestr(path, content)
                listing.append({
                    "path": path,
                    "size": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                })
    return listing


def write_backup(out, roots, with_files=False):
    """Write a backup to the binary file ``out``: JSON, or a zip with the files.

    Returns the payload's summary: {"tables": {key: count}, "files": [...]}.
    """
    data = export_tables()
    tables = {key: len(rows) for key, rows in data.items()}

    def as_json(files):
        payload = {
            "version": BACKUP_VERSION,
            "exported_at": datetime.utcnow().isoformat(),
            "tables": tables,
            "files": files,
            "data": data,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")

    if with_files:
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
            files = export_files(roots, archive)
            archive.writestr("backup.json", as_json(files))
    else:
        files = export_files(roots)
        out.write(as_json(files))
    return {"tables": tables, "files": files}


# ── Restore ───────────────────────────────────────────────────────────────────

def _from_json(column, value):
    if value is None or not isinstance(value, str):
        return value
    if isinstance(column.type, DateTime):
        return datetime.fromisoformat(value)
    if isinstance(column.type, Date):
        return date.fromisoformat(value)
    return value


def _rows_to_restore(payload):
    """Validate the payload and return {key: rows} for the tables to replace."""
    if not isinstance(payload, dict) or payload.get("version") not in (1, BACKUP_VERSION):
        raise BackupError("Okänd backup-version / Unknown backup version")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise BackupError("Filen saknar data / The file has no data")

    if payload["version"] == 1:
        # Version 1 always replaces exactly its 11 tables; an absent one was empty.
        return {key: data.get(key, []) for key in LEGACY_KEYS.values()}

    known = {table_key(t) for t in db.metadata.sorted_tables}
    unknown = sorted(set(data) - known)
    if unknown:
        raise BackupError(f"Okända tabeller / Unknown tables: {', '.join(unknown)}")
    if payload.get("tables") != {key: len(rows) for key, rows in data.items()}:
        raise BackupError("Antalet rader stämmer inte, filen är ofullständig / "
                          "Row counts don't match, the file is incomplete")
    return data


def restore_tables(payload):
    """Replace the tables in the payload with its rows, original ids included.

    Tables that the backup doesn't contain are left alone. The caller commits, or
    rolls back on any exception.
    """
    data = _rows_to_restore(payload)
    tables = [t for t in db.metadata.sorted_tables if table_key(t) in data]

    for table in reversed(tables):   # children first
        db.session.execute(table.delete())
    for table in tables:             # parents first
        try:
            for row in data[table_key(table)]:
                values = {name: _from_json(table.columns[name], value)
                          for name, value in row.items()}
                db.session.execute(table.insert().values(**values))
        except Exception as e:
            # Database errors quote the row, which may hold a personnummer or a bank
            # account, so only the table and the kind of error are passed on.
            raise BackupError(f"{table.name}: {type(e).__name__}") from None
