"""Tests for the fleet CLI: status and enqueue."""

import pytest

from fleet.__main__ import main
from fleet.jobs import JobSpec
from fleet.store import JobStore


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "fleet.db")


def test_status_empty_store(db_path, capsys):
    assert main(["status", db_path]) == 0
    out = capsys.readouterr().out
    assert "0 job(s)" in out


def test_status_shows_counts(db_path, capsys):
    store = JobStore(db_path)
    store.enqueue(JobSpec(kind="a"))
    job = store.claim_next()
    store.mark_done(job.id, None)
    store.enqueue(JobSpec(kind="b"))
    store.close()

    assert main(["status", db_path]) == 0
    out = capsys.readouterr().out
    assert "done" in out and "1" in out
    assert "2 job(s)" in out


def test_enqueue_adds_a_job(db_path, capsys):
    assert main(["enqueue", "check", db_path, "--payload", '{"n": 1}']) == 0
    store = JobStore(db_path)
    assert store.counts()["queued"] == 1
    job = store.claim_next()
    assert job.kind == "check"
    assert job.payload == {"n": 1}
    store.close()


def test_enqueue_rejects_bad_json(db_path):
    assert main(["enqueue", "check", db_path, "--payload", "{not json"]) == 1
