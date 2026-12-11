"""LinkedIn feed posts the owner collects with the extension's button. Every sample here is
made up, so no real person's post or name is stored in the repo."""

from __future__ import annotations

from datetime import date, timedelta

from jobagent.discovery.linkedin_feed import SOURCE, feed_posting, post_url, posted_on
from jobagent.rules import SOCIAL_SOURCES

TODAY = date(2026, 12, 11)
URN = "urn:li:activity:7271234567890123456"
HIRING = (
    "We're hiring!\nBackend Engineer (Python, FastAPI) at Zentro Labs\n"
    "Location: Pune, hybrid\n1 to 3 years. Send your resume to jobs@zentro.example"
)


def test_post_url_keeps_the_post_kind_and_refuses_anything_else() -> None:
    assert post_url(URN) == f"https://www.linkedin.com/feed/update/{URN}/"
    assert post_url("urn:li:ugcPost:7270000000000000001") == (
        "https://www.linkedin.com/feed/update/urn:li:ugcPost:7270000000000000001/"
    )
    assert post_url("https://evil.example/urn:li:activity:x") == ""
    assert post_url("") == ""


def test_age_stamps_become_days() -> None:
    assert posted_on("5m", TODAY) == TODAY
    assert posted_on("3h • Edited", TODAY) == TODAY
    assert posted_on("2d", TODAY) == TODAY - timedelta(days=2)
    assert posted_on("1w", TODAY) == TODAY - timedelta(days=7)
    assert posted_on("2 weeks ago", TODAY) == TODAY - timedelta(days=14)
    assert posted_on("3mo", TODAY) == TODAY - timedelta(days=90)
    assert posted_on("1yr", TODAY) == TODAY - timedelta(days=365)
    assert posted_on("Promoted", TODAY) is None


def test_a_hiring_post_becomes_a_job_with_the_poster_linked() -> None:
    got = feed_posting(urn=URN, text=HIRING, author="Riya  Sen", age="2d", today=TODAY,
                       author_url="https://www.linkedin.com/in/riya-sen-01/?trk=feed")  # fmt: skip
    p = got.posting
    assert p is not None and got.emails == 1
    assert (p.source, p.url) == (SOURCE, f"https://www.linkedin.com/feed/update/{URN}/")
    assert p.title == "Backend Engineer (Python, FastAPI) at Zentro Labs"
    assert p.company == "LinkedIn: Riya Sen" and p.location == "Pune, hybrid"
    assert p.posted_date == TODAY - timedelta(days=2)
    assert p.description.startswith(HIRING)
    assert p.description.endswith(
        "Posted on LinkedIn by Riya Sen: https://www.linkedin.com/in/riya-sen-01/"
    )


def test_posts_that_are_not_leads_say_why() -> None:
    def why(text: str, **kw: str) -> str:
        got = feed_posting(urn=kw.pop("urn", URN), text=text, today=TODAY, **kw)
        assert got.posting is None
        return got.reason

    assert why("Open to work! Full stack developer, 2 years, #opentowork") == "for_hire"
    assert why("Hiring Python developers. Registration fee ₹999 to apply") == "scam_pattern"
    assert why("Proud to share our team shipped a new React dashboard") == "not_hiring"
    assert why("We're hiring a store manager for our Pune outlet") == "not_tech"
    assert why(HIRING, age="5w") == "too_old"
    assert why(HIRING, urn="urn:li:company:123") == "no_link"


def test_a_profile_link_that_is_not_a_person_is_left_out() -> None:
    got = feed_posting(urn=URN, text=HIRING, author="Zentro Labs", today=TODAY,
                       author_url="https://www.linkedin.com/company/zentro/")  # fmt: skip
    assert got.posting is not None and "Posted on LinkedIn" not in got.posting.description


def test_feed_posts_read_their_location_like_other_social_posts() -> None:
    assert SOURCE in SOCIAL_SOURCES
