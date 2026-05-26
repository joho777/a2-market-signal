"""OpenAI-compatible chat client for the verifier role in A2 Market Signal.

GPT acts as the verifier and editor-in-chief. It operates only on facts that
were already extracted from source documents and are already backed by source
quotes. It does not perform raw extraction from documents; that remains the
local LLM's responsibility.

Callers must fail closed on GPT errors. If verification or briefing generation
fails here, downstream code must not emit a briefing.
"""

from __future__ import annotations

import argparse
import os

import requests

try:
    from dotenv import load_dotenv
except ModuleNotFoundError:  # pragma: no cover - local fallback for bare environments.
    def load_dotenv():
        return False

from app.utils.logging import get_logger

load_dotenv()

LOGGER = get_logger("openai_client")

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-5.5"


class OpenAIClientError(Exception):
    """Raised when the OpenAI-compatible chat client cannot complete a request."""


def _normalize_base_url(base_url: str) -> str:
    return base_url.rstrip("/")


def _get_api_key() -> str:
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key or "PLACEHOLDER" in api_key.upper():
        raise OpenAIClientError("missing or placeholder API key")
    return api_key


def _get_base_url() -> str:
    return _normalize_base_url(os.getenv("OPENAI_BASE_URL", DEFAULT_BASE_URL))


def _get_model(model: str | None) -> str:
    resolved_model = model or os.getenv("OPENAI_MODEL", DEFAULT_MODEL)
    if not resolved_model or not resolved_model.strip():
        raise OpenAIClientError("missing model")
    return resolved_model.strip()


def _validate_messages(messages: list[dict]) -> None:
    if not isinstance(messages, list) or not messages:
        raise OpenAIClientError("messages must be a non-empty list")

    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            raise OpenAIClientError(f"message at index {index} must be a dict")
        role = message.get("role")
        content = message.get("content")
        if not isinstance(role, str) or not role.strip():
            raise OpenAIClientError(f"message at index {index} missing role")
        if not isinstance(content, str) or not content.strip():
            raise OpenAIClientError(f"message at index {index} missing content")


def _parse_response(payload: object, requested_model: str) -> dict:
    if not isinstance(payload, dict):
        raise OpenAIClientError("malformed response: expected JSON object")

    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise OpenAIClientError("malformed response: missing choices")

    first_choice = choices[0]
    if not isinstance(first_choice, dict):
        raise OpenAIClientError("malformed response: invalid first choice")

    message = first_choice.get("message")
    if not isinstance(message, dict):
        raise OpenAIClientError("malformed response: missing message")

    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise OpenAIClientError("empty response content")

    response_model = payload.get("model")
    if not isinstance(response_model, str) or not response_model.strip():
        response_model = requested_model

    return {
        "content": content,
        "raw": payload,
        "model": response_model,
    }


def openai_chat(
    messages: list[dict],
    temperature: float = 1.0,
    max_tokens: int = 2048,
    timeout: int = 120,
    model: str | None = None,
) -> dict:
    """Call OpenAI-compatible /chat/completions."""
    api_key = _get_api_key()
    _validate_messages(messages)

    resolved_model = _get_model(model)
    url = f"{_get_base_url()}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": resolved_model,
        "messages": messages,
        "max_completion_tokens": max_tokens,
    }

    try:
        response = requests.post(
            url,
            headers=headers,
            json=payload,
            timeout=timeout,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        raise OpenAIClientError(f"request failed: {exc}") from exc

    try:
        response_payload = response.json()
    except ValueError as exc:
        raise OpenAIClientError("malformed response: invalid JSON") from exc

    for retry in range(3):
        result = _parse_response(response_payload, resolved_model)
        content_text = result.get("content", "")
        if content_text and content_text.strip():
            return result
        if retry < 2:
            import logging
            logging.getLogger("openai_client").warning(
                "Empty response from model=%s, retry %d/3", resolved_model, retry + 1
            )
            response = requests.post(
                url, headers=headers, json=payload, timeout=timeout
            )
            response.raise_for_status()
            response_payload = response.json()
    raise OpenAIClientError("empty response content after 3 retries")


def smoke_test() -> bool:
    """Validate the API key without making an API call."""
    _get_api_key()
    return True


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="OpenAI verifier-role chat client.")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Make a real API call. Without this flag, only key validation runs.",
    )
    parser.add_argument(
        "--prompt",
        default="Hello",
        help="Prompt to send when --live is set.",
    )
    return parser


def _run_cli() -> int:
    parser = _build_cli_parser()
    args = parser.parse_args()

    try:
        if args.live:
            result = openai_chat(
                messages=[{"role": "user", "content": args.prompt}],
                temperature=1.0,
            )
            print("PASS")
            print(result["content"])
            return 0

        smoke_test()
        print("PASS")
        return 0
    except OpenAIClientError as exc:
        LOGGER.error("openai client check failed: %s", exc)
        print("FAIL")
        print(str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(_run_cli())
