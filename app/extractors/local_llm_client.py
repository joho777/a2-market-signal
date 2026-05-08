"""Local OpenAI-compatible chat client for the extraction pipeline.

CLI:
    python -m app.extractors.local_llm_client
    python -m app.extractors.local_llm_client --prompt "Hello"
"""

from __future__ import annotations

import argparse
import os
import sys

import requests

try:
    from dotenv import load_dotenv
except ModuleNotFoundError:  # pragma: no cover - local fallback for bare environments.
    def load_dotenv():
        return False


load_dotenv()

DEFAULT_BASE_URL = "http://localhost:8090/v1"
DEFAULT_API_KEY = "not-needed-for-local"
DEFAULT_TIMEOUT_SECONDS = 60
DEFAULT_MAX_TOKENS = 1024
SMOKE_TEST_MESSAGES = [{"role": "user", "content": "Reply with a short acknowledgement."}]


class LocalLLMError(Exception):
    """Raised when the local LLM endpoint cannot return usable content."""


def _base_url() -> str:
    return os.getenv("LOCAL_BASE_URL", DEFAULT_BASE_URL).rstrip("/")


def _model_name() -> str:
    model_name = os.getenv("LOCAL_MODEL_NAME", "").strip()
    if not model_name:
        raise LocalLLMError("LOCAL_MODEL_NAME is not set")
    return model_name


def _api_key() -> str:
    return os.getenv("LOCAL_API_KEY", DEFAULT_API_KEY)


def local_chat(
    messages: list[dict],
    temperature: float = 0.0,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict:
    """Call local OpenAI-compatible /chat/completions endpoint."""
    payload = {
        "model": _model_name(),
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    headers = {
        "Authorization": f"Bearer {_api_key()}",
        "Content-Type": "application/json",
    }
    endpoint = f"{_base_url()}/chat/completions"

    try:
        response = requests.post(
            endpoint,
            headers=headers,
            json=payload,
            timeout=timeout,
        )
        response.raise_for_status()
        response_json = response.json()
        content = response_json["choices"][0]["message"]["content"]
    except requests.exceptions.Timeout as exc:
        raise LocalLLMError(f"timeout after {timeout}s") from exc
    except requests.exceptions.RequestException as exc:
        raise LocalLLMError(f"http error: {exc}") from exc
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise LocalLLMError("malformed response") from exc

    if not isinstance(content, str) or not content.strip():
        raise LocalLLMError("empty response")

    return {
        "content": content,
        "raw": response_json,
        "model": response_json.get("model", payload["model"]),
    }


def _smoke_result() -> dict:
    return local_chat(
        SMOKE_TEST_MESSAGES,
        temperature=0.0,
        max_tokens=32,
        timeout=DEFAULT_TIMEOUT_SECONDS,
    )


def smoke_test() -> bool:
    """Send a minimal prompt; return True if endpoint responds with non-empty content."""
    result = _smoke_result()
    return bool(result["content"].strip())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Smoke test the local LLM client.")
    parser.add_argument("--prompt", help="Inline prompt to send to the local model.")
    args = parser.parse_args(argv)

    try:
        if args.prompt:
            result = local_chat(
                [{"role": "user", "content": args.prompt}],
                temperature=0.0,
                max_tokens=DEFAULT_MAX_TOKENS,
                timeout=DEFAULT_TIMEOUT_SECONDS,
            )
            print(result["content"])
            return 0

        result = _smoke_result()
        preview = result["content"].strip().replace("\n", " ")
        print(f"PASS: {preview[:200]}")
        return 0
    except LocalLLMError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
