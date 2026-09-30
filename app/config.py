"""
app.config
==========

Typed, centralised access to every environment variable the service reads.

Why this exists:
  - One place defines defaults, types and names so the rest of the code never
    touches os.environ directly.
  - `.env.example` documents the same variables for humans; this file enforces
    them for the program.

Usage:
    from app.config import settings
    settings.payswift_base_url

`settings` is a module-level singleton built once at import time. Values come
from the process environment (docker compose injects them via env_file); a
local `.env` is also read when present for convenience during development.
"""

from __future__ import annotations

from functools import cached_property

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All runtime configuration, validated at startup."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Core service ---
    app_port: int = Field(default=8000)

    # --- PaySwift ---
    payswift_base_url: str = Field(default="http://payswift:8081")

    # --- Database ---
    # Optional full SQLAlchemy URL override. When set (e.g. DATABASE_URL=sqlite://
    # in tests) it wins over the assembled Postgres URL below.
    database_url_override: str = Field(default="", alias="DATABASE_URL")

    # --- Postgres ---
    postgres_host: str = Field(default="db")
    postgres_port: int = Field(default=5432)
    postgres_db: str = Field(default="disputes")
    postgres_user: str = Field(default="disputes")
    postgres_password: str = Field(default="disputes")

    # --- Redis ---
    redis_url: str = Field(default="redis://redis:6379/0")

    # --- LLM providers ---
    groq_api_key: str = Field(default="")
    gemini_api_key: str = Field(default="")
    groq_model_primary: str = Field(default="openai/gpt-oss-120b")
    groq_model_secondary: str = Field(default="openai/gpt-oss-20b")
    groq_prompt_guard_model: str = Field(default="meta-llama/llama-prompt-guard-2-86m")
    gemini_model_fallback: str = Field(default="gemini-flash-lite-latest")

    # --- Ops UI auth ---
    ops_username: str = Field(default="ops")
    ops_password: str = Field(default="change-me")

    # --- Agent tuning ---
    agent_deadline_seconds: float = Field(default=8.0)
    agent_max_steps: int = Field(default=4)
    autopay_max_rupees: int = Field(default=200)
    autopay_max_per_day: int = Field(default=1)
    dispute_window_days: int = Field(default=7)

    @cached_property
    def database_url(self) -> str:
        """SQLAlchemy URL. Honours DATABASE_URL override, else builds Postgres."""
        if self.database_url_override:
            return self.database_url_override
        return (
            f"postgresql+psycopg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @cached_property
    def llm_enabled(self) -> bool:
        """True when at least one provider key is present.

        When False the agent runs in deterministic-only mode (used in CI so the
        build never depends on an external LLM being reachable).
        """
        return bool(self.groq_api_key or self.gemini_api_key)


settings = Settings()
