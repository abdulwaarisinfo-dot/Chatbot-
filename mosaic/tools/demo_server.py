"""LOCAL DEMO SERVER. EVERY AI REPLY FROM THIS SERVER IS SIMULATED. No provider is contacted, no key is needed, nothing is spent.
It runs the REAL Mosaic app (real database layer, real auth, real credit accounting, real catalogue and prices, real UI); only the four model vendors are replaced by a
local stand-in that streams a reply which echoes your message. Use it to try the product's behaviour; it says nothing about the quality of real model answers.

  python tools/demo_server.py                       # SQLite file in ./data/demo (development convenience)
  python tools/demo_server.py --mongo mongodb://... # your own DISPOSABLE MongoDB (refuses anything that is not 127.0.0.1/localhost or a name ending _test unless --i-know)
  open http://127.0.0.1:8000  ->  Sign up (no e-mail check in demo mode)

Magic words in a prompt: "fail" -> every stand-in vendor returns an error (to see the refund path); "fail anthropic" (or openai/gemini/deepseek) -> only that vendor fails (partial comparison); "long" -> a long, slowly streamed answer (to try Stop).
Admin: python -m app.cli make-admin you@example.com  (with the same DATABASE_PATH=./data/demo/demo.db)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(_text_of(c.get("text", "") if isinstance(c, dict) else c) for c in content)
    return ""


def _last_user_and_count(prov: str, body: dict) -> tuple[str, int, int]:
    if prov == "gemini":
        turns = body.get("contents", [])
        texts = [" ".join(p.get("text", "") for p in t.get("parts", [])) for t in turns]
        roles = [t.get("role", "user") for t in turns]
    else:
        turns = body.get("messages", [])
        texts = [_text_of(t.get("content", "")) for t in turns]
        roles = [t.get("role", "user") for t in turns]
    last = next((t for t, r in zip(reversed(texts), reversed(roles)) if r == "user"), "")
    ctx_chars = sum(len(t) for t in texts) + len(_text_of(body.get("system", ""))) + len(_text_of((body.get("systemInstruction") or {}).get("parts", "")))
    return last, len(texts), ctx_chars


def reply_text(prov: str, last: str, n_turns: int, ctx_chars: int) -> str:
    short = last.strip().replace("\n", " ")
    short = short if len(short) <= 300 else short[:300] + "..."
    t = f"[DEMO: simulated {prov} reply, no real model was used] You wrote: \"{short}\". The model was sent {n_turns} message(s) of context ({ctx_chars} characters)."
    if "long" in last.lower():
        t += " " + " ".join(f"This is filler sentence {i} of a deliberately long simulated answer." for i in range(1, 60))
    return t


def build_transport(httpx):
    class _Stream(httpx.AsyncByteStream):  # delivers chunks over time, so the browser really sees incremental output
        def __init__(self, chunks: list[bytes], delay: float):
            self.chunks, self.delay = chunks, delay

        async def __aiter__(self):
            for c in self.chunks:
                await asyncio.sleep(self.delay)
                yield c

    class DemoTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            host = request.url.host
            prov = {"api.openai.com": "openai", "api.anthropic.com": "anthropic", "generativelanguage.googleapis.com": "gemini", "api.deepseek.com": "deepseek"}.get(host)
            body = json.loads(await request.aread())
            last, n, ctx = _last_user_and_count(prov or "", body)
            if prov is None:
                return httpx.Response(403, json={"error": "demo server blocks every non-vendor host"})
            low = last.lower()
            named = [v for v in ("openai", "anthropic", "gemini", "deepseek") if v in low]
            if "fail" in low and (not named or prov in named):  # "fail" breaks every vendor; "fail anthropic" breaks only that one (to see a partial comparison)
                return httpx.Response(500, json={"error": "simulated vendor failure"})
            words = reply_text(prov, last, n, ctx).split(" ")
            pieces = [w + " " for w in words]
            tin, tout = max(1, ctx // 4), max(1, len(pieces))
            sse = lambda o: f"data: {json.dumps(o)}\n\n".encode()
            if prov in ("openai", "deepseek"):
                chunks = [sse({"choices": [{"delta": {"content": p}}]}) for p in pieces] + [sse({"choices": [], "usage": {"prompt_tokens": tin, "completion_tokens": tout}}), b"data: [DONE]\n\n"]
            elif prov == "anthropic":
                chunks = [sse({"type": "message_start", "message": {"usage": {"input_tokens": tin}}})] + [sse({"type": "content_block_delta", "delta": {"text": p}}) for p in pieces] + [sse({"type": "message_delta", "usage": {"output_tokens": tout}})]
            else:
                chunks = [sse({"candidates": [{"content": {"parts": [{"text": p}]}}]}) for p in pieces] + [sse({"candidates": [{"content": {"parts": [{"text": ""}]}}], "usageMetadata": {"promptTokenCount": tin, "candidatesTokenCount": tout}})]
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Stream(chunks, 0.03))
    return DemoTransport()


def make_app(db_path: str, upload_dir: str, verify: bool = False, base_url: str = "http://127.0.0.1:8000"):
    for p in ("OPENAI", "ANTHROPIC", "GEMINI", "DEEPSEEK"):
        os.environ[f"{p}_API_KEY"] = "demo-not-a-real-key"
    os.environ.update(DATABASE_PATH=db_path, UPLOAD_DIR=upload_dir, REQUIRE_EMAIL_VERIFICATION="true" if verify else "false", DEV_LOG_EMAILS="1", APP_ENV="development", APP_BASE_URL=base_url, BILLING_WEBHOOK_SECRET="demo-" + "x" * 32)
    import httpx2 as httpx

    from app.config import Settings
    from app.main import create_app
    return create_app(Settings(), http_client=httpx.AsyncClient(transport=build_transport(httpx)))


def main() -> int:
    ap = argparse.ArgumentParser(description="Mosaic local demo server (SIMULATED model replies)")
    ap.add_argument("--host", default="127.0.0.1"); ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--data-dir", default=str(ROOT / "data" / "demo")); ap.add_argument("--mongo", default="")
    ap.add_argument("--verify", action="store_true", help="require e-mail verification like production; links are printed in this console (no mail is sent)")
    ap.add_argument("--i-know", action="store_true", help="allow a MongoDB URI that is not local / *_test")
    a = ap.parse_args()
    if a.host not in ("127.0.0.1", "localhost"):
        print("The demo server only binds to localhost: it has simulated AI and relaxed e-mail checks and must never face the internet."); return 2
    if a.mongo:
        if not a.i_know and not ("127.0.0.1" in a.mongo or "localhost" in a.mongo or "_test" in a.mongo):
            print("Refusing: use a local MongoDB or a database whose name ends in _test (or pass --i-know)."); return 2
        db_path = a.mongo
    else:
        Path(a.data_dir).mkdir(parents=True, exist_ok=True); db_path = str(Path(a.data_dir) / "demo.db")
    Path(a.data_dir).mkdir(parents=True, exist_ok=True)
    app = make_app(db_path, str(Path(a.data_dir) / "uploads"), a.verify, f"http://{a.host}:{a.port}")
    print("\n" + "=" * 78 + "\n  MOSAIC DEMO: AI replies are SIMULATED. No provider is contacted. Nothing is spent.\n  Database: " + ("MongoDB (yours)" if a.mongo else db_path) + f"\n  Open http://{a.host}:{a.port}\n" + "=" * 78 + "\n")
    import uvicorn
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
