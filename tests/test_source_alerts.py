import json

from jobagent import cli
from jobagent.source_alerts import source_alerts, zero_sources
from jobagent.web.store import Store

Z = ": 0 jobs (check layout)"


def test_zero_sources_reads_only_the_layout_note() -> None:
    notes = ["Canva" + Z, "arc_dev: backend-developer" + Z, "x: truncated at 5 pages"]
    assert zero_sources(notes) == {"Canva", "arc_dev: backend-developer"}


def test_broken_needs_the_note_in_each_of_the_last_three_runs() -> None:
    runs = [["Canva" + Z, "Acme" + Z], ["Canva" + Z], ["Canva" + Z, "Acme" + Z], []]
    assert source_alerts(runs) == {"broken": ["Canva"], "zero_latest": ["Acme", "Canva"]}


def test_fewer_runs_than_the_streak_alerts_nothing() -> None:
    assert source_alerts([["Canva" + Z], ["Canva" + Z]]) == {
        "broken": [], "zero_latest": ["Canva"],
    }  # fmt: skip
    assert source_alerts([]) == {"broken": [], "zero_latest": []}


def test_cli_reads_done_runs_newest_first(tmp_path, monkeypatch, capsys) -> None:
    db = tmp_path / "jobs.db"
    st = Store(db)
    for status, notes in [
        ("done", ["Canva" + Z, "Acme" + Z]),
        ("done", ["Canva" + Z]),
        ("failed", []),  # a failed run doesn't break the streak
        ("done", ["Canva" + Z]),
    ]:
        rid = st.start_run()
        st.finish_run(rid, status, "", {"notes": notes})
    st.close()

    class S:
        db_path = db

    assert cli.source_alerts_cmd(S()) == 0  # type: ignore[arg-type]
    assert json.loads(capsys.readouterr().out) == {"broken": ["Canva"], "zero_latest": ["Canva"]}
