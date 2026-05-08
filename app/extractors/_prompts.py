"""Shared prompt helpers and constants for the local extraction chain."""

from __future__ import annotations

import json
from typing import Any

ALLOWED_REGIONS = (
    "ann_arbor",
    "ypsilanti",
    "washtenaw",
    "metro_detroit",
    "michigan",
    "national",
)

ALLOWED_CATEGORIES = (
    "rates",
    "inventory",
    "pricing",
    "municipal",
    "development",
    "permits",
    "taxes",
    "schools",
    "transportation",
    "employers",
    "rental",
    "local_news",
    "not_relevant",
)

ALLOWED_PRIORITIES = ("high", "medium", "low")

ALLOWED_SIGNAL_TYPES = (
    "buyer",
    "seller",
    "investor",
    "development",
    "rates",
    "inventory",
    "permits",
    "taxes",
    "schools",
    "transportation",
    "employers",
    "rental",
)

ALLOWED_SCOPE_LABELS = ("local", "regional", "state", "national")

JSON_ONLY_SYSTEM_SUFFIX = " Reply with ONLY a JSON object. No prose, no code fences."


def relevance_messages(
    title: str | None,
    raw_text: str,
    region: str | None,
    category: str | None,
) -> list[dict[str, str]]:
    return [
        {
            "role": "system",
            "content": (
                "You classify documents for local Ann Arbor / Washtenaw real estate agents."
                f"{JSON_ONLY_SYSTEM_SUFFIX}"
            ),
        },
        {
            "role": "user",
            "content": (
                "Classify whether this document is relevant to local real estate agents.\n"
                f"Allowed regions: {', '.join(ALLOWED_REGIONS)}\n"
                f"Allowed categories: {', '.join(ALLOWED_CATEGORIES)}\n"
                f"Allowed priorities: {', '.join(ALLOWED_PRIORITIES)}\n"
                "Required JSON schema:\n"
                '{'
                '"relevant": true|false, '
                '"region": "...", '
                '"category": "...", '
                '"priority": "...", '
                '"reason": "..."'
                '}\n'
                f"Source region: {region or 'unknown'}\n"
                f"Source category: {category or 'unknown'}\n"
                f"Title: {title or ''}\n"
                "Document text:\n"
                f"{raw_text}"
            ),
        },
    ]


def extraction_messages(
    chunk_text: str,
    url: str,
) -> list[dict[str, str]]:
    return [
        {
            "role": "system",
            "content": (
                "You extract facts from real estate documents. Every fact MUST include "
                "source_quote — an EXACT substring from the provided text. If you cannot "
                "find a verbatim quote supporting a fact, do NOT include it."
                f"{JSON_ONLY_SYSTEM_SUFFIX}"
            ),
        },
        {
            "role": "user",
            "content": (
                "Extract quote-backed facts from the text below.\n"
                f"Allowed regions: {', '.join(ALLOWED_REGIONS)}\n"
                f"Allowed categories: {', '.join(ALLOWED_CATEGORIES)}\n"
                "Required JSON schema:\n"
                '{'
                '"facts": ['
                '{'
                '"region": "...", '
                '"category": "...", '
                '"fact": "...", '
                '"metric_name": "...", '
                '"metric_value": <number or null>, '
                '"metric_unit": "...", '
                '"effective_date": "YYYY-MM-DD or null", '
                '"confidence": 0.0-1.0, '
                '"source_quote": "EXACT substring of input", '
                '"source_url": "<url>"'
                '}'
                ']'
                '}\n'
                f"URL: {url}\n"
                "Text chunk:\n"
                f"{chunk_text}"
            ),
        },
    ]


def signal_messages(
    geography: str,
    category: str,
    facts: list[dict[str, Any]],
) -> list[dict[str, str]]:
    facts_json = json.dumps(facts, sort_keys=True, default=str)
    return [
        {
            "role": "system",
            "content": (
                "You generate concise signals for local Ann Arbor real estate agents. "
                "Use only the facts provided. Do NOT add facts."
                f"{JSON_ONLY_SYSTEM_SUFFIX}"
            ),
        },
        {
            "role": "user",
            "content": (
                f"Group region: {geography}\n"
                f"Group category: {category}\n"
                f"Allowed signal types: {', '.join(ALLOWED_SIGNAL_TYPES)}\n"
                f"Allowed regions: {', '.join(ALLOWED_REGIONS)}\n"
                f"Allowed scope labels: {', '.join(ALLOWED_SCOPE_LABELS)}\n"
                "Required JSON schema:\n"
                '{'
                '"signal_type": "...", '
                '"headline": "...", '
                '"summary": "...", '
                '"implication_for_agents": "...", '
                '"confidence": 0.0-1.0, '
                '"region": "...", '
                '"scope_label": "..."'
                '}\n'
                "Facts:\n"
                f"{facts_json}"
            ),
        },
    ]
