"""Helpers for OpenAI-compatible API endpoint construction."""
from __future__ import annotations


def openai_v1_base_url(api_base: str) -> str:
    """Return an API base ending in exactly one ``/v1`` segment."""
    base = str(api_base or "").strip().rstrip("/")
    if base.lower().endswith("/v1"):
        return base
    return base + "/v1"


def openai_v1_url(api_base: str, path: str) -> str:
    return openai_v1_base_url(api_base) + "/" + path.lstrip("/")
