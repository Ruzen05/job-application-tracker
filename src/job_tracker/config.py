"""Application configuration loaded from environment variables and ``.env``."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True)
class Settings:
    """Runtime settings for database, IMAP, LLM fallback, and web server."""

    db_path: Path = Path("data/job_tracker.db")
    web_host: str = "127.0.0.1"
    web_port: int = 8000

    imap_host: str = ""
    imap_port: int = 993
    imap_user: str = ""
    imap_password: str = ""
    imap_folder: str = "INBOX"
    imap_use_ssl: bool = True

    llm_provider: str = "none"
    llm_model: str = "llama3.2"
    llm_api_key: str = ""
    llm_base_url: str = ""
    llm_timeout: float = 15.0

    @classmethod
    def from_env(
        cls,
        db_path: Path | None = None,
        *,
        load_dotenv_file: bool = True,
    ) -> Settings:
        """Build settings from environment variables (optionally loading ``.env``)."""
        if load_dotenv_file:
            load_dotenv()

        resolved_db = db_path or Path(os.getenv("JOB_TRACKER_DB_PATH", "data/job_tracker.db"))
        return cls(
            db_path=resolved_db,
            web_host=os.getenv("JOB_TRACKER_WEB_HOST", "127.0.0.1"),
            web_port=int(os.getenv("JOB_TRACKER_WEB_PORT", "8000")),
            imap_host=os.getenv("JOB_TRACKER_IMAP_HOST", ""),
            imap_port=int(os.getenv("JOB_TRACKER_IMAP_PORT", "993")),
            imap_user=os.getenv("JOB_TRACKER_IMAP_USER", ""),
            imap_password=os.getenv("JOB_TRACKER_IMAP_PASSWORD", ""),
            imap_folder=os.getenv("JOB_TRACKER_IMAP_FOLDER", "INBOX"),
            imap_use_ssl=_parse_bool(os.getenv("JOB_TRACKER_IMAP_USE_SSL"), True),
            llm_provider=os.getenv("JOB_TRACKER_LLM_PROVIDER", "none").strip().lower(),
            llm_model=os.getenv("JOB_TRACKER_LLM_MODEL", "llama3.2").strip(),
            llm_api_key=os.getenv("JOB_TRACKER_LLM_API_KEY", "").strip(),
            llm_base_url=os.getenv("JOB_TRACKER_LLM_BASE_URL", "").strip(),
            llm_timeout=float(os.getenv("JOB_TRACKER_LLM_TIMEOUT", "15.0")),
        )
