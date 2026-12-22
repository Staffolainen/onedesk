"""
Tests for the backup: every table is in it, it restores, and only admins get it.
All data is made up.
"""
import hashlib
import io
import json
import zipfile
from datetime import date, datetime

import pytest
from sqlalchemy import Boolean, Date, DateTime, Float, Integer, func, select
from werkzeug.security import generate_password_hash

import app as app_module
from backup import LEGACY_KEYS, table_key
from models import Employee, User

FAKE_PERSONNUMMER = "199001012384"
ROWS_PER_TABLE = 3


@pytest.fixture(autouse=True)
def upload_roots(tmp_path, monkeypatch):
    """Temporary upload folders, so a test never reads real files."""
    receipts, instance = tmp_path / "receipts", tmp_path / "instance"
    (instance / "supplier").mkdir(parents=True)
    receipts.mkdir()
    (receipts / "kvitto_å.jpg").write_bytes(b"made-up receipt")
    (instance / "supplier" / "faktura.pdf").write_bytes(b"made-up invoice")
    monkeypatch.setattr(app_module, "_upload_roots", lambda: [
        ("static/uploads", str(receipts)), ("instance/uploads", str(instance))])


@pytest.fixture
def audit_lines(monkeypatch):
    lines = []
    monkeypatch.setattr(app_module._audit_logger, "info", lines.append)
    return lines


def _fake_value(column, n):
    if column.foreign_keys:
        return n
    if column.name == "personnummer":
        return FAKE_PERSONNUMMER
    if isinstance(column.type, Boolean):
        return n % 2 == 0
    if isinstance(column.type, DateTime):
        return datetime(2026, 1, n, 12, 30, 15, 123456)
    if isinstance(column.type, Date):
        return date(2026, 2, n)
    if isinstance(column.type, Integer):
        return n
    if isinstance(column.type, Float):
        return n + 0.25
    return f"å{n}"[:column.type.length]


def _fill_every_table(db):
    """Rows 1..3 in every table, every column set. The admin user is already row 1."""
    for table in db.metadata.sorted_tables:
        first = db.session.execute(select(func.count()).select_from(table)).scalar() + 1
        for n in range(first, ROWS_PER_TABLE + 1):
            values = {c.name: _fake_value(c, n) for c in table.columns}
            db.session.execute(table.insert().values(**values))
    db.session.commit()


def _dump(db):
    db.session.rollback()
    return {t.name: [tuple(r) for r in db.session.execute(select(t).order_by(*t.primary_key.columns))]
            for t in db.metadata.sorted_tables}


def _restore(client, payload):
    body = json.dumps(payload).encode()
    return client.post("/settings/restore", data={"backup_file": (io.BytesIO(body), "b.json")},
                       content_type="multipart/form-data", follow_redirects=True)


def _login_employee(db, client):
    db.session.add(User(username="anna", role="employee", active=True,
                        password_hash=generate_password_hash("x")))
    db.session.commit()
    user_id = User.query.filter_by(username="anna").one().id
    with client.session_transaction() as s:
        s["_user_id"] = str(user_id)
        s["_fresh"] = True


def test_backup_contains_every_table_with_the_right_count(auth_client, db):
    _fill_every_table(db)
    payload = json.loads(auth_client.get("/settings/backup").data)

    assert payload["version"] == 2
    for table in db.metadata.tables.values():
        key = table_key(table)
        expected = db.session.execute(select(func.count()).select_from(table)).scalar()
        assert expected == ROWS_PER_TABLE, table.name
        assert len(payload["data"][key]) == expected, table.name
        assert payload["tables"][key] == expected, table.name
        assert set(payload["data"][key][0]) == {c.name for c in table.columns}
    assert len(payload["tables"]) == len(payload["data"]) == len(db.metadata.tables)


def test_a_new_association_table_is_included(auth_client, db):
    table = db.Table("zz_new_link",
                     db.Column("client_id", db.ForeignKey("client.id"), primary_key=True),
                     db.Column("user_id", db.ForeignKey("user.id"), primary_key=True))
    try:
        table.create(db.engine)
        payload = json.loads(auth_client.get("/settings/backup").data)
        assert payload["tables"]["zz_new_link"] == 0
    finally:
        table.drop(db.engine)
        db.metadata.remove(table)


def test_version_1_keys_are_unchanged(auth_client):
    payload = json.loads(auth_client.get("/settings/backup").data)
    assert set(LEGACY_KEYS.values()) == {
        "clients", "internal_codes", "projects", "purchase_orders", "po_hour_types", "invoices",
        "time_entries", "expenses", "mileage_entries", "settings", "users"}
    assert set(LEGACY_KEYS.values()) <= set(payload["data"])


def test_version_2_round_trip(auth_client, db):
    _fill_every_table(db)
    before = _dump(db)
    payload = json.loads(auth_client.get("/settings/backup").data)

    for table in reversed(db.metadata.sorted_tables):
        if table.name != "user":
            db.session.execute(table.delete())
    db.session.commit()

    assert "Databasen återställd" in _restore(auth_client, payload).get_data(as_text=True)
    assert _dump(db) == before


def test_version_1_restore_still_works(auth_client, db):
    _fill_every_table(db)
    before = _dump(db)
    v2 = json.loads(auth_client.get("/settings/backup").data)
    v1 = {"version": 1, "exported_at": v2["exported_at"],
          "data": {key: v2["data"][key] for key in LEGACY_KEYS.values()}}

    db.session.execute(db.metadata.tables["time_entry"].delete())
    db.session.execute(db.metadata.tables["client"].update().values(name="Changed"))
    db.session.commit()

    assert "Databasen återställd" in _restore(auth_client, v1).get_data(as_text=True)
    # The 11 tables are back, and the ones version 1 never had are untouched.
    assert _dump(db) == before


@pytest.mark.parametrize("damage", [
    lambda p: p["data"]["payslip"].pop(),
    lambda p: p["data"].pop("employee"),
    lambda p: p["data"].update(mystery=[]),
    lambda p: p.pop("tables"),
    lambda p: p.update(version=3),
])
def test_damaged_backup_is_refused_and_changes_nothing(auth_client, db, damage):
    _fill_every_table(db)
    before = _dump(db)
    payload = json.loads(auth_client.get("/settings/backup").data)
    damage(payload)
    assert "Restore failed" in _restore(auth_client, payload).get_data(as_text=True)
    assert _dump(db) == before


def test_failed_restore_rolls_back_without_showing_row_data(auth_client, db):
    _fill_every_table(db)
    before = _dump(db)
    payload = json.loads(auth_client.get("/settings/backup").data)
    payload["data"]["employee"][1]["id"] = payload["data"]["employee"][0]["id"]
    html = _restore(auth_client, payload).get_data(as_text=True)
    assert "employee: IntegrityError" in html
    assert FAKE_PERSONNUMMER not in html
    assert _dump(db) == before


def test_file_list_and_zip(auth_client):
    listed = json.loads(auth_client.get("/settings/backup").data)["files"]
    assert [f["path"] for f in listed] == ["static/uploads/kvitto_å.jpg",
                                           "instance/uploads/supplier/faktura.pdf"]

    r = auth_client.get("/settings/backup?files=1")
    assert r.mimetype == "application/zip"
    with zipfile.ZipFile(io.BytesIO(r.data)) as archive:
        payload = json.loads(archive.read("backup.json"))
        assert payload["files"] == listed
        assert set(archive.namelist()) == {"backup.json"} | {f["path"] for f in listed}
        for f in listed:
            content = archive.read(f["path"])
            assert (len(content), hashlib.sha256(content).hexdigest()) == (f["size"], f["sha256"])


def test_employee_is_refused(client, db, audit_lines):
    _login_employee(db, client)
    assert client.get("/settings").status_code == 200   # logged in, but not an admin
    assert client.get("/settings/backup").status_code == 403
    assert client.get("/settings/backup?files=1").status_code == 403
    assert _restore(client, {"version": 1, "data": {}}).status_code == 403
    assert "/settings/backup" not in client.get("/settings").get_data(as_text=True)
    assert not audit_lines


def test_anonymous_is_sent_to_login(client):
    r = client.get("/settings/backup")
    assert r.status_code == 302 and "login" in r.headers["Location"]


def test_every_download_is_logged_with_who_and_no_row_data(auth_client, db, audit_lines):
    db.session.add(Employee(first_name="Test", last_name="Testsson", personnummer=FAKE_PERSONNUMMER))
    db.session.commit()
    auth_client.get("/settings/backup")
    auth_client.get("/settings/backup?files=1")
    assert len(audit_lines) == 2
    assert all("backup_downloaded" in line and "user_id=1" in line for line in audit_lines)
    assert "format=json" in audit_lines[0] and "format=zip" in audit_lines[1]
    assert FAKE_PERSONNUMMER not in "".join(audit_lines)
