"""Durable attempt records represent real initialization starts and outcomes."""
import sqlite3
import time
import uuid

import pytest
from pydantic import ValidationError

from backend.registry import connect, list_attempts, record_attempt_event
from backend.responses import TrainingAttempt


def test_started_attempt_without_terminal_event_is_reported_as_interrupted(tmp_path):
    path = tmp_path / "registry.sqlite"
    identity = uuid.uuid4().hex
    record_attempt_event(path, identity, "started", occurred_at=100.0)
    assert list_attempts(path) == [{
        "id": identity,
        "started_at": 100.0,
        "finished_at": None,
        "status": "interrupted",
        "category": None,
        "run_id": None,
    }]


@pytest.mark.parametrize("terminal,metadata,status", [
    ("completed", {"run_id": "a" * 32}, "completed"),
    ("failed", {"category": "execution"}, "failed"),
])
def test_attempt_events_survive_reopen_and_capture_real_terminal_state(tmp_path, terminal, metadata, status):
    path = tmp_path / "registry.sqlite"
    identity = uuid.uuid4().hex
    record_attempt_event(path, identity, "started", occurred_at=100.0)
    record_attempt_event(path, identity, terminal, occurred_at=101.0, **metadata)
    result = list_attempts(path)[0]
    assert result["id"] == identity
    assert result["started_at"] == 100.0 and result["finished_at"] == 101.0
    assert result["status"] == status
    assert result["run_id"] == metadata.get("run_id")
    assert result["category"] == metadata.get("category")
    TrainingAttempt.model_validate(result)


def test_attempt_journal_is_append_only_and_prevents_duplicate_or_orphan_events(tmp_path):
    path = tmp_path / "registry.sqlite"
    identity = uuid.uuid4().hex
    with pytest.raises(ValueError, match="unfinished attempt"):
        record_attempt_event(path, identity, "completed", run_id=uuid.uuid4().hex)
    record_attempt_event(path, identity, "started")
    record_attempt_event(path, identity, "completed", run_id=uuid.uuid4().hex)
    with pytest.raises(ValueError, match="already exists"):
        record_attempt_event(path, identity, "started")
    with pytest.raises(ValueError, match="unfinished attempt"):
        record_attempt_event(path, identity, "failed", category="execution")
    db = connect(path)
    try:
        for sql in (
            "DELETE FROM training_attempt_events",
            "UPDATE training_attempt_events SET event=event",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                db.execute(sql)
            db.rollback()
    finally:
        db.close()


@pytest.mark.parametrize("attempt_id,event,metadata", [
    ("bad", "started", {}),
    ("a" * 32, "running", {}),
    ("a" * 32, "started", {"category": "execution"}),
    ("a" * 32, "failed", {"category": "private traceback"}),
    ("a" * 32, "completed", {"run_id": "not-a-run"}),
    ("a" * 32, "completed", {}),
])
def test_invalid_attempt_metadata_fails_closed_before_storage(tmp_path, attempt_id, event, metadata):
    path = tmp_path / "registry.sqlite"
    with pytest.raises(ValueError):
        record_attempt_event(path, attempt_id, event, **metadata)
    assert not path.exists()


def test_attempt_reads_of_legacy_database_do_not_migrate_schema(tmp_path):
    path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE training_runs(id TEXT PRIMARY KEY,started_at REAL,completed_at REAL)")
    assert list_attempts(path) == []
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE name='training_attempt_events'").fetchone() is None


@pytest.mark.parametrize("limit", [0, -1, 101])
def test_attempt_history_limits_are_bounded(tmp_path, limit):
    with pytest.raises(ValueError):
        list_attempts(tmp_path / "missing.sqlite", limit)


@pytest.mark.parametrize("changes", [
    {"finished_at": 0.0},
    {"status": "interrupted", "finished_at": 2.0},
    {"status": "failed", "category": None},
    {"status": "completed", "category": "execution"},
    {"run_id": "not-a-run"},
])
def test_attempt_response_rejects_inconsistent_states(changes):
    fixture = {
        "id": "a" * 32,
        "started_at": 1.0,
        "finished_at": 2.0,
        "status": "completed",
        "category": None,
        "run_id": "b" * 32,
    }
    with pytest.raises(ValidationError):
        TrainingAttempt.model_validate({**fixture, **changes})


def test_repeated_attempts_keep_latest_bounded_order(tmp_path):
    path = tmp_path / "registry.sqlite"
    first, second = uuid.uuid4().hex, uuid.uuid4().hex
    record_attempt_event(path, first, "started", occurred_at=time.time() - 10)
    record_attempt_event(path, first, "completed", run_id=uuid.uuid4().hex)
    record_attempt_event(path, second, "started")
    assert [row["id"] for row in list_attempts(path, 1)] == [second]
