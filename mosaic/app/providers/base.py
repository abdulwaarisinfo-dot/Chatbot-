"""Common provider interface. Every adapter yields the same events so routes never
branch on provider."""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Optional

import httpx2 as httpx


class ProviderError(Exception):
    """`code` is stable and machine-readable; `user_message` is safe to show."""
    MESSAGES = {
        "unavailable": "This model is temporarily unavailable. Try another model.",
        "rate_limited": "The model provider is rate limiting requests. Try again shortly.",
        "timeout": "The model took too long to respond.",
        "bad_response": "The model returned an unreadable response.",
        "empty": "The model returned an empty response.",
        "refused": "The provider declined this request.",
    }

    def __init__(self, code: str, detail: str = "", retryable: bool | None = None):
        super().__init__(code)
        self.code = code
        # Retry only failures that are transient AND happened before any output. Bad keys/requests never retry.
        self.retryable = (code in ("unavailable", "rate_limited", "timeout")) if retryable is None else retryable
        self.detail = detail  # internal only, never sent to clients
        self.user_message = self.MESSAGES.get(code, self.MESSAGES["unavailable"])


@dataclass
class Delta:
    text: str


@dataclass
class Usage:
    """Normalised across vendors (see app/pricing.py): input includes cached; output includes reasoning."""
    input_tokens: Optional[int]
    output_tokens: Optional[int]
    cached_tokens: Optional[int] = None
    reasoning_tokens: Optional[int] = None
    cache_write_tokens: Optional[int] = None


Event = Delta | Usage


def map_status(status: int) -> ProviderError:
    if status == 429:
        return ProviderError("rate_limited", f"http {status}")
    if status in (400, 422):
        return ProviderError("refused", f"http {status}", retryable=False)
    # 401/403 (bad key) deliberately look like generic unavailability to end users, but are never retried.
    if status in (401, 402, 403, 404):
        return ProviderError("unavailable", f"http {status}", retryable=False)
    return ProviderError("unavailable", f"http {status}")


async def sse_lines(resp: httpx.Response) -> AsyncIterator[str]:
    async for line in resp.aiter_lines():
        if line.startswith("data:"):
            data = line[5:].strip()
            if data:
                yield data


def loads(data: str) -> dict:
    try:
        obj = json.loads(data)
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        raise ProviderError("bad_response", "invalid json chunk")


class Provider:
    name = ""
    base_url = ""

    def __init__(self, api_key: str, client: httpx.AsyncClient, timeout: float, options: dict | None = None):
        self.api_key = api_key
        self.client = client
        self.timeout = timeout
        self.options = options or {}
        self.cache_prefix = True  # callers set False when the prompt prefix is not stable across turns (see Anthropic adapter)

    async def stream(self, model: str, system: str, messages: list[dict], max_tokens: int) -> AsyncIterator[Event]:
        raise NotImplementedError
        yield  # pragma: no cover

    async def _post_stream(self, url: str, headers: dict, body: dict):
        """Opens the stream; maps transport/HTTP failures to ProviderError."""
        req = self.client.build_request("POST", url, headers=headers, json=body)
        try:
            resp = await self.client.send(req, stream=True)
        except httpx.TimeoutException:
            raise ProviderError("timeout")
        except httpx.HTTPError as e:
            raise ProviderError("unavailable", type(e).__name__)
        if resp.status_code >= 400:
            try:
                snippet = (await resp.aread())[:300].decode("utf-8", "replace")
            except Exception:
                snippet = ""
            await resp.aclose()
            perr = map_status(resp.status_code)
            perr.detail = f"{perr.detail} {snippet}".strip()  # internal log only; may name a rejected parameter, never shown to users
            raise perr
        return resp
