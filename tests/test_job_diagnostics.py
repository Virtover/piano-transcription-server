import sqlite3
import sys
import time
import types
from pathlib import Path

import pytest

from app import main
from app.worker import tasks


@pytest.fixture
def worker(api_context):
    client, settings, billing = api_context
    settings.billing.providers = ["google_play"]
    settings.billing.products = {"starter": 10}
    billing.credit_purchase("user", "starter", "token", "order")
    return client, settings, billing


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def diagnostics(settings, job_id):
    connection = sqlite3.connect(settings.database.path)
    connection.row_factory = sqlite3.Row
    try:
        row = connection.execute("SELECT * FROM job_diagnostics WHERE job_id = ?", (job_id,)).fetchone()
        return dict(row) if row else None
    finally:
        connection.close()


def install_pipeline(monkeypatch, transcribe_source):
    module = types.ModuleType("app.transcription.pipeline")
    module.transcribe_source = transcribe_source
    monkeypatch.setitem(sys.modules, "app.transcription.pipeline", module)


def submit(client, token="user"):
    response = client.post("/api/transcriptions", headers=auth(token), json={"source_url": "https://example.com/video"})
    assert response.status_code == 202
    return response.json()["job_id"]


def test_queued_job_is_recorded(worker):
    client, settings, _ = worker

    job_id = submit(client)

    record = diagnostics(settings, job_id)
    assert record["status"] == "queued"
    assert record["user_id"] == "user"
    assert record["source"] == "url"
    assert record["source_url"] == "https://example.com/video"
    assert record["duration_seconds"] == 130.0
    assert record["cost_minutes"] == 2
    assert record["backend"] == "local"
    assert record["started_at"] is None
    assert record["finished_at"] is None


def test_failed_job_keeps_its_error_after_the_redis_job_expires(worker, monkeypatch):
    client, settings, _ = worker
    job_id = submit(client)

    def transcribe_source(**kwargs):
        raise RuntimeError("download failed")

    install_pipeline(monkeypatch, transcribe_source)
    tasks.transcribe_job.fn(job_id, "https://example.com/video")
    tasks.redis.delete(tasks.job_key(job_id))

    record = diagnostics(settings, job_id)
    assert record["status"] == "failed"
    # Diagnostics keep the full error for operators; users see a plain message.
    assert record["error"] == "RuntimeError: download failed"
    assert record["started_at"] is not None
    assert record["finished_at"] >= record["started_at"]


def test_completed_job_is_recorded(worker, monkeypatch):
    client, settings, _ = worker
    job_id = submit(client)

    def transcribe_source(output_dir, **kwargs):
        midi = output_dir / "transcription.mid"
        midi.write_bytes(b"MThd")
        return midi

    install_pipeline(monkeypatch, transcribe_source)
    tasks.transcribe_job.fn(job_id, "https://example.com/video")

    record = diagnostics(settings, job_id)
    assert record["status"] == "completed"
    assert record["error"] is None
    assert record["finished_at"] is not None


def test_cancelled_job_is_recorded(worker):
    client, settings, _ = worker
    job_id = submit(client)

    assert client.delete(f"/api/transcriptions/{job_id}", headers=auth("user")).status_code == 200

    record = diagnostics(settings, job_id)
    assert record["status"] == "cancelled"
    assert record["finished_at"] is not None


def test_restart_failure_is_recorded(worker):
    client, settings, _ = worker
    job_id = submit(client)
    # Its last attempt; an earlier one is queued again, as below.
    tasks.redis.hset(tasks.job_key(job_id), mapping={"status": "processing", "attempt": settings.jobs.max_attempts})

    tasks.recover_active_jobs("Transcription interrupted because the server restarted")

    record = diagnostics(settings, job_id)
    assert record["status"] == "failed"
    assert record["error"] == "Transcription interrupted because the server restarted"


def test_a_job_queued_again_after_a_restart_is_recorded(worker, monkeypatch):
    client, settings, _ = worker
    job_id = submit(client)
    monkeypatch.setattr(tasks, "send_job", lambda *arguments, **options: None)
    tasks.redis.hset(tasks.job_key(job_id), "status", "processing")

    tasks.recover_active_jobs("Transcription interrupted because the server restarted")

    assert diagnostics(settings, job_id)["status"] == "queued"


def test_recording_errors_do_not_fail_the_job(worker, monkeypatch):
    client, _, billing = worker

    def broken(*args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(billing, "record_job", broken)

    submit(client)


def test_account_deletion_removes_diagnostics(worker):
    client, settings, billing = worker
    billing.credit_purchase("other", "starter", "other-token", "other-order")
    mine = submit(client, "user")
    theirs = submit(client, "other")

    assert client.delete("/api/account", headers=auth("user")).status_code == 204

    assert diagnostics(settings, mine) is None
    assert diagnostics(settings, theirs) is not None


def test_backup_prunes_old_diagnostics_and_contains_the_rest(worker):
    client, settings, billing = worker
    settings.jobs.diagnostics_retention = "1d"
    old = submit(client)
    recent = submit(client)
    with sqlite3.connect(settings.database.path) as connection:
        connection.execute(
            "UPDATE job_diagnostics SET created_at = ? WHERE job_id = ?",
            (int(time.time()) - 2 * 24 * 60 * 60, old),
        )

    main.run_billing_backup()

    assert diagnostics(settings, old) is None
    [backup] = list(Path(settings.database.backup_dir).glob("billing-*.sqlite3"))
    connection = sqlite3.connect(backup)
    try:
        assert connection.execute("SELECT job_id FROM job_diagnostics").fetchall() == [(recent,)]
    finally:
        connection.close()


def test_diagnostics_retention_default(api_context):
    _, settings, _ = api_context

    assert settings.jobs.diagnostics_retention == 30 * 24 * 60 * 60


# --- ensemble jobs (stored as arrangements) -----------------------------------------------------------

@pytest.mark.parametrize(("fields", "mode"), [({}, "transcription"), ({"mode": "arrangement", "style": "level1"}, "arrangement")])
def test_the_job_record_stores_the_mode_as_before(worker, monkeypatch, fields, mode):
    client, settings, _ = worker
    settings.worker.ensemble = True
    monkeypatch.setattr(tasks.ensemble_job, "send", lambda *args, **kwargs: None)

    response = client.post("/api/transcriptions", headers=auth("user"), json={"source_url": "https://example.com/video", **fields})

    assert diagnostics(settings, response.json()["job_id"])["mode"] == mode


def test_a_database_without_the_mode_column_gets_it_on_the_next_start(tmp_path):
    from app.billing import Billing

    path = str(tmp_path / "old.sqlite3")
    with Billing(path)._connect():
        pass
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE job_diagnostics DROP COLUMN mode")
        connection.execute(
            "INSERT INTO job_diagnostics (job_id, source, status, outsourced, created_at, updated_at) "
            "VALUES ('old', 'url', 'completed', 0, 1, 1)"
        )
        assert "mode" not in {row[1] for row in connection.execute("PRAGMA table_info(job_diagnostics)")}

    billing = Billing(path)
    # Starting again changes nothing.
    with Billing(path)._connect():
        pass

    [old] = billing.read("SELECT job_id, mode FROM job_diagnostics")
    assert (old["job_id"], old["mode"]) == ("old", None)
    billing.record_job("new", {"status": "queued", "mode": "arrangement"})
    billing.record_job("old", {"status": "completed"})
    modes = {row["job_id"]: row["mode"] for row in billing.read("SELECT job_id, mode FROM job_diagnostics")}
    # A job recorded again takes the mode of its Redis job.
    assert modes == {"old": "transcription", "new": "arrangement"}
