"""LLM clients.

Groq, OpenAI and local servers (``LLM_PROVIDER=local``: Ollama, llama.cpp, vLLM,
LM Studio) all expose the OpenAI ``/chat/completions`` API, so a single small
httpx client serves every provider (no vendor SDKs). Features: retries with exponential backoff honouring
``Retry-After``, JSON mode and token-usage accounting.

``LLM_PROVIDER=offline`` uses no LLM at all: every agent component has a
deterministic heuristic implementation (see ``app/agent/components.py``), which
keeps the system fully functional – and testable – without API keys.
"""

from __future__ import annotations

import json
import logging
import random
import re
import time
from dataclasses import dataclass, field

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)

DEFAULT_MODELS = {
    "groq": ("llama-3.3-70b-versatile", "llama-3.1-8b-instant"),
    "openai": ("gpt-4o-mini", "gpt-4o-mini"),
    # Ollama tag names; llama.cpp's server answers with whatever model it loaded. Override with LLM_MODEL.
    "local": ("qwen2.5:1.5b-instruct", "qwen2.5:1.5b-instruct"),
}


class LLMError(RuntimeError):
    pass


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    calls: int = 0
    by_model: dict[str, int] = field(default_factory=dict)


class OpenAICompatibleLLM:
    def __init__(
        self,
        *,
        provider: str,
        base_url: str,
        api_key: str,
        model: str,
        fast_model: str,
        timeout: float = 30.0,
        max_retries: int = 3,
        transport: httpx.BaseTransport | None = None,
    ):
        self.provider = provider
        self.model = model
        self.fast_model = fast_model
        self.max_retries = max_retries
        self.usage = Usage()
        # keyless local servers get no Authorization header at all (an empty "Bearer " confuses some proxies)
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=httpx.Timeout(timeout, connect=10.0),
            transport=transport,
        )

    @property
    def name(self) -> str:
        return f"{self.provider}:{self.model}"

    def _payload(self, messages, temperature, max_tokens, json_mode, fast, stream) -> dict:
        body = {
            "model": self.fast_model if fast else self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": stream,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        return body

    def _post(self, body: dict) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                resp = self._client.post("/chat/completions", json=body)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
            else:
                if resp.status_code < 400:
                    return resp
                if resp.status_code not in (408, 409, 429, 500, 502, 503, 504):
                    raise LLMError(f"{self.provider} returned HTTP {resp.status_code}: {resp.text[:300]}")
                last_exc = LLMError(f"{self.provider} HTTP {resp.status_code}")
                retry_after = resp.headers.get("retry-after")
                if retry_after and retry_after.replace(".", "", 1).isdigit() and attempt < self.max_retries:
                    time.sleep(min(float(retry_after), 10.0))
                    continue
            if attempt < self.max_retries:
                time.sleep(min(8.0, 0.5 * 2**attempt) + random.random() * 0.25)
        raise LLMError(f"{self.provider} request failed after retries: {last_exc}")

    def chat(
        self,
        messages: list[dict],
        *,
        temperature: float = 0.1,
        max_tokens: int = 700,
        json_mode: bool = False,
        fast: bool = False,
    ) -> str:
        body = self._payload(messages, temperature, max_tokens, json_mode, fast, stream=False)
        data = self._post(body).json()
        try:
            content = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError("Malformed completion response") from exc
        usage = data.get("usage") or {}
        self.usage.calls += 1
        self.usage.prompt_tokens += int(usage.get("prompt_tokens", 0))
        self.usage.completion_tokens += int(usage.get("completion_tokens", 0))
        self.usage.by_model[body["model"]] = self.usage.by_model.get(body["model"], 0) + 1
        return content

    def chat_json(self, messages: list[dict], *, fast: bool = True, max_tokens: int = 300) -> dict:
        """JSON-mode completion that always yields a dict, or raises LLMError.

        Small models do not always follow the requested shape: a bare list is wrapped as
        ``{"items": [...]}`` and prose around the JSON object is stripped.
        """
        raw = self.chat(messages, temperature=0.0, max_tokens=max_tokens, json_mode=True, fast=fast)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            start, end = raw.find("{"), raw.rfind("}")
            if not (start >= 0 and end > start):
                raise LLMError("Model did not return JSON") from None
            try:
                data = json.loads(raw[start : end + 1])
            except json.JSONDecodeError:
                raise LLMError("Model did not return valid JSON") from None
        if isinstance(data, list):
            return {"items": data}
        if not isinstance(data, dict):
            raise LLMError(f"Model returned JSON {type(data).__name__}, expected an object")
        return data


def as_bool(value) -> bool:
    """Interpret a model-produced flag: ``"false"`` / ``"no"`` / ``0`` are False (``bool("false")`` is True)."""
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "y", "1", "attack"}
    return bool(value)


def as_int_list(value) -> list[int]:
    """Interpret a model-produced list of numbers: ``[1, "3"]``, ``2``, ``"1, 3"`` or ``[{"id": 2}]``."""
    if value is None or isinstance(value, bool):
        return []
    if isinstance(value, int | float):
        return [int(value)]
    if isinstance(value, str):
        return [int(n) for n in re.findall(r"\d+", value)]
    if isinstance(value, dict):
        return as_int_list(next(iter(value.values()), None))
    if isinstance(value, list | tuple):
        return [n for item in value for n in as_int_list(item)]
    return []


def build_llm(settings: Settings) -> OpenAICompatibleLLM | None:
    if settings.llm_provider == "offline":
        return None
    model, fast = DEFAULT_MODELS[settings.llm_provider]
    if settings.llm_provider == "groq":
        base_url, key = settings.groq_base_url, settings.groq_api_key
    elif settings.llm_provider == "local":
        base_url, key = settings.local_llm_base_url, settings.local_llm_api_key
    else:
        base_url, key = settings.openai_base_url, settings.openai_api_key
    return OpenAICompatibleLLM(
        provider=settings.llm_provider,
        base_url=base_url,
        api_key=key or "",
        model=settings.llm_model or model,
        fast_model=settings.llm_fast_model or settings.llm_model or fast,
        timeout=settings.llm_timeout_seconds,
    )
