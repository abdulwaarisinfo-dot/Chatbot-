"""Builds the list of models that are *actually* usable right now:
provider key present AND model id configured AND not disabled by an admin."""
from __future__ import annotations

import datetime

import httpx2 as httpx

from .. import db
from ..config import Settings
from .anthropic import Anthropic
from .base import Provider
from .gemini import Gemini
from .openai_compat import DeepSeek, OpenAI

CLASSES = {"openai": OpenAI, "anthropic": Anthropic, "gemini": Gemini, "deepseek": DeepSeek}
PLAN_ORDER = {"free": 0, "pro": 1, "ultimate": 2}


def make_client(timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=10.0), follow_redirects=False)


def model_catalog(settings: Settings, include_unavailable: bool = False) -> list[dict]:
    cat = settings.catalog()
    with db.read(settings.db_path) as c:
        disabled = {r[0] for r in c.execute("SELECT model_id FROM model_settings WHERE enabled=0")}
    out = []
    for m in cat["models"]:
        name = (settings.api_model(m["api_model_env"]) if m.get("api_model_env") else "") or m.get("api_model", "")
        if name == "":
            name = ""
        priced = bool(m.get("pricing_versions"))  # a model we cannot cost is a model we cannot sell
        configured = bool(settings.provider_key(m["provider"])) and bool(name) and priced
        credits = m["credits"]
        today = datetime.date.today().isoformat()
        for step in sorted(m.get("credits_schedule", []), key=lambda x: x["from"]):
            if today >= step["from"]:
                credits = step["credits"]  # dated price changes are configuration, not code
        enabled = m["id"] not in disabled
        available = configured and enabled
        if available or include_unavailable:
            out.append({**m, "credits": credits, "configured": configured, "enabled": enabled, "available": available,
                        "model_name": name})
    return out


def get_model(settings: Settings, model_id: str) -> dict | None:
    for m in model_catalog(settings):
        if m["id"] == model_id:
            return m
    return None


def build_provider(settings: Settings, provider: str, client: httpx.AsyncClient) -> Provider:
    options = ({"prompt_cache": settings.anthropic_prompt_cache, "cache_min_chars": settings.anthropic_cache_min_chars}
               if provider == "anthropic" else None)
    return CLASSES[provider](settings.provider_key(provider), client, settings.provider_timeout_s, options)
