"""Tiered ranking (U14): cheap score on every found job, labels, AI judge on the top N."""

from __future__ import annotations

from typing import Any

import pytest

from jobagent.config import LLMSettings, Settings
from jobagent.db import Database, today_ist
from jobagent.index import HashingEmbedder
from jobagent.llm import FailingLLM, StubLLM
from jobagent.models import JobFilters, Posting
from jobagent.rank import (
    NO_VECTOR_SIM,
    Preferences,
    cheap_score,
    judge_top,
    median_sim,
    profile_ceiling,
    score_found,
)
from jobagent.web.store import Store

PROFILE = "AI engineer. I build LangGraph agents, RAG with pgvector, FastAPI and Python APIs."
GOOD = "Build LangGraph agents with RAG, pgvector, FastAPI and Python. Ship MCP servers."
BAD = "Maintain Java Spring and Kotlin services on Oracle. SAP ABAP a plus. Cobol mainframe."


class CountingEmbedder(HashingEmbedder):
    name = "fake-embedder"

    def __init__(self) -> None:
        super().__init__()
        self.texts: list[str] = []

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.texts += texts
        return super().embed(texts)


def job(i: int, description: str, **kw: Any) -> Posting:
    base: dict[str, Any] = {
        "source": "greenhouse", "url": f"https://x.example/{i}", "company": f"Co{i}",
        "title": f"AI Engineer {i}", "location": "Bengaluru",
        "description": f"{description} Ref {i}.",  # unique: no merge, no shared cache entry
    }  # fmt: skip
    return Posting.model_validate(base | kw)


def db_with(settings: Settings, postings: list[Posting], profile: str = PROFILE) -> Database:
    st = Store(settings.db_path)
    st.save_profile(summary=profile)
    st.close()
    db = Database(settings.db_path)
    db.upsert_many(postings)
    return db


def scores(db: Database) -> dict[int, tuple[int | None, str]]:
    rows = db.conn.execute("SELECT id, score, rank_reason FROM jobs").fetchall()
    return {r["id"]: (r["score"], r["rank_reason"]) for r in rows}


def test_profile_ceiling_follows_stack_overlap() -> None:
    high, why = profile_ceiling(PROFILE, GOOD, None, None)
    low, _ = profile_ceiling(PROFILE, BAD, None, None)
    assert high > low and "of" in why[0]
    capped, why = profile_ceiling(PROFILE, GOOD, 6, 2)
    assert capped < high and "years" in why[-1]
    # Owner's rule: a minimum of 3 fits, 4 or more is off-target (at most 2 of 5).
    assert profile_ceiling(PROFILE, GOOD, 3, 2)[0] == high
    assert profile_ceiling(PROFILE, GOOD, 4, 2)[0] == profile_ceiling(PROFILE, GOOD, 5, 2)[0] == 2


def test_jobs_without_a_vector_share_the_embedded_scale() -> None:
    # Before: no vector meant 0.75 x rule + 0.25 x pref = 88, above any embedded job.
    assert cheap_score(5, None, 0.5) == cheap_score(5, NO_VECTOR_SIM, 0.5) < 80
    assert median_sim([None, 0.1, 0.9, 0.3]) == 0.3 and median_sim([0.2, 0.4]) == pytest.approx(0.3)
    assert median_sim([None, None]) is None


def test_a_job_waiting_for_a_vector_gets_the_runs_median_match(settings: Settings) -> None:
    db = db_with(settings, [job(i, GOOD) for i in range(3)])
    score_found(db, FixedEmbedder(), max_new_embeddings=2)  # type: ignore[arg-type]
    got = sorted(scores(db).values(), key=lambda s: "profile match" in s[1])
    waiting, embedded = got[0], got[1:]
    assert "profile match" not in waiting[1]
    assert {s for s, _ in embedded} == {waiting[0]}  # the median of 20% and 20%


def test_cheap_score_never_passes_the_rule_ceiling() -> None:
    assert cheap_score(2, 1.0, 1.0) <= 40
    assert 0 <= cheap_score(1, None, 0.0) <= cheap_score(5, None, 0.5) <= 100


def test_better_matching_job_scores_higher(settings: Settings) -> None:
    db = db_with(settings, [job(1, BAD), job(2, GOOD)])
    emb = CountingEmbedder()
    summary = score_found(db, emb)
    bad, good = (scores(db)[i] for i in (1, 2))
    assert summary.scored == 2
    assert good[0] is not None and bad[0] is not None and good[0] > bad[0]
    assert "profile match" in good[1]
    best = db.query_jobs(db_filters("best"), limit=10, offset=0)[0]
    assert [r["id"] for r in best] == [2, 1]


def test_embeddings_are_cached_by_text_hash(settings: Settings) -> None:
    db = db_with(settings, [job(1, GOOD), job(2, BAD)])
    emb = CountingEmbedder()
    score_found(db, emb)
    first = len(emb.texts)
    score_found(db, emb)
    assert first == 3 and len(emb.texts) == first  # two postings + the profile, once


def test_no_embedder_falls_back_to_rules_only(settings: Settings) -> None:
    db = db_with(settings, [job(1, GOOD), job(2, BAD)])
    score_found(db, None)
    got = scores(db)
    assert got[1][0] is not None and got[1][0] > (got[2][0] or 0)
    assert "profile match" not in got[1][1]


def test_labels_change_the_preference_term(settings: Settings) -> None:
    db = db_with(settings, [
        job(1, GOOD, company="Liked"), job(2, GOOD, company="Liked"),
        job(3, GOOD, company="Hated"), job(4, GOOD, company="Hated"),
    ])  # fmt: skip
    score_found(db, None)
    before = scores(db)
    assert before[2][0] == before[4][0]
    db.mark(1, "applied")
    db.mark(3, "dropped")
    labels = db.labels()
    assert {(r["job_id"], r["label"]) for r in labels} == {(1, 1), (3, 0)}
    prefs = Preferences.fit(labels)
    liked, _ = prefs.predict({"company": "Liked", "role": "ai_ml", "source": "x", "work_mode": ""})
    hated, _ = prefs.predict({"company": "Hated", "role": "ai_ml", "source": "x", "work_mode": ""})
    assert liked > 0.5 > hated
    score_found(db, None)
    after = scores(db)
    assert (after[2][0] or 0) > (after[4][0] or 0)
    db.mark(1, "found")  # undoing a mark removes its label
    assert {r["job_id"] for r in db.labels()} == {3}


def test_interview_is_positive_and_rejected_keeps_the_label(settings: Settings) -> None:
    db = db_with(settings, [job(1, GOOD)])
    db.mark(1, "interview")
    db.mark(1, "rejected")
    assert [(r["job_id"], r["label"]) for r in db.labels()] == [(1, 1)]


def db_filters(sort: str) -> Any:
    from jobagent.models import JobFilters

    return JobFilters.model_validate({"sort": sort})


def judge_reply(score: int) -> StubLLM:
    return StubLLM(lambda s, u: {"score": score, "reasons": ["needs Go"], "track": "ai"})


def test_judge_runs_only_on_the_top_n_and_only_lowers(settings: Settings) -> None:
    db = db_with(settings, [job(i, GOOD if i < 3 else BAD) for i in range(1, 6)])
    score_found(db, CountingEmbedder())
    before = scores(db)
    top = sorted(before, key=lambda i: -(before[i][0] or 0))[:2]
    st, llm = Store(settings.db_path), judge_reply(1)
    out = judge_top(db, st, llm, top_n=2, budget=LLMSettings())
    assert (out.judged, out.calls) == (2, 2) and len(llm.calls) == 2
    after = scores(db)
    for i in top:
        assert (after[i][0] or 0) <= 20 < (before[i][0] or 0)
        assert "AI judge: needs Go" in after[i][1]
    assert all(after[i] == before[i] for i in before if i not in top)
    # The daily cap is spent: a second pass the same day judges nothing.
    assert judge_top(db, st, llm, top_n=2, budget=LLMSettings()).judged == 0
    # A rescore keeps the judge's lower value.
    score_found(db, None)
    assert all((scores(db)[i][0] or 0) <= 20 for i in top)


def test_judge_never_raises_the_score(settings: Settings) -> None:
    db = db_with(settings, [job(1, BAD)])
    score_found(db, None)
    before = scores(db)[1]
    judge_top(db, Store(settings.db_path), judge_reply(5), top_n=5, budget=LLMSettings())
    assert scores(db)[1][0] == before[0]


def test_judge_stops_at_the_daily_budget(settings: Settings) -> None:
    db = db_with(settings, [job(i, GOOD) for i in range(1, 4)])
    score_found(db, None)
    st, llm = Store(settings.db_path), judge_reply(2)
    out = judge_top(db, st, llm, top_n=30, budget=LLMSettings(daily_call_budget=1))
    assert (out.calls, out.stopped_by_budget) == (1, True)
    assert len(st.usage_rows()) == 1 and st.usage_rows()[0]["step"] == "rank_judge"


def test_judge_cache_hit_makes_no_call(settings: Settings) -> None:
    db = db_with(settings, [job(1, GOOD)])
    score_found(db, None)
    st = Store(settings.db_path)
    judge_top(db, st, judge_reply(2), top_n=5, budget=LLMSettings())
    db.conn.execute("UPDATE jobs SET judged_on=NULL, judge_score=NULL")
    db.conn.commit()
    again = judge_reply(2)
    out = judge_top(db, st, again, top_n=5, budget=LLMSettings())
    assert (out.judged, out.calls, out.cache_hits, len(again.calls)) == (1, 0, 1, 0)


def test_failed_judge_leaves_jobs_for_the_next_run(settings: Settings) -> None:
    db = db_with(settings, [job(1, GOOD), job(2, GOOD)])
    score_found(db, None)
    llm = FailingLLM()
    out = judge_top(db, Store(settings.db_path), llm, top_n=5, budget=LLMSettings())
    assert (out.judged, out.failed, llm.calls) == (0, True, 2)  # one job, one retry, then stop
    assert db.judged_on(today_ist().isoformat()) == 0
    assert "stubbed timeout" in out.error  # the cause reaches the run's note


def test_judge_skipped_without_a_profile(settings: Settings) -> None:
    db = db_with(settings, [job(1, GOOD)], profile="")
    score_found(db, None)
    llm = judge_reply(2)
    assert judge_top(db, Store(settings.db_path), llm, top_n=5, budget=LLMSettings()).judged == 0
    assert llm.calls == []


@pytest.mark.parametrize("n", [3, 7])
def test_best_sort_pages_are_stable_with_ties(settings: Settings, n: int) -> None:
    db = db_with(settings, [job(i, GOOD if i % 2 else BAD) for i in range(1, 12)])
    score_found(db, None)
    walked: list[int] = []
    for offset in range(0, 11, n):
        walked += [r["id"] for r in db.query_jobs(db_filters("best"), limit=n, offset=offset)[0]]
    assert sorted(walked) == list(range(1, 12)) and len(set(walked)) == 11
    got = scores(db)
    assert [got[i][0] for i in walked] == sorted((got[i][0] for i in walked), reverse=True)


def test_embedder_loads_once_per_process_across_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    import time
    from concurrent.futures import ThreadPoolExecutor

    from jobagent import index

    loads: list[int] = []

    def slow_load() -> HashingEmbedder:
        loads.append(1)
        time.sleep(0.05)
        return HashingEmbedder()

    monkeypatch.setattr(index, "load_embedder", slow_load)
    monkeypatch.setattr(index, "_shared", [])
    with ThreadPoolExecutor(8) as pool:
        got = list(pool.map(lambda _: index.shared_embedder(), range(8)))
    assert len(loads) == 1 and all(g is got[0] for g in got)
    assert index.shared_embedder() is got[0]


def test_a_new_profile_or_posting_text_gets_a_fresh_verdict(settings: Settings) -> None:
    db = db_with(settings, [job(1, GOOD), job(2, GOOD)])
    score_found(db, None)
    st = Store(settings.db_path)
    first = judge_reply(1)
    assert judge_top(db, st, first, top_n=10, budget=LLMSettings()).judged == 2
    assert judge_top(db, st, first, top_n=10, budget=LLMSettings()).judged == 0
    # A reposted job with new text: only that one is judged again.
    db.upsert_many([job(1, GOOD + " Now with MCP.", posted_date="2026-10-14")])
    score_found(db, None)
    again = judge_reply(5)
    assert judge_top(db, st, again, top_n=10, budget=LLMSettings()).judged == 1
    assert len(again.calls) == 1 and "Now with MCP" in again.calls[0][1]
    # A new profile: the old caps stop counting and both are judged again.
    st.save_profile(summary=PROFILE + " Also Go.")
    score_found(db, None)
    assert all("AI judge" not in reason for _, reason in scores(db).values())
    newer = judge_reply(5)
    assert judge_top(db, st, newer, top_n=10, budget=LLMSettings()).judged == 2


def test_the_daily_cap_bounds_re_judging(settings: Settings) -> None:
    db = db_with(settings, [job(i, GOOD) for i in range(1, 4)])
    score_found(db, None)
    st = Store(settings.db_path)
    assert judge_top(db, st, judge_reply(1), top_n=3, budget=LLMSettings()).judged == 3
    st.save_profile(summary=PROFILE + " Also Go.")
    score_found(db, None)
    assert judge_top(db, st, judge_reply(1), top_n=3, budget=LLMSettings()).judged == 0


class FixedEmbedder:
    """Cosine 0.6 between the profile and every job."""

    name = "fixed-2d"
    sim_range = (0.5, 1.0)

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0] if t.startswith("AI engineer.") else [0.6, 0.8] for t in texts]


def test_profile_match_shows_the_scaled_similarity(settings: Settings) -> None:
    db = db_with(settings, [job(1, GOOD)])
    score_found(db, FixedEmbedder())  # type: ignore[arg-type]
    reason = scores(db)[1][1]
    assert "profile match 20%" in reason and "60%" not in reason


def test_each_run_embeds_at_most_the_new_job_cap(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jobagent.rank.EMBED_CHUNK", 2)  # the cap must hold across chunks
    db = db_with(settings, [job(i, GOOD) for i in range(5)])
    emb = CountingEmbedder()
    first = score_found(db, emb, max_new_embeddings=2)
    assert len(emb.texts) == 3 and first.left_to_embed == 3  # profile + 2 postings
    # Jobs without a vector yet still get a rules score this run.
    assert all(s is not None for s, _ in scores(db).values())
    score_found(db, emb, max_new_embeddings=2)
    score_found(db, emb, max_new_embeddings=2)
    assert len(emb.texts) == 6 and score_found(db, emb, max_new_embeddings=2).left_to_embed == 0


def test_fastembed_model_runs_on_one_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types

    seen: dict[str, Any] = {}

    class FakeTextEmbedding:
        def __init__(self, **kw: Any) -> None:
            seen.update(kw)

    monkeypatch.setitem(
        sys.modules, "fastembed", types.SimpleNamespace(TextEmbedding=FakeTextEmbedding)
    )
    from jobagent.index import FastEmbedEmbedder

    FastEmbedEmbedder()
    assert seen.get("threads") == 1


def test_run_note_shows_the_score_spread_and_why_scores_are_flat(settings: Settings) -> None:
    summary = score_found(db_with(settings, [job(1, GOOD), job(2, BAD)]), None)
    assert summary.spread is not None and summary.spread[0] < summary.spread[2]
    assert summary.describe().startswith("; scores ")
    flat = score_found(db_with(settings, [job(3, GOOD), job(4, BAD)], profile=""), None)
    assert "no career summary" in flat.describe()


def test_a_flaky_vector_store_is_retried(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jobagent.index._sleep", lambda _s: None)
    db = db_with(settings, [job(1, GOOD)])
    fails = {"vectors": 2, "save_vectors": 2}
    for name in fails:
        real = getattr(db, name)

        def flaky(*a: Any, _name: str = name, _real: Any = real) -> Any:
            if fails[_name]:
                fails[_name] -= 1
                raise ValueError("Hrana: stream error")
            return _real(*a)

        monkeypatch.setattr(db, name, flaky)
    summary = score_found(db, CountingEmbedder())
    assert (
        summary.embedded and not summary.embed_error and fails == {"vectors": 0, "save_vectors": 0}
    )


def test_a_turso_failure_keeps_the_previous_scores(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jobagent.index._sleep", lambda _s: None)
    db = db_with(settings, [job(1, GOOD), job(2, BAD)])
    score_found(db, CountingEmbedder())
    before = scores(db)
    db.upsert_many([job(3, GOOD)])  # new today: it still needs a score

    def down(*_a: Any) -> Any:
        raise ValueError("Hrana: stream error")

    monkeypatch.setattr(db, "vectors", down)
    summary = score_found(db, CountingEmbedder())
    after = scores(db)
    assert summary.embed_error == "ValueError" and summary.kept == 2
    assert {i: after[i] for i in before} == before
    assert after[3][0] is not None


def test_the_judge_takes_jobs_in_the_webs_order(settings: Settings) -> None:
    from datetime import date

    db = db_with(settings, [job(1, GOOD, posted_date=date(2026, 11, 1)),
                            job(2, GOOD, posted_date=date(2026, 11, 20)),
                            job(3, GOOD, posted_date=date(2026, 11, 20)),
                            job(4, BAD, posted_date=date(2026, 11, 25))])  # fmt: skip
    with db.conn:
        db.conn.executemany("UPDATE jobs SET score=? WHERE id=?", [(70, 1), (70, 2), (70, 3),
                                                                   (60, 4)])  # fmt: skip
    shown, _ = db.query_jobs(JobFilters(sort="best"), limit=10, offset=0)
    picked = [r["id"] for r in db.judge_candidates(4, PROFILE)]
    assert picked == [3, 2, 1, 4]  # same score: newest day first, then the higher id
    assert [r["id"] for r in shown] == picked


def test_skill_words_past_the_embedded_head_still_count(settings: Settings) -> None:
    blurb = "We are a friendly company with great culture and benefits. " * 40  # > 1,500 chars
    db = db_with(settings, [job(1, f"{blurb} Build LangGraph agents with RAG, pgvector, FastAPI.")])
    score_found(db, None)
    assert "stack 0 of 0" not in scores(db)[1][1] and "no stack words" not in scores(db)[1][1]
    [row] = db.rank_rows()
    assert len(row["head"]) == 1500 and "LangGraph" in row["description"]


def test_the_planned_embedding_text_skips_the_company_blurb() -> None:
    from jobagent.rank import embed_text

    blurb = "Acme is a leader in widgets with offices in 12 countries.\n" * 5
    row = {"title": "AI Engineer", "head": blurb[:1500],
           "description": f"{blurb}Requirements\nPython, LangGraph and RAG."}  # fmt: skip
    assert embed_text(row) == f"AI Engineer\n{blurb[:1500]}"  # the stored vectors' text
    planned = embed_text(row, "title_requirements")
    assert planned.startswith("AI Engineer\nAI Engineer\nRequirements") and "Acme" not in planned


def test_config_runs_the_planned_re_embed(settings: Settings) -> None:
    # Stage 3 re-embed (owner, 30 Nov 2026). The code default stays "head" for
    # configs that don't opt in; switching re-keys every vector.
    from jobagent.config import RankingSettings

    assert RankingSettings().embed_text == "head"
    assert settings.ranking.embed_text == "title_requirements"


def test_judge_sees_skills_from_the_whole_profile() -> None:
    from jobagent.rank import PROFILE_CHARS, judge_profile

    profile = "Summary line.\n" + "x " * PROFILE_CHARS + "\nBuilt agents with LangGraph and Python."
    seen = judge_profile(profile)
    assert "langgraph" not in profile[:PROFILE_CHARS].lower()
    assert "Skills named anywhere in the profile:" in seen
    assert "langgraph" in seen and "python" in seen


def test_judge_prompt_has_the_owner_years_rule() -> None:
    from jobagent.rank import JUDGE_SYSTEM

    assert "minimum years" in JUDGE_SYSTEM and "3 years or less" in JUDGE_SYSTEM
    assert "Senior, Staff or Lead title alone" in JUDGE_SYSTEM
