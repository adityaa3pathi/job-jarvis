"""Fit score 1 to 5: fixed rules set a ceiling, a model judge scores within it (R4, KTD13).
Tiered ranking (U14): a cheap 0-100 score on every found job, the judge on the top N."""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel, Field

from jobagent.db import Database, judge_key, text_hash, today_ist
from jobagent.dedupe import normalize_company
from jobagent.facts import FactSheet, Track
from jobagent.index import Embedder, cosine, embed_cached
from jobagent.lexicon import KNOWN_TECH
from jobagent.llm import (
    LLM,
    LLMCache,
    LLMError,
    Usage,
    ask,
    cache_key,
    data_block,
    model_id,
    usage_sink,
)
from jobagent.models import DropReason, Posting
from jobagent.requirements import extract_requirements
from jobagent.rules import check_hard_rules, years_asked
from jobagent.sanitize import clean_posting_text

if TYPE_CHECKING:
    from jobagent.config import LLMSettings, Settings

log = logging.getLogger(__name__)

AI_TERMS = (
    "langgraph", "langchain", "llm", "llms", "genai", "generative ai", "agentic", "ai agent",
    "ai agents", "rag", "mcp", "vector", "embeddings", "prompt", "fine-tuning", "ai engineer",
    "ml engineer", "machine learning",
)  # fmt: skip
FS_TERMS = (
    "next.js", "nextjs", "react", "node.js", "nodejs", "full stack", "full-stack", "fullstack",
    "typescript", "prisma", "express", "tailwind", "frontend", "front-end", "mern",
)  # fmt: skip
JUDGE_SYSTEM = (
    "Score how well one job posting fits the candidate, 1 (poor) to 5 (strong), from stack "
    'overlap and seniority. Reply {"score": int, "reasons": [str], "track": "ai"|"full_stack"}. '
    "Use only the candidate facts given. Seniority: only the posting's minimum years counts. "
    "A minimum of 3 years or less fits, whatever the upper end (2-6, 3-8); 4 or more does not. "
    "Never mark a job down for a Senior, Staff or Lead title alone."
)  # owner's rule, 30 Nov 2026


class Judgement(BaseModel):
    score: int = Field(ge=1, le=5)
    reasons: list[str] = Field(min_length=1)
    track: Literal["ai", "full_stack"]


@dataclass
class RankResult:
    status: Literal["ranked", "dropped", "unscored"]
    score: int | None = None
    track: Track | None = None
    reasons: list[str] = field(default_factory=list)
    drop_reason: DropReason | None = None
    ceiling: int | None = None
    bar: int = 4
    model_calls: int = 0

    @property
    def passes_bar(self) -> bool:
        return self.status == "ranked" and self.score is not None and self.score >= self.bar

    @property
    def reason(self) -> str:
        return "; ".join(self.reasons)


def _count(text: str, terms: tuple[str, ...]) -> int:
    return sum(1 for t in terms if re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", text))


def rule_track(title: str, body: str) -> Track | None:
    """Track from keywords. Title hits count triple so a full-stack title wins."""
    t, b = title.lower(), body.lower()
    ai = _count(b, AI_TERMS) + 3 * _count(t, AI_TERMS)
    fs = _count(b, FS_TERMS) + 3 * _count(t, FS_TERMS)
    if ai == fs:
        return None
    return "ai" if ai > fs else "full_stack"


def share_base(share: float) -> int:
    """Ceiling 1-5 from the share of named tools the owner has."""
    return 5 if share >= 0.75 else 4 if share >= 0.5 else 3 if share >= 0.3 else (
        2 if share >= 0.15 else 1
    )  # fmt: skip


def rule_ceiling(
    sheet: FactSheet, posting: Posting, clean: str, today: date, rounding: str
) -> tuple[int, list[str]]:
    req = extract_requirements(sheet, clean)
    total = len(req.skills) + len(req.unknown)
    reasons: list[str] = []
    if total == 0:
        base = 3
        reasons.append("no stack words found, capped at 3")
    else:
        have = sum(1 for s in req.skills if sheet.skills[s].confirmed)
        base = share_base(have / total)
        reasons.append(f"stack overlap {have} of {total} named tools")
    owner = sheet.experience_years(today, rounding)
    asked = years_asked(posting)
    if asked:
        low, high = asked
        if low >= owner + 3:
            base -= 2
            reasons.append(f"asks {low}+ years, you have about {owner}")
        elif low >= owner + 2:
            base -= 1
            reasons.append(f"asks {low}+ years, you have about {owner}")
        elif high is not None and high < owner:
            base -= 1
            reasons.append(f"asks up to {high} years, below your level")
        else:
            reasons.append("experience range fits")
    return max(1, min(5, base)), reasons


def _clean_reason(text: str) -> str:
    return re.sub(r"[\x00-\x1f]+", " ", text).strip()[:200]


def judge(
    llm: LLM, user: str, step: str = "", errors: list[str] | None = None
) -> tuple[Judgement | None, int]:
    """One retry on a bad reply. Returns (judgement or None, number of calls made).
    Each failure is logged and, when `errors` is given, added to it."""
    for attempt in (1, 2):
        try:
            return ask(llm, Judgement, system=JUDGE_SYSTEM, user=user, step=step), attempt
        except LLMError as exc:
            log.warning("AI judge call %d failed: %s", attempt, exc)
            if errors is not None:
                errors.append(str(exc))
    return None, 2


def rank_posting(
    posting: Posting,
    sheet: FactSheet,
    llm: LLM | None,
    *,
    bar: int = 4,
    max_years_asked: int = 6,
    today: date | None = None,
    rounding: str = "down",
) -> RankResult:
    today = today or date.today()
    dropped = check_hard_rules(posting, max_years_asked)
    if dropped:
        return RankResult("dropped", drop_reason=dropped, reasons=[dropped], bar=bar)
    clean, _flagged = clean_posting_text(
        f"{posting.title}\n{posting.description}\n{' '.join(posting.stack_words)}"
    )
    ceiling, reasons = rule_ceiling(sheet, posting, clean, today, rounding)
    track = rule_track(posting.title, clean)
    result = RankResult("unscored", track=track, reasons=reasons, ceiling=ceiling, bar=bar)
    if llm is None:
        return result
    skills = ", ".join(s.canonical for s in sheet.skills.values() if s.confirmed)
    user = (
        data_block(
            "candidate",
            f"Years of experience: {sheet.experience_years(today, rounding)}\n"
            f"Confirmed skills: {skills}",
        )  # fmt: skip
        + "\n"
        + data_block(
            "posting", f"Title: {posting.title}\nLocation: {posting.location}\n{clean[:6000]}"
        )
    )
    verdict, calls = judge(llm, user)
    result.model_calls = calls
    if verdict is None:
        result.reasons.append("judge output invalid, left unscored")
        return result
    result.track = track or verdict.track
    # The judge may lower the rule ceiling but never raise it.
    result.score = min(verdict.score, ceiling)
    result.status = "ranked"
    result.reasons += [_clean_reason(r) for r in verdict.reasons[:3]]
    return result


# --- tiered ranking of every found job (U14, R20) ---

STACK_TERMS = KNOWN_TECH | frozenset(AI_TERMS) | frozenset(FS_TERMS) | frozenset((
    "python", "java", "javascript", "go", "c++", "c#", ".net", "sql", "postgres", "postgresql",
    "mongodb", "redis", "docker", "kubernetes", "aws", "fastapi", "node", "pgvector", "langgraph",
    "langchain", "rag", "mcp", "spring", "kotlin", "oracle", "sap", "abap", "cobol", "html",
    "css", "redux", "jest", "linux", "git", "supabase", "firebase", "vercel", "nestjs", "llm",
))  # fmt: skip
_PHRASES = tuple(t for t in STACK_TERMS if " " in t)
_TOKEN = re.compile(r"[a-z0-9.+#][a-z0-9.+#-]*")
FEATURES = ("role", "source", "company", "work_mode")
JUDGE_STEP = "rank_judge"
JUDGE_VERSION = "2"  # 2: owner's years rule, skills from the whole profile
PROFILE_CHARS = 3000  # profile text the embedder and the judge see
EMBED_CHUNK = 500


EmbedText = Literal["head", "title_requirements"]
# Where the part about the job itself starts, after the company blurb.
_JOB_PART = re.compile(
    r"(?im)^\W*(?:key |core |minimum |basic |preferred )?(?:requirements|qualifications"
    r"|what you(?:'|’)?ll (?:bring|need|do)|what we(?:'|’)?re looking for"
    r"|what you will (?:bring|do)|must[- ]haves?|skills(?: required| and experience)?"
    r"|responsibilities|about the role|the role|your role|role overview|job description"
    r"|who you are|you will|you have|tech stack)\b"
)
JOB_PART_CHARS = 600


def job_part(description: str) -> str:
    """The posting from its first requirements-like heading on, or all of it."""
    m = _JOB_PART.search(description)
    return description[m.start() :] if m else description


def embed_text(row: Mapping[str, Any], mode: EmbedText = "head") -> str:
    """The posting text the match model embeds (a `rank_rows` row). On the 27 Nov label
    pool the title says more than the blurb at the top, so "title_requirements" weights it
    twice (sim AUC 0.54 for "head")."""
    if mode == "title_requirements":
        part = job_part(row["description"])[:JOB_PART_CHARS]
        return f"{row['title']}\n{row['title']}\n{part}"
    return f"{row['title']}\n{row['head']}"


def stack_terms(text: str) -> set[str]:
    lowered = text.lower()
    tokens = {t.strip(".-") for t in _TOKEN.findall(lowered)}
    found = (tokens | {f".{t}" for t in tokens if t == "net"}) & STACK_TERMS
    return found | {p for p in _PHRASES if p in lowered}


def judge_profile(profile: str) -> str:
    """What the judge sees of the candidate: the profile's head, plus every stack term
    named anywhere in it (Python and LangGraph first appear past 6,000 chars)."""
    skills = ", ".join(sorted(stack_terms(profile)))
    return f"{profile[:PROFILE_CHARS]}\n\nSkills named anywhere in the profile: {skills}"


OFF_TARGET_CEILING = 2  # a posting asking owner_years + 2 (4) or more years scores at most 40


def profile_ceiling(
    profile: str | frozenset[str], posting: str, min_years: int | None, owner_years: int | None
) -> tuple[int, list[str]]:
    """The rule ceiling from the owner's profile text (or its `stack_terms`, worked out once
    per run), so it works without facts.yaml."""
    if isinstance(profile, str) and not profile.strip():
        return 3, ["no profile yet, capped at 3"]
    mine = frozenset(stack_terms(profile)) if isinstance(profile, str) else profile
    named = stack_terms(posting)
    if not named:
        base, reasons = 3, ["no stack words found, capped at 3"]
    else:
        have = len(named & mine)
        base, reasons = share_base(have / len(named)), [f"stack {have} of {len(named)} tools"]
    if owner_years is not None and min_years is not None and min_years >= owner_years + 2:
        # The owner's rule: a minimum of owner_years + 1 (3) or less fits, more is off-target.
        base = min(base, OFF_TARGET_CEILING)
        reasons.append(f"asks {min_years}+ years, you have about {owner_years}")
    return max(1, min(5, base)), reasons


def _company(job: Mapping[str, Any]) -> str:
    return normalize_company(str(job.get("company") or ""))


class Preferences:
    """Learned from owner marks: smoothed yes/no log-odds per role, source, company and
    work mode, each against the overall yes rate (naive Bayes). No labels gives 0.5."""

    def __init__(self, counts: dict[tuple[str, str], list[int]], yes: int, no: int) -> None:
        self.counts, self.yes, self.no = counts, yes, no

    @staticmethod
    def _value(job: Mapping[str, Any], feature: str) -> str:
        return _company(job) if feature == "company" else str(job.get(feature) or "")

    @classmethod
    def fit(cls, labels: Sequence[Mapping[str, Any]]) -> Preferences:
        counts: dict[tuple[str, str], list[int]] = {}
        for row in labels:
            for f in FEATURES:
                if value := cls._value(row, f):
                    counts.setdefault((f, value), [0, 0])[0 if row["label"] else 1] += 1
        yes = sum(1 for r in labels if r["label"])
        return cls(counts, yes, len(labels) - yes)

    def predict(self, job: Mapping[str, Any]) -> tuple[float, str]:
        """Chance the owner wants this job, and the strongest reason, if any."""
        if not self.yes + self.no:
            return 0.5, ""
        prior = math.log((self.yes + 1) / (self.no + 1))
        logit, top, why = 0.0, 0.0, ""
        for f in FEATURES:
            value = self._value(job, f)
            yes, no = self.counts.get((f, value), (0, 0))
            if not value or not yes + no:
                continue
            delta = math.log((yes + 1) / (no + 1)) - prior
            logit += delta
            if abs(delta) > abs(top):
                top = delta
                why = f"{'liked' if delta > 0 else 'skipped'} {f.replace('_', ' ')} {value}"
        return 1 / (1 + math.exp(-logit)), why if abs(top) >= 0.3 else ""


# Scaled profile similarity a job without a vector gets when no job in the run has one
# (no model installed). With vectors, the run's median is used instead. 0.2 is about the
# median for bge-small on the 27 Nov 2026 label pool.
NO_VECTOR_SIM = 0.2


def cheap_score(ceiling: int, sim: float | None, pref: float) -> int:
    """0-100 from the rule ceiling, profile similarity (0-1) and the preference term; never
    above the ceiling's share of 100. One formula for every job: a job with no vector
    (None) gets `NO_VECTOR_SIM`, so it can't outrank embedded jobs on the formula alone."""
    rule = ceiling / 5
    sim = NO_VECTOR_SIM if sim is None else sim
    return round(100 * min(0.45 * rule + 0.35 * sim + 0.2 * pref, rule))


def median_sim(scaled: Sequence[float | None]) -> float | None:
    """The middle scaled similarity of the jobs that have a vector, or None if none do."""
    known = sorted(s for s in scaled if s is not None)
    if not known:
        return None
    mid = len(known) // 2
    return known[mid] if len(known) % 2 else (known[mid - 1] + known[mid]) / 2


def _scaled(embedder: Embedder, sim: float) -> float:
    """Cosine to 0-1: each model has its own range for related text."""
    low, high = getattr(embedder, "sim_range", (0.55, 0.9))
    return max(0.0, min(1.0, (sim - low) / (high - low)))


def with_judge(score: int, reason: str, cap: int | None, why: str) -> tuple[int, str]:
    """The judge may only lower the score, and says why when it does."""
    if cap is None or cap >= score:
        return score, reason
    return cap, f"{reason}; AI judge: {why}"[:300]


@dataclass
class RankSummary:
    scored: int = 0
    changed: int = 0
    embedded: bool = False
    left_to_embed: int = 0  # found jobs still waiting for a vector (filled on later runs)
    spread: tuple[int, int, int] | None = None  # lowest, median and highest score this run
    has_profile: bool = True
    embed_error: str = ""  # set when the match model or its store failed this run
    kept: int = 0  # jobs whose previous score was kept because embedding failed

    def describe(self) -> str:
        """Run-note text that shows when scores cannot tell jobs apart."""
        if self.spread is None:
            return ""
        low, mid, high = self.spread
        text = f"; scores {low}-{high}, median {mid}"
        if not self.has_profile:
            text += "; no career summary on the Profile page, so every score is capped at 60"
        elif high - low < 10:
            text += "; scores barely differ: mark jobs Applied or Skip to teach the ranking"
        return text


def score_found(
    db: Database,
    embedder: Embedder | None,
    *,
    owner_years: int | None = None,
    max_new_embeddings: int | None = None,
    embed_mode: EmbedText = "head",
) -> RankSummary:
    """Tier 2: a cheap score for every found job; writes only rows whose score moved."""
    rows, profile = db.rank_rows(), db.profile_text()
    prefs = Preferences.fit(db.labels())
    sims: list[float | None] = [None] * len(rows)
    left, error = 0, ""
    if embedder is not None and profile and rows:
        heads = [embed_text(r, embed_mode) for r in rows]
        budget = max_new_embeddings
        try:
            [me] = embed_cached(embedder, [profile[:PROFILE_CHARS]], db)
            if me is None:
                raise ValueError("profile vector missing")
            sims = []
            for start in range(0, len(heads), EMBED_CHUNK):  # bounds vectors held at once
                done: list[int] = []
                part = embed_cached(
                    embedder,
                    heads[start : start + EMBED_CHUNK],
                    db,
                    max_new=budget,
                    embedded=done,
                )
                if budget is not None:
                    budget = max(0, budget - done[0])
                sims += [cosine(me, v) if v is not None else None for v in part]
            left = sum(1 for s in sims if s is None)
        except Exception as exc:  # a model or store failure must not stop the run
            error = type(exc).__name__
            log.warning("embedding failed, keeping the previous scores: %s", error)
            sims = [None] * len(rows)
    mine = frozenset(stack_terms(profile)) if profile else ""
    changed: list[tuple[int | None, str, int]] = []
    final: list[int] = []
    scaled_all = [
        _scaled(embedder, s) if s is not None and embedder is not None else None for s in sims
    ]
    fill = median_sim(scaled_all)  # a job still waiting for a vector counts as typical
    kept = 0
    for row, scaled in zip(rows, scaled_all, strict=True):
        if error and row["score"] is not None:  # don't swap a good score for a rules guess
            final.append(row["score"])
            kept += 1
            continue
        text = f"{row['title']}\n{row['description']}\n{' '.join(json.loads(row['stack_words']))}"
        ceiling, why = profile_ceiling(mine, text, row["min_years"], owner_years)
        pref, liked = prefs.predict(row)
        if scaled is not None:
            why.append(f"profile match {round(100 * scaled)}%")
        else:
            scaled = fill
        # A verdict on other posting text or another profile no longer counts.
        current = row["judge_key"] == judge_key(row["desc_hash"], profile)
        score, reason = with_judge(
            cheap_score(ceiling, scaled, pref), "; ".join([*why, *([liked] if liked else [])]),
            row["judge_score"] if current else None, row["judge_reason"] or "",
        )  # fmt: skip
        if (score, reason) != (row["score"], row["rank_reason"]):
            changed.append((score, reason, row["id"]))
        if score is not None:
            final.append(score)
    db.save_ranks(changed)
    final.sort()
    spread = (final[0], final[len(final) // 2], final[-1]) if final else None
    return RankSummary(
        len(rows), len(changed), any(s is not None for s in sims), left, spread, bool(profile),
        error, kept,
    )  # fmt: skip


class JudgeStore(LLMCache, Protocol):
    def add_usage(self, usage: Usage) -> None: ...

    def usage_today(self, day: str | None = None) -> dict[str, int]: ...


def over_budget(used: Mapping[str, int], budget: LLMSettings) -> bool:
    """The U5 daily budget; a limit of 0 means none."""
    limits = (("tokens", budget.daily_token_budget), ("calls", budget.daily_call_budget))
    return any(limit and used[kind] >= limit for kind, limit in limits)


@dataclass
class JudgeSummary:
    judged: int = 0
    calls: int = 0
    cache_hits: int = 0
    stopped_by_budget: bool = False
    failed: bool = False
    error: str = ""  # the last failure, shown in the run's note


def judge_top(
    db: Database, st: JudgeStore, llm: LLM, *, top_n: int, budget: LLMSettings
) -> JudgeSummary:
    """Tier 3: the AI judge on the best found jobs not judged on their current text and
    profile, at most `top_n` per IST day, inside the daily AI budget. Verdicts are cached
    by posting and profile hash."""
    out, profile = JudgeSummary(), db.profile_text()
    day = today_ist().isoformat()
    left = top_n - db.judged_on(day)
    if not profile or left <= 0:
        return out
    me = data_block("candidate", judge_profile(profile))
    for job in db.judge_candidates(left, profile):
        clean, _ = clean_posting_text(f"{job['title']}\n{job['head']}")
        key = cache_key(JUDGE_STEP, JUDGE_VERSION, model_id(llm),
                        job["desc_hash"] or text_hash(clean), text_hash(profile))  # fmt: skip
        verdict: Judgement | None = None
        if cached := st.cache_get(key):
            verdict = Judgement.model_validate_json(cached)
            out.cache_hits += 1
        elif over_budget(st.usage_today(), budget):
            out.stopped_by_budget = True
            break
        else:
            posting = f"Title: {job['title']}\nLocation: {job['location']}\n{clean}"
            with usage_sink(st.add_usage):
                errors: list[str] = []
                verdict, calls = judge(
                    llm, f"{me}\n{data_block('posting', posting)}", JUDGE_STEP, errors
                )
            out.calls += calls
            if verdict is None:  # outage or bad replies: leave the job for the next run
                out.failed, out.error = True, errors[-1] if errors else ""
                break
            st.cache_put(key, JUDGE_STEP, verdict.model_dump_json())
        cap, why = verdict.score * 20, _clean_reason(verdict.reasons[0])
        score, reason = with_judge(job["score"], job["rank_reason"] or "", cap, why)
        db.save_judgement(
            job["id"], day=day, cap=cap, reason=why, score=score, rank_reason=reason,
            key=judge_key(job["desc_hash"], profile),
        )  # fmt: skip
        out.judged += 1
    return out


def rank_jobs(
    db: Database, st: JudgeStore, *, embedder: Embedder | None, llm: LLM | None,
    settings: Settings,
) -> str:  # fmt: skip
    """All tiers after a run; returns a one-line note for the run's tally."""
    log.info("ranking %s found jobs", "with the match model" if embedder else "on rules only")
    cheap = score_found(
        db, embedder, owner_years=settings.ranking.owner_years,
        max_new_embeddings=settings.ranking.embed_new_per_run,
        embed_mode=settings.ranking.embed_text,
    )  # fmt: skip
    note = f"ranked {cheap.scored} found jobs" + ("" if cheap.embedded else " (rules only)")
    if cheap.embed_error:
        note += f"; match model failed ({cheap.embed_error}), kept {cheap.kept} previous scores"
    note += cheap.describe()
    if cheap.left_to_embed:
        note += f"; {cheap.left_to_embed} wait for the match model on later runs"
    log.info("%s", note)
    if llm is not None:
        j = judge_top(db, st, llm, top_n=settings.ranking.judge_top_n, budget=settings.llm)
        note += f"; AI judged {j.judged} ({j.calls} calls, {j.cache_hits} cached)"
        if j.stopped_by_budget:
            note += "; daily AI budget reached"
        if j.failed:
            note += "; AI judge failed, the rest wait for the next run"
            if j.error:
                note += f" ({_clean_reason(j.error)})"
    return note
