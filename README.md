# Bounty Scout — tracing the agent that hunts my bounties

A small Python agent that scans public bounty/hackathon listings, extracts
prize / deadline / eligibility with tools, asks a model to summarise each
listing, and ranks what is worth entering. I run two scan passes (morning +
evening) over the same 6 listings I actually track.

Instrumented with **Sentry Agent Tracing** (manual GenAI spans, Python SDK):

```
invoke_agent Bounty Scout            gen_ai.invoke_agent
├── execute_tool fetch_listing       gen_ai.execute_tool
├── execute_tool extract_fields      gen_ai.execute_tool
├── chat <model>                     gen_ai.chat  (token usage on the span)
└── execute_tool score_listing       gen_ai.execute_tool
```

## v1 vs v2 (the experiment)

Same listings, same model interface, byte-identical input (snapshots):

- **v1 (naive):** re-fetches every page on every pass, stuffs the **raw HTML**
  into the model prompt, immediately retries failed fetches, and its score
  tool crashes when no prize can be extracted.
- **v2 (fixed):** fetch cache (including negative caching of bot-check
  failures), **extract-before-prompt** (only prize/deadline/eligibility lines
  reach the model), unchanged listings skip the model call, score tool
  tolerates a missing prize.

Measured result (see `RESULTS.md` for the full table and caveats):
input tokens **209,264 → 1,948**, model calls **8 → 4**, fetches **16 → 6**,
broken tool calls **8 → 2**, same final ranking.

## Run it (offline, no keys, no spending)

```bash
python3 bounty_scout.py --snapshot     # fetch each public listing once (6 pages)
python3 bounty_scout.py --version v1   # naive agent, local trace JSON
python3 bounty_scout.py --version v2   # fixed agent, local trace JSON
python3 -m unittest -v                 # tests
```

Snapshots are replayed by default so runs are reproducible and sites are not
hit repeatedly. Add `--live` to fetch for real.

## Send traces to Sentry

The free Sentry Developer plan includes Agent Tracing (1 user). Create a
project, then:

```bash
pip install -r requirements.txt
export SENTRY_DSN='<your DSN>'         # env only — never commit it
python3 bounty_scout.py --version v1
python3 bounty_scout.py --version v2
```

The exact same spans then appear in Sentry under **Dashboards → AI Agents**
(releases `bounty-scout@v1` / `bounty-scout@v2`, conversations
`bounty-scout-v1` / `bounty-scout-v2`). Without a DSN, spans are recorded
locally to `traces/v1.json` / `traces/v2.json` in the same shape.

## About the model

By default the model is a deterministic local stand-in
(`mock-extractive-v1`) behind the same `call_model()` interface, so anyone
can reproduce the experiment with no API key. Token counts are **measured on
the real prompts** with a regex tokenizer and labelled as estimates — they
are not provider-billed tokens. The waste being measured (raw HTML vs
extracted text in the prompt) is a property of the prompt, not of the model.
To use a real model, set `MODEL_API_KEY`, `MODEL_API_BASE`, `MODEL_NAME`
(any OpenAI-compatible endpoint) — nothing else changes.

## Files

- `bounty_scout.py` — agent, tools, model interface, Sentry instrumentation
- `test_bounty_scout.py` — offline tests (incl. Sentry wiring via a stub SDK)
- `snapshots/` — the 6 public listing pages as fetched once, with metadata
- `traces/` — local span exports for v1 and v2
- `runs/` — console output of the snapshot, both runs, and the tests
- `RESULTS.md` — measured before/after table with caveats
- `screenshots/` — Sentry AI Agents dashboard + v1/v2 trace waterfalls

Listing data is public; the agent creates no accounts and submits nothing.
Built with AI assistance.
