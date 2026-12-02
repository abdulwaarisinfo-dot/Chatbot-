# Test Mosaic yourself on your own computer (no keys, no spending, no deployment)

**What you will be using:** the REAL Mosaic app (real login, database, credits, screens). The only fake part is the AI: replies come from a local stand-in that repeats your message back, prefixed `[DEMO: simulated ... reply]`. So you can judge the product's behaviour and look, but NOT the quality of real model answers. That needs your developer's live-provider testing.

## 1. Start it (2 minutes)
Requirements: Python 3.13 and the packages in `requirements.txt` (`pip install -r requirements.txt` once; pymongo/boto3 are not needed for the demo).
```
cd mosaic
python tools/demo_server.py
```
Open http://127.0.0.1:8000. The console says `AI replies are SIMULATED`. Your data lives in `data/demo/` (delete that folder to start fresh). It only listens on your own computer.
Port busy? `python tools/demo_server.py --port 8100`.
To also try the real e-mail-confirmation flow: `python tools/demo_server.py --verify` (confirmation and reset links are printed in the console as `[DEV MAIL, not sent]`; open them in the browser).

## 2. Click-through checklist (what you should see)
| # | Do this | Expected |
|---|---|---|
| 1 | Open the home page | Plans, model list and FAQ show; "Start for free" works |
| 2 | Sign up with a password under 10 characters | Red message "Use at least 10 characters" |
| 3 | Sign up properly | You land in the app with **30 credits**, plan Free |
| 4 | Type "hello", press Enter | Answer streams in word by word; credits drop (e.g. 30 to 29) |
| 5 | Ask something containing the word **long** | A long answer streams slowly; press the stop button: it halts, keeps the partial text, shows "Stopped" |
| 6 | Ask something containing the word **fail** | A friendly error with Retry; your credits do NOT change |
| 7 | Open the model dropdown | 4 models are greyed "· Pro plan"; the rest work. Pick another model and send |
| 8 | Reload the page, click the conversation in the sidebar | Whole conversation is back |
| 9 | Hover a sidebar item (always visible on a phone) | Star, rename, archive, delete work; the search box filters; "Archived" shows archived ones |
| 10 | Click Compare as a free user | Message "available on Pro and Ultimate" |
| 11 | Usage and billing | Balance, plan cards, request history matching what you spent. No Upgrade button appears because no payment provider is configured: the page says so |
| 12 | Settings: Export my data | A JSON file downloads |
| 13 | Type Urdu text | It is shown right-to-left, survives reload |
| 14 | **Become admin to test paid features:** in a second terminal run `python -m app.cli make-admin you@example.com` (use the same `DATABASE_PATH=data/demo/demo.db` variable), reload, open Admin | Users table; click **Plan**, type `pro`; click **Credits**, type `500` and a reason |
| 15 | Back as that user (reload): Compare tab | Pick three models, ask once: three answers stream side by side; tick one as best; "Synthesize answers" merges them, labelled AI-generated |
| 16 | In Compare ask: `compare with fail anthropic` | Two answers plus a Claude pane saying the model is unavailable with Retry; you are charged for two answers only |
| 17 | Documents (Pro): upload a .txt, then in chat click the paperclip and type its number | Reply says how much context was sent (document included). A renamed .exe is refused |
| 18 | Projects (Pro): create, open, rename, delete | Works |
| 19 | Settings: Delete my account (wrong password first, then right) | Wrong is refused; right deletes everything and signs you out; login no longer works |
| 20 | Narrow the browser window to phone width | No sideways scrolling; hamburger menu opens the sidebar |

## 3. Run the automatic browser tests
Needs node and `npm i playwright && npx playwright install chromium`:
```
tools/run_acceptance.sh
```
It starts its own throwaway demo servers, drives a real browser through 41 checks, writes `docs/acceptance/results*.json` and screenshots, and exits non-zero on any failure.

## 4. Using a MongoDB of your own (optional)
`python tools/demo_server.py --mongo "mongodb+srv://USER:PASS@cluster/mosaic_test"` (needs `pip install pymongo`; refuses anything not local or named `*_test`). **This path has never been run by me against a real server.** Real-MongoDB verification is `docs/REAL_MONGODB_TESTING.md`.

## 5. What this guide cannot tell you
Real answer quality, real streaming speed, real prices charged, payments, real e-mail delivery, real hosting behaviour. See `docs/ACCEPTANCE_REPORT.md`.
