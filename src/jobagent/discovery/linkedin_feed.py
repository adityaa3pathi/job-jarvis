"""LinkedIn feed posts the owner collected with the extension's button. The extension only
reads posts already on the owner's screen when they click; nothing here calls LinkedIn.
Each post goes through the same hiring, for-hire and scam rules as other social posts."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from urllib.parse import quote

from jobagent.discovery.social import MAX_AGE, drop_reason, social_posting
from jobagent.models import Posting
from jobagent.outreach.draft import linkedin_slug
from jobagent.outreach.emails import emails_in

SOURCE = "linkedin_post"
MAX_AUTHOR = 60
# urn:li:activity:7212345678901234567, also the share and ugcPost forms LinkedIn uses.
_URN = re.compile(r"urn:li:(activity|share|ugcPost):(\d{6,25})")
# The feed's age stamp: "5m", "3h", "2d", "1w", "3mo", "1yr", "2 days ago", "1 week ago".
_AGE = re.compile(
    r"(\d{1,3})\s*(mo|months?|yr|years?|y|w|weeks?|d|days?|h|hours?|m|min|minutes?)\b"
)
_DAYS = {"mo": 30, "y": 365, "w": 7, "d": 1, "h": 0, "m": 0}


def post_url(urn: str) -> str:
    """The post's own link, or "" when `urn` is not a LinkedIn post id."""
    found = _URN.search(urn or "")
    if found is None:
        return ""
    return f"https://www.linkedin.com/feed/update/urn:li:{found.group(1)}:{found.group(2)}/"


def posted_on(age: str, today: date) -> date | None:
    """The day a post went up, from the feed's age stamp; None when it has none."""
    found = _AGE.search((age or "").lower())
    if found is None:
        return None
    unit = found.group(2)
    key = "mo" if unit.startswith("mo") else "y" if unit.startswith("y") else unit[0]
    return today - timedelta(days=int(found.group(1)) * _DAYS[key])


@dataclass(frozen=True)
class FeedPost:
    posting: Posting | None
    reason: str = ""  # why it was skipped, when `posting` is None
    emails: int = 0  # addresses written in the post


def feed_posting(
    *, urn: str, text: str, author: str = "", author_url: str = "", age: str = "",
    today: date | None = None,
) -> FeedPost:  # fmt: skip
    """A Posting for one collected feed post, or the reason it is not a lead."""
    url, text = post_url(urn), (text or "").strip()
    if not url:
        return FeedPost(None, "no_link")
    if reason := drop_reason(text):
        return FeedPost(None, reason)
    today = today or date.today()
    when = posted_on(age, today)
    if when and today - when > MAX_AGE:
        return FeedPost(None, "too_old")
    name = " ".join(author.split())[:MAX_AUTHOR]
    posting = social_posting(
        source=SOURCE, url=url, text=text, posted=when.isoformat() if when else None,
        fallback_company=f"LinkedIn: {name}" if name else "LinkedIn post",
    )  # fmt: skip
    if posting is None:
        return FeedPost(None, "not_hiring")
    if slug := linkedin_slug(author_url):
        # Kept out of the text the rules read, so it never becomes the title.
        link = f"https://www.linkedin.com/in/{quote(slug)}/"
        who = f"Posted on LinkedIn by {name or 'the author'}: {link}"
        posting = posting.model_copy(update={"description": f"{posting.description}\n\n{who}"})
    return FeedPost(posting, emails=len(emails_in(text)))
