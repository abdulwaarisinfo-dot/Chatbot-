from __future__ import annotations

import httpx2 as httpx

from .base import Delta, Provider, ProviderError, Usage, loads, sse_lines


class Gemini(Provider):
    name = "gemini"
    base_url = "https://generativelanguage.googleapis.com/v1beta/models"

    async def stream(self, model, system, messages, max_tokens):
        contents = [{"role": "model" if m["role"] == "assistant" else "user",
                     "parts": [{"text": m["content"]}]} for m in messages]
        body = {"contents": contents, "generationConfig": {"maxOutputTokens": max_tokens}}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        url = f"{self.base_url}/{model}:streamGenerateContent?alt=sse"
        resp = await self._post_stream(url, {"x-goog-api-key": self.api_key}, body)
        usage = None
        try:
            async for data in sse_lines(resp):
                obj = loads(data)
                for cand in obj.get("candidates") or []:
                    for part in (cand.get("content") or {}).get("parts") or []:
                        if part.get("text"):
                            yield Delta(part["text"])
                um = obj.get("usageMetadata")
                if um:
                    # candidatesTokenCount EXCLUDES thinking tokens, which are billed as output: add them (they were
                    # silently dropped before, under-reporting cost). promptTokenCount already includes cached tokens.
                    thoughts = um.get("thoughtsTokenCount") or 0
                    out = (um.get("candidatesTokenCount") or 0) + thoughts
                    usage = Usage(um.get("promptTokenCount"), out if (um.get("candidatesTokenCount") is not None or thoughts) else None,
                                  um.get("cachedContentTokenCount"), thoughts or None)
            if usage:
                yield usage
        except httpx.TimeoutException:
            raise ProviderError("timeout")
        except httpx.HTTPError as e:
            raise ProviderError("unavailable", type(e).__name__)
        finally:
            await resp.aclose()
