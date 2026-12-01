"""Settings, secrets loading and startup safety checks (KTD16)."""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

REPO_ROOT = Path(__file__).resolve().parents[2]
SYNC_FOLDER_MARKERS = ("dropbox", "onedrive", "google drive", "googledrive", "icloud", "mega")


class ConfigError(Exception):
    """Raised when startup must be refused."""


MAX_OUTPUT_TOKENS = {
    "jd_extract": 3000, "jd_repair": 3000, "coach_report": 800, "coach_chat": 400,
    "rewrite_bullets": 3000, "rewrite_summary": 700, "profile_digest": 1200,
    "outreach_facts": 600, "interview_prep": 4000,
}  # fmt: skip


class LLMSettings(BaseModel):
    provider: str = "gemini"
    model: str = "gemini-3.5-flash-lite"
    fallback_model: str = "gemini-3.1-flash-lite"  # used when the main model is busy (5xx)
    # Amazon Bedrock (Nova): the next model when Gemini fails; empty turns it off.
    # provider "bedrock" makes it the only model. Paid from AWS credits.
    bedrock_model: str = ""
    bedrock_region: str = "ap-south-1"
    timeout_s: float = 30.0
    send_contact_details: bool = False
    max_output_tokens: dict[str, int] = Field(default_factory=lambda: dict(MAX_OUTPUT_TOKENS))
    thinking_budget: int | None = None  # off: the field name for this model is unconfirmed
    # Gemini 3 thinking: "minimal" spends the fewest tokens before answering, so replies
    # come fastest. Flash-Lite defaults to it already; set here so a model change keeps it.
    # "" sends nothing and leaves the model default.
    thinking_level: str = "minimal"
    daily_token_budget: int = Field(default=1_000_000, ge=0)  # 0 means no limit
    daily_call_budget: int = Field(default=200, ge=0)  # 0 means no limit


class RankingSettings(BaseModel):
    judge_top_n: int = Field(default=30, ge=0)  # new found jobs the AI judge sees per IST day
    digest_top_n: int = Field(default=10, ge=1, le=50)
    owner_years: int | None = Field(default=None, ge=0)  # unset: no years term in the ceiling
    embed_new_per_run: int = Field(default=300, ge=0)  # model vectors per run; rest wait a run
    # A found job "fits" at this 0-100 score (web green, eval recall and precision).
    # Owner, 27 Nov 2026: 62. On Claude's labels: precision 0.82, recall 0.22, ~1,060 jobs.
    # Keep web/src/components/jobs/JobRow.tsx FIT_SCORE the same.
    fit_score: int = Field(default=62, ge=0, le=100)
    # What the match model embeds per job. "head": title + first 1,500 chars (the stored
    # vectors). "title_requirements": title twice + 600 chars from the requirements heading.
    # Changing it re-keys every vector: switch only with the one-off re-embed (stage 3 plan).
    embed_text: Literal["head", "title_requirements"] = "head"


class DiscoverySettings(BaseModel):
    """Stage 4 filters on new jobs before they are saved. Each drops jobs, so each stays
    off until the owner approves it after seeing the jobs it would drop
    (`evals/run_discovery_eval.py`). Turning one on applies to new jobs only; stored jobs
    change only after a RULES_VERSION bump or `job-agent recheck`."""

    # Keywords plus embedding similarity to the target roles (targeting.py); drop reason
    # off_target_title.
    title_filter: bool = False
    # Embedding step: drop only when an off-target role is closer by more than this.
    title_margin: float = Field(default=0.05, ge=0.0, le=1.0)
    # Region words in the title ("US Remote", "EMEA") and more non-India places (Seoul,
    # Taipei, "americas", "eu") in the location; drop reason outside_india.
    region_words: bool = False
    # Bluesky, Mastodon, Telegram and Reddit posts with no "Location:" line: read the place
    # from the post text; drop reason outside_india.
    social_location: bool = False
    # Owner, 1 Dec 2026: keep English jobs outside India as status "foreign" (the web's
    # Foreign tab) instead of dropping them; non-English ones drop as not_english.
    foreign_tab: bool = False


class OutreachSettings(BaseModel):
    jobs_per_day: int = Field(default=10, ge=1)  # jobs that get a first message per IST day
    first_emails_per_day: int = Field(default=20, ge=1)
    linkedin_invites_per_day: int = Field(default=20, ge=1)
    people_per_company: int = Field(default=2, ge=1, le=5)
    follow_up_days: list[int] = Field(default_factory=lambda: [4, 10])  # after the first email


class FormSettings(BaseModel):
    """Form helper rules that change live answers: each stays off until the owner approves it."""

    loose_options: bool = False  # "Yes" picks "Yes, I am": normalised text and prefixes
    personal_from_saved: bool = False  # personal questions answered from saved answers, as check


class Settings(BaseModel):
    daily_cap: int = 5
    per_portal_limit: int = 3
    min_pause_s: float = 20.0
    retention_days: int = 90
    close_after_clean_runs: int = Field(default=3, ge=1)  # misses before a found job is closed
    detail_fetch_cap: int = Field(default=200, ge=0)  # new jobs' text fetched one by one per run
    years_rounding: Literal["down", "nearest", "up"] = "down"
    fit_bar: int = Field(default=4, ge=1, le=5)
    max_years_asked: int = 6
    freetext_questions: Literal["pause_all", "owner_approved_drafts"] = "pause_all"
    llm: LLMSettings = LLMSettings()
    ranking: RankingSettings = RankingSettings()
    discovery: DiscoverySettings = DiscoverySettings()
    outreach: OutreachSettings = OutreachSettings()
    forms: FormSettings = FormSettings()
    repo_root: Path = REPO_ROOT
    config_dir: Path = Path.home() / ".config" / "jobagent"
    data_dir: Path = REPO_ROOT / "data"

    @property
    def stop_file(self) -> Path:
        return self.config_dir / "STOP"

    @property
    def lock_file(self) -> Path:
        return self.config_dir / "run.lock"

    @property
    def secrets_file(self) -> Path:
        return self.config_dir / "secrets.env"

    @property
    def audit_dir(self) -> Path:
        return self.data_dir / "audit"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "jobagent.sqlite3"


def load_settings(
    config_path: Path | None = None,
    *,
    config_dir: Path | None = None,
    data_dir: Path | None = None,
) -> Settings:
    """Read config.yaml; paths come from arguments or JOBAGENT_* env, never the cwd."""
    path = config_path or REPO_ROOT / "config.yaml"
    raw = yaml.safe_load(path.read_text()) if path.exists() else {}
    settings = Settings.model_validate(raw or {})
    env_config = os.environ.get("JOBAGENT_CONFIG_DIR")
    env_data = os.environ.get("JOBAGENT_DATA_DIR")
    chosen_config = config_dir or (Path(env_config) if env_config else None)
    chosen_data = data_dir or (Path(env_data) if env_data else None)
    if chosen_config:
        settings.config_dir = chosen_config.resolve()
    if chosen_data:
        settings.data_dir = chosen_data.resolve()
    return settings


def parse_env_file(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip("'\"")
    return values


def load_secrets(settings: Settings, *, export: bool = True) -> dict[str, str]:
    """Refuse to start unless the secrets file exists, is mode 0600 and is ours."""
    path = settings.secrets_file
    if not path.is_file():
        raise ConfigError(f"secrets file missing: {path}")
    info = path.stat()
    if stat.S_IMODE(info.st_mode) != 0o600:
        raise ConfigError(f"secrets file must be mode 0600: {path}")
    if info.st_uid != os.getuid():
        raise ConfigError(f"secrets file owned by another user: {path}")
    values = parse_env_file(path.read_text())
    if export:
        os.environ.update(values)
    return values


REQUIRED_ENV = ("JOBAGENT_OWNER_HASH", "JOBAGENT_SESSION_SECRET")
PRODUCTION_ENV = ("TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN", "GEMINI_API_KEY")
REMOTE_DB_SCHEMES = ("libsql://", "https://", "http://", "wss://", "ws://")


def is_production(env: Mapping[str, str]) -> bool:
    """Render sets RENDER on every service; JOBAGENT_ENV covers any other host."""
    return bool(env.get("RENDER")) or env.get("JOBAGENT_ENV", "").lower() == "production"


def check_config(env: Mapping[str, str] = os.environ) -> None:
    """Refuse to start with one error naming every missing setting. In production the
    database must be remote: a local file on a free host is wiped on the next restart."""
    needed = [*REQUIRED_ENV, *(PRODUCTION_ENV if is_production(env) else ())]
    missing = [name for name in needed if not env.get(name, "").strip()]
    if missing:
        raise ConfigError(f"missing required settings: {', '.join(missing)}")
    url = env.get("TURSO_DATABASE_URL", "").strip().lower()
    if is_production(env) and not url.startswith(REMOTE_DB_SCHEMES):
        raise ConfigError("TURSO_DATABASE_URL must be a remote database URL (libsql://...)")


def ensure_data_dir(settings: Settings) -> Path:
    """Create data/ as 0700 and refuse a loose or cloud-synced folder."""
    data = settings.data_dir
    lowered = str(data).lower()
    if any(marker in lowered for marker in SYNC_FOLDER_MARKERS):
        raise ConfigError(f"data dir is inside a cloud-synced folder: {data}")
    if not data.exists():
        data.mkdir(parents=True, mode=0o700)
        data.chmod(0o700)
    if stat.S_IMODE(data.stat().st_mode) & 0o077:
        raise ConfigError(f"data dir is group or world accessible: {data}")
    return data
