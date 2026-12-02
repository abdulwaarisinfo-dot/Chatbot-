from __future__ import annotations

import httpx2 as httpx

from .base import Delta, Provider, ProviderError, Usage, loads, sse_lines


class Anthropic(Provider):
    name = "anthropic"
    base_url = "https://api.anthropic.com/v1/messages"

    def _cache_marked(self, system, messages, cache_prefix):
        """Prompt caching is opt-in on the wire. Put ONE breakpoint on the last block of the last message: the vendor caches
        the whole prefix (system + earlier turns) up to it, and the next turn, whose prefix starts with the same blocks,
        reads it back. Skipped (plain request, identical to the pre-caching behaviour) when disabled, when the prompt is
        below the configured size (vendors silently skip caching below their minimum, but writing costs 1.25x, so we do not
        ask), or when the caller says the prefix is not stable (document excerpts in the system prompt change every turn,
        so a write would never be read)."""
        if not (self.options.get("prompt_cache") and cache_prefix and messages):
            return messages
        size = len(system or "") + sum(len(m["content"]) for m in messages if isinstance(m.get("content"), str))
        if size < int(self.options.get("cache_min_chars", 12000)):
            return messages
        last = messages[-1]
        if not isinstance(last.get("content"), str):
            return messages
        marked = {**last, "content": [{"type": "text", "text": last["content"], "cache_control": {"type": "ephemeral"}}]}
        return [*messages[:-1], marked]  # the stored history is never mutated

    async def stream(self, model, system, messages, max_tokens):
        body = {"model": model, "max_tokens": max_tokens, "messages": self._cache_marked(system, messages, self.cache_prefix), "stream": True}
        if system:
            body["system"] = system
        resp = await self._post_stream(self.base_url,
                                       {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"}, body)
        in_tok = out_tok = cached = thinking = created = None
        try:
            async for data in sse_lines(resp):
                obj = loads(data)
                t = obj.get("type")
                if t == "content_block_delta":
                    text = (obj.get("delta") or {}).get("text")
                    if text:
                        yield Delta(text)
                elif t == "message_start":
                    u = (obj.get("message") or {}).get("usage") or {}
                    # input_tokens EXCLUDES cache reads/writes on this API; add them back so input = everything sent
                    cached = u.get("cache_read_input_tokens") or 0
                    created = u.get("cache_creation_input_tokens") or 0
                    in_tok = (u.get("input_tokens") or 0) + cached + created
                elif t == "message_delta":
                    mu = obj.get("usage") or {}
                    out_tok = mu.get("output_tokens", out_tok)  # cumulative; includes thinking tokens
                    thinking = (mu.get("output_tokens_details") or {}).get("thinking_tokens", thinking)
                    if "cache_read_input_tokens" in mu or "cache_creation_input_tokens" in mu:  # newer API versions restate them cumulatively
                        cached = mu.get("cache_read_input_tokens", cached) or 0
                        created = mu.get("cache_creation_input_tokens", created) or 0
                        if mu.get("input_tokens") is not None:
                            in_tok = mu["input_tokens"] + cached + created
                elif t == "error":
                    raise ProviderError("unavailable", str(obj.get("error", {}).get("type")))
            yield Usage(in_tok, out_tok, cached, thinking, created)
        except httpx.TimeoutException:
            raise ProviderError("timeout")
        except httpx.HTTPError as e:
            raise ProviderError("unavailable", type(e).__name__)
        finally:
            await resp.aclose()
