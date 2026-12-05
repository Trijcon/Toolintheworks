"""Tests for claims that cannot outlive their holder (real files, and a
real second process)."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from browser.exceptions import ProfileInUseError
from browser.locks import GRACE_S, FileLock

REPO = Path(__file__).resolve().parent.parent

HOLD = (
    "import sys, time\n"
    "from browser.locks import FileLock, ProfileInUseError\n"
    "lock = FileLock(sys.argv[1], label=\"profile 'x'\")\n"
    "try:\n"
    "    lock.acquire(purpose='from the other process')\n"
    "except ProfileInUseError as exc:\n"
    "    print('REFUSED: ' + str(exc), flush=True)\n"
    "else:\n"
    "    print('HELD', flush=True)\n"
    "    time.sleep(60)\n"
)


def other_process(lock_path: Path) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", HOLD, str(lock_path)],
                            cwd=REPO, stdout=subprocess.PIPE, text=True)


def test_one_holder_at_a_time_and_the_other_is_named(tmp_path):
    lock = FileLock(tmp_path / "p.lock", label="profile 'x'")
    lock.acquire(purpose="visit")
    other = FileLock(tmp_path / "p.lock", label="profile 'x'")

    with pytest.raises(ProfileInUseError) as excinfo:
        other.acquire()

    assert f"profile 'x' is in use by pid {os.getpid()}" in str(excinfo.value)
    assert "(visit)" in str(excinfo.value)
    assert lock.is_held and not other.is_held
    lock.release()
    assert not lock.is_held


def test_a_released_claim_is_free_and_says_who_holds_it_now(tmp_path):
    first = FileLock(tmp_path / "p.lock", label="profile 'x'")
    first.acquire(purpose="first")
    first.release()

    second = FileLock(tmp_path / "p.lock", label="profile 'x'")
    second.acquire(purpose="second")

    assert second.holder()["purpose"] == "second"
    assert second.holder()["pid"] == os.getpid()
    second.release()


def test_release_without_a_claim_is_harmless(tmp_path):
    lock = FileLock(tmp_path / "p.lock")
    lock.release()
    lock.acquire()
    lock.release()
    lock.release()


def test_a_held_claim_gets_the_grace_to_clear_before_it_is_reported(tmp_path):
    lock = FileLock(tmp_path / "p.lock")
    lock.acquire()
    other = FileLock(tmp_path / "p.lock")

    started = time.monotonic()
    with pytest.raises(ProfileInUseError):
        other.acquire()

    assert time.monotonic() - started >= GRACE_S * 0.9
    lock.release()


def test_the_holder_of_a_file_that_does_not_exist_is_unknown(tmp_path):
    assert FileLock(tmp_path / "none.lock").holder() is None


def test_another_process_is_refused_and_told_who_holds_the_claim(tmp_path):
    lock_path = tmp_path / "p.lock"
    lock = FileLock(lock_path, label="profile 'x'")
    lock.acquire(purpose="maintain")
    process = other_process(lock_path)
    try:
        said = process.stdout.readline()
    finally:
        process.kill()
        process.wait()
        lock.release()

    assert said.startswith("REFUSED: profile 'x' is in use by pid ")
    assert str(os.getpid()) in said and "(maintain)" in said


def test_the_claim_of_a_killed_holder_is_free_at_once(tmp_path):
    lock_path = tmp_path / "p.lock"
    process = other_process(lock_path)
    assert process.stdout.readline().strip() == "HELD"
    mine = FileLock(lock_path, label="profile 'x'")
    with pytest.raises(ProfileInUseError):
        mine.acquire()

    process.kill()
    process.wait()
    started = time.monotonic()
    mine.acquire(purpose="after the crash")

    assert time.monotonic() - started < 5      # nothing to clean up, nothing to wait for
    assert mine.holder()["purpose"] == "after the crash"
    mine.release()


def test_a_lock_object_holds_one_claim(tmp_path):
    lock = FileLock(tmp_path / "p.lock")
    lock.acquire()
    with pytest.raises(RuntimeError):
        lock.acquire()
    lock.release()
