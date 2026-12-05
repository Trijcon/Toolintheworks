"""The acceptance command: what it passes on, prints, writes and cleans up.

The suite itself needs real browsers (tests/test_sessions_live.py); here it
is a stand-in that records what it was given.
"""

import json

import pytest

from app import cli


@pytest.fixture
def suite(monkeypatch):
    import browser.acceptance as acceptance

    calls = []

    async def stand_in(store, **kwargs):
        calls.append(kwargs)
        return acceptance.summarize({"runs": [
            {"scenario": "fresh session", "phase": "run", "status": "failed",
             "completed": False, "duration_s": 4.0, "human_interventions": 0,
             "steps": {}, "steps_rerun": []},
        ]}) | {"site": "http://127.0.0.1:1", "trust_gate_s": kwargs["login_min_age_s"],
               "repeat": kwargs["repeat"], "ages": list(kwargs["ages"])}

    monkeypatch.setattr(acceptance, "run_acceptance_suite", stand_in)
    return calls


def test_the_command_passes_its_settings_on_and_prints_the_table(
        tmp_path, monkeypatch, suite, capsys):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))     # work dirs land here
    out = tmp_path / "results.json"

    code = cli.main(["acceptance", "--repeat", "2", "--ages", "1,7", "--gate", "0.5",
                     "--no-crash", "--json", str(out)])

    assert code == 0
    [given] = suite
    assert given["repeat"] == 2 and given["ages"] == (1.0, 7.0)
    assert given["login_min_age_s"] == 0.5 and given["crash_command"] is None
    assert given["headless"] is True
    assert given["db_path"].endswith("runs.db")
    text = capsys.readouterr().out
    assert "Acceptance - http://127.0.0.1:1" in text and "fresh session" in text
    assert "Scenarios: 1 - ended completed 0, failed 1, blocked 0" in text
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["summary"]["runs"] == 1 and saved["ages"] == [1.0, 7.0]
    assert [p.name for p in tmp_path.iterdir()] == ["results.json"]   # the rest is gone


def test_a_working_directory_that_was_named_is_kept(tmp_path, suite, capsys):
    work = tmp_path / "work"

    code = cli.main(["acceptance", "--headed", "--work", str(work), "--repeat", "1"])

    assert code == 0 and suite[0]["headless"] is False and suite[0]["crash_command"]
    assert (work / "runs.db").exists() and (work / "profiles").is_dir()
    assert f"Working directory: {work}" in capsys.readouterr().out


def test_a_failing_suite_exits_nonzero_and_still_cleans_up(tmp_path, monkeypatch, capsys):
    import browser.acceptance as acceptance

    async def broken(store, **kwargs):
        raise RuntimeError("no browser here")

    monkeypatch.setattr(acceptance, "run_acceptance_suite", broken)
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))

    assert cli.main(["acceptance"]) == 1
    assert "acceptance: RuntimeError: no browser here" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("arguments", [["--repeat", "0"], ["--ages", "soon"]])
def test_impossible_settings_are_refused_before_anything_runs(tmp_path, suite, capsys,
                                                              arguments):
    assert cli.main(["acceptance", *arguments]) == 2
    assert suite == [] and capsys.readouterr().err.startswith("acceptance:")
