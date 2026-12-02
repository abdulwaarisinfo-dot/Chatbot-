from __future__ import annotations

import httpx2 as httpx

from .base import Delta, Provider, ProviderError, Usage, loads, sse_lines


class OpenAICompat(Provider):
    """Chat Completions streaming. OpenAI and DeepSeek share this wire format."""
    chat_path = "/chat/completions"
    max_param = "max_tokens"  # DeepSeek's documented OpenAI-format parameter

    async def stream(self, model, system, messages, max_tokens):
        msgs = ([{"role": "system", "content": system}] if system else []) + messages
        body = {"model": model, "messages": msgs, "stream": True,
                "stream_options": {"include_usage": True}, self.max_param: max_tokens}
        resp = await self._post_stream(self.base_url + self.chat_path,
                                       {"Authorization": f"Bearer {self.api_key}"}, body)
        try:
            async for data in sse_lines(resp):
                if data == "[DONE]":
                    break
                obj = loads(data)
                for ch in obj.get("choices") or []:
                    text = (ch.get("delta") or {}).get("content")
                    if text:
                        yield Delta(text)
                u = obj.get("usage")
                if u:
                    pd, cd = u.get("prompt_tokens_details") or {}, u.get("completion_tokens_details") or {}
                    cached = pd.get("cached_tokens")
                    if cached is None:
                        cached = u.get("prompt_cache_hit_tokens")  # DeepSeek's documented name for the same thing
                    # prompt_tokens includes cached tokens; completion_tokens includes reasoning tokens (both vendors)
                    # GPT-5.6+ also reports cache_write_tokens (billed at 1.25x input). Field name per OpenAI's own migration notes;
                    # NOT confirmed against a live response here.
                    yield Usage(u.get("prompt_tokens"), u.get("completion_tokens"), cached, cd.get("reasoning_tokens"),
                                pd.get("cache_write_tokens"))
        except httpx.TimeoutException:
            raise ProviderError("timeout")
        except httpx.HTTPError as e:
            raise ProviderError("unavailable", type(e).__name__)
        finally:
            await resp.aclose()


class OpenAI(OpenAICompat):
    name = "openai"
    base_url = "https://api.openai.com/v1"
    max_param = "max_completion_tokens"  # max_tokens is deprecated and unsupported on reasoning models (OpenAI API reference)


class DeepSeek(OpenAICompat):
    name = "deepseek"
    base_url = "https://api.deepseek.com"
