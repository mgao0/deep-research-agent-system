"""
Provider-agnostic LLM completion interface.

To add a new provider: subclass LLMBackend, implement complete(), and register
it in get_llm(). Set LLM_PROVIDER env var to select the backend at runtime.
"""

import os
from dataclasses import dataclass
from typing import List, Dict, Optional

from shared.models import DEFAULT_LLM_MODEL


# ── Normalized exceptions ──────────────────────────────────────────────────────

class RateLimitError(Exception):
    pass

class ServiceDownError(Exception):
    pass

class LLMTimeoutError(Exception):
    pass


# ── Response ───────────────────────────────────────────────────────────────────

@dataclass
class LLMResponse:
    text: str
    input_tokens: int
    output_tokens: int


# ── Backend interface ──────────────────────────────────────────────────────────

class LLMBackend:
    model_name: str

    async def complete(self, messages: List[Dict], max_tokens: int, system: Optional[str] = None) -> LLMResponse:
        raise NotImplementedError


# ── Anthropic backend ──────────────────────────────────────────────────────────

class AnthropicBackend(LLMBackend):
    def __init__(self):
        import anthropic
        self.model_name = os.environ.get("LLM_MODEL", DEFAULT_LLM_MODEL)
        self._client = anthropic.AsyncAnthropic(api_key=os.environ["ANTHROPIC_API_KEY"])

    async def complete(self, messages: List[Dict], max_tokens: int, system: Optional[str] = None) -> LLMResponse:
        import anthropic
        try:
            kwargs = dict(model=self.model_name, max_tokens=max_tokens, messages=messages)
            if system:
                kwargs["system"] = system
            response = await self._client.messages.create(**kwargs)
            return LLMResponse(
                text=response.content[0].text,
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
            )
        except anthropic.RateLimitError as e:
            raise RateLimitError(str(e)) from e
        except anthropic.APITimeoutError as e:
            raise LLMTimeoutError(str(e)) from e
        except (anthropic.InternalServerError, anthropic.APIConnectionError) as e:
            raise ServiceDownError(str(e)) from e


# ── Singleton ──────────────────────────────────────────────────────────────────

_backend: Optional[LLMBackend] = None


def get_llm() -> LLMBackend:
    global _backend
    if _backend is None:
        provider = os.environ.get("LLM_PROVIDER", "anthropic")
        if provider == "anthropic":
            _backend = AnthropicBackend()
        else:
            raise ValueError(f"Unknown LLM_PROVIDER: {provider!r}")
    return _backend
