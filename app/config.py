"""Runtime configuration, read once from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


def _db_url() -> str:
    url = os.getenv("DATABASE_URL", f"sqlite:///{ROOT / 'twiggy.db'}")
    # Neon / Supabase / Render hand out postgres:// URLs; SQLAlchemy needs the psycopg driver named.
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


@dataclass(frozen=True)
class Settings:
    database_url: str = _db_url()
    data_dir: Path = Path(os.getenv("DATA_DIR", str(ROOT / "data")))
    port: int = int(os.getenv("PORT", "8000"))
    public_base_url: str = os.getenv("PUBLIC_BASE_URL", "")  # e.g. https://twiggy.example.com

    # Auth
    token_ttl_days: int = int(os.getenv("TOKEN_TTL_DAYS", "30"))
    eval_token_enabled: bool = _bool("EVAL_TOKEN_ENABLED", True)

    # Ordering rules (enforced in code, see app/guardrails.py)
    confirmation_ttl_seconds: int = int(os.getenv("CONFIRMATION_TTL_SECONDS", "600"))
    high_value_threshold: int = int(os.getenv("HIGH_VALUE_THRESHOLD", "2000"))
    max_qty_per_item: int = int(os.getenv("MAX_QTY_PER_ITEM", "25"))
    delivery_fee: int = int(os.getenv("DELIVERY_FEE", "0"))
    enforce_open_hours: bool = _bool("ENFORCE_OPEN_HOURS", False)
    max_delivery_km: float = float(os.getenv("MAX_DELIVERY_KM", "20"))

    # ETA model
    rider_speed_kmph: float = float(os.getenv("RIDER_SPEED_KMPH", "24"))
    road_factor: float = float(os.getenv("ROAD_FACTOR", "1.3"))
    pickup_buffer_min: int = int(os.getenv("PICKUP_BUFFER_MIN", "4"))

    # Order simulator: real seconds per simulated minute
    sim_seconds_per_minute: float = float(os.getenv("SIM_SECONDS_PER_MINUTE", "2"))

    # Genie agent / LLM (any OpenAI-compatible endpoint: Gemini, Groq, OpenRouter, OpenAI)
    agent_mode: str = os.getenv("GENIE_AGENT", "auto")  # auto | llm | rules
    llm_base_url: str = os.getenv("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
    llm_api_key: str = os.getenv("LLM_API_KEY", "")
    llm_model: str = os.getenv("LLM_MODEL", "gemini-2.5-flash")
    llm_price_in_per_m: float = float(os.getenv("LLM_PRICE_IN_PER_M", "0.30"))  # USD per 1M input tokens
    llm_price_out_per_m: float = float(os.getenv("LLM_PRICE_OUT_PER_M", "2.50"))
    llm_max_steps: int = int(os.getenv("LLM_MAX_STEPS", "6"))
    # Protect a small free quota: max LLM requests per UTC day (0 = unlimited). Beyond it, or on a
    # provider error such as 429, Genie answers with the offline planner instead of failing.
    llm_daily_request_cap: int = int(os.getenv("LLM_DAILY_REQUEST_CAP", "0"))
    mcp_internal_url: str = os.getenv("MCP_INTERNAL_URL", "")

    def internal_mcp_url(self) -> str:
        return self.mcp_internal_url or f"http://127.0.0.1:{self.port}/mcp"

    def resolved_agent_mode(self) -> str:
        if self.agent_mode in {"llm", "rules"}:
            return self.agent_mode
        return "llm" if self.llm_api_key else "rules"


settings = Settings()
