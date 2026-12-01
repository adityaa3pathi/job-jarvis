"""The Foreign list (owner, 1 Dec 2026): English jobs abroad are kept, not dropped."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from jobagent.db import Database
from jobagent.models import JobFilters, Posting
from jobagent.rules import RuleFilters, english_only, verdict

ON = RuleFilters(foreign_tab=True, region_words=True)
EN = (
    "We are looking for a backend engineer to join our team. You will build APIs with "
    "Python and work with the product team on new features for our customers."
)


def job(**kw: object) -> Posting:
    base = {
        "source": "greenhouse", "url": "https://boards.greenhouse.io/acme/jobs/1",
        "company": "Acme", "title": "Backend Engineer", "location": "Berlin, Germany",
        "description": EN,
    }  # fmt: skip
    return Posting(**(base | kw))


def test_english_foreign_job_is_kept_as_foreign() -> None:
    assert verdict(job(), filters=ON) == ("foreign", None)
    assert verdict(job(location="Remote - United States"), filters=ON) == ("foreign", None)


def test_switch_off_still_drops_abroad() -> None:
    assert verdict(job(), filters=RuleFilters(region_words=True)) == ("dropped", "outside_india")
    assert verdict(job()) == ("dropped", "outside_india")


def test_india_jobs_are_unchanged() -> None:
    assert verdict(job(location="Bengaluru"), filters=ON) == ("found", None)


def test_other_rules_still_drop_foreign_jobs() -> None:
    senior = job(description=EN + " You need 8+ years of experience with Python.")
    assert verdict(senior, max_years_asked=4, filters=ON) == ("dropped", "too_senior")
    title = RuleFilters(foreign_tab=True, title=lambda t: "sales" in t.lower())
    assert verdict(job(title="Sales Manager"), filters=title) == ("dropped", "off_target_title")


def test_non_english_foreign_jobs_drop_as_not_english() -> None:
    korean = job(
        title="쿠팡 인재풀 등록 (CS/CX 분야)", location="Seoul", description="채용 공고 상세"
    )
    german = job(description=(
        "Wir suchen einen Backend Entwickler für unser Team in Berlin. Du arbeitest mit "
        "Python und bist für die Entwicklung der APIs verantwortlich und hast Erfahrung mit "
        "Docker. Wir bieten dir ein tolles Team und eine flexible Arbeitszeit."
    ))  # fmt: skip
    assert verdict(korean, filters=ON) == ("dropped", "not_english")
    assert verdict(german, filters=ON) == ("dropped", "not_english")


def test_another_language_required_is_not_english_only() -> None:
    assert not english_only(job(description=EN + " Fluent German is required."))
    assert not english_only(job(description=EN + " Japanese (native or business level)."))
    assert english_only(job(description=EN + " Fluent Spanish is a plus."))
    assert english_only(job(description=EN + " Fluent English is required."))
    assert english_only(job(description=""))  # a bare title counts as English


def test_database_keeps_foreign_jobs_in_their_own_list() -> None:
    db = Database(":memory:", filters=ON)
    out = db.upsert_many([job(), job(url="https://x.io/2", location="Pune")])
    assert [r.status for r in out] == ["foreign", "found"]
    found = db.query_jobs(JobFilters(status="found"), limit=10, offset=0)[0]
    foreign = db.query_jobs(JobFilters(status="foreign"), limit=10, offset=0)[0]
    assert [r["location"] for r in found] == ["Pune"]
    assert [r["location"] for r in foreign] == ["Berlin, Germany"]
    assert {r["id"] for r in db.rank_rows()} == {r.job_id for r in out}  # both ranked


def test_recheck_moves_old_drops_into_the_foreign_list() -> None:
    old = Database(":memory:")
    [r] = old.upsert_many([job()])
    assert r.status == "dropped"
    old.filters = ON
    old.recheck()
    assert old.get_job(r.job_id)["status"] == "foreign"


def _pruned_abroad() -> tuple[Database, int]:
    """A job dropped as outside_india before the Foreign list, then pruned (text blanked)."""
    db = Database(":memory:")
    [r] = db.upsert_many([job()])
    assert (r.status, r.drop_reason) == ("dropped", "outside_india")
    assert db.prune(days=0, now=datetime.now(UTC) + timedelta(days=1)) == 1
    assert db.get_job(r.job_id)["description"] == ""
    return db, r.job_id


def test_a_pruned_abroad_job_seen_again_comes_back_as_foreign() -> None:
    db, job_id = _pruned_abroad()
    db.filters = ON
    [r] = db.upsert_many([job()])
    row = db.get_job(job_id)
    assert (r.job_id, row["status"], row["drop_reason"]) == (job_id, "foreign", None)
    assert row["description"] == EN and row["pruned_at"] is None


def test_a_pruned_abroad_job_stays_pruned_without_text_or_the_switch() -> None:
    db, job_id = _pruned_abroad()
    db.upsert_many([job()])  # Foreign list off
    db.filters = ON
    db.upsert_many([job(description="")])  # seen again with no text
    row = db.get_job(job_id)
    assert (row["status"], row["description"]) == ("dropped", "")
    assert row["pruned_at"] is not None


def test_a_revived_job_still_meets_the_other_rules() -> None:
    db, job_id = _pruned_abroad()
    db.filters = ON
    db.max_years_asked = 4
    db.upsert_many([job(description=EN + " You need 8+ years of experience with Python.")])
    row = db.get_job(job_id)
    assert (row["status"], row["drop_reason"]) == ("dropped", "too_senior")


def test_other_pruned_drops_keep_their_blank_text() -> None:
    db = Database(":memory:", max_years_asked=4)
    senior = job(location="Pune", description=EN + " You need 8+ years of experience.")
    [r] = db.upsert_many([senior])
    db.prune(days=0, now=datetime.now(UTC) + timedelta(days=1))
    db.filters = ON
    db.upsert_many([senior])
    assert db.get_job(r.job_id)["description"] == ""
