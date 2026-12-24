# Bounty Scout — measured v1 vs v2 results

Run on 23 Dec 2026, offline replay of snapshots fetched once the same day
(`runs/snapshot.log`). Same 6 public listings, 2 scan passes each version,
byte-identical input. Console proof: `runs/v1.log`, `runs/v2.log`,
`runs/tests.log` (7 tests, OK). Span exports: `traces/v1.json` (41 spans),
`traces/v2.json` (19 spans).

## The listings (fixed set)

| Listing | Snapshot result |
|---|---|
| DEV Sentry Agent Tracing Challenge | HTTP 200, 94,218 bytes |
| DEV Presage SmartSpectra Challenge | HTTP 200, 100,205 bytes |
| Superteam Build Station Winter Challenge | HTTP 200, 72,384 bytes |
| Superteam TokenPocket Holiday Creator Challenge | HTTP 200, 66,251 bytes |
| Devpost Twilio Voice AI Hackathon | **HTTP 403 (bot-check)** |
| Devpost Open Agentic Web Challenge | **connection dropped (bot-check)** |

Live fetch durations at snapshot time: 2,286–2,963 ms per page. The two
Devpost pages are the real broken tool calls in this experiment — v1 retries
each of them immediately on every pass, v2 negative-caches the failure.

## Measured table (exact numbers from the trace summaries)

| Metric | v1 | v2 | Change |
|---|---:|---:|---:|
| Listings × passes | 6 × 2 | 6 × 2 | — |
| Fetch tool calls | 16 | 6 | −62.5% |
| Fetch errors (broken calls) | 8 | 2 | −75% |
| Total tool calls | 32 | 14 | −56.25% |
| Broken tool calls (all `fetch_listing`) | 8 | 2 | −75% |
| Model calls | 8 | 4 | −50% |
| Input tokens (regex-tokenizer estimate) | 209,264 | 1,948 | **−99.07%** |
| Output tokens (estimate) | 118 | 60 | −49.15% |
| Spans recorded | 41 | 19 | — |
| Final ranking | identical | identical | quality preserved |

Per-model-call input tokens: v1 = 26,976 / 28,406 / 25,671 / 23,579 (repeated
in pass 2); v2 = 634 / 839 / 177 / 298. That is the whole story in one line:
v1 paid ~25k tokens per listing to re-read navigation, scripts and markup;
v2 pays a few hundred for the lines that contain the prize and deadline.

## Latency (reported, not headlined)

In the recorded paired run (`runs/v1.log` / `runs/v2.log`): model-call time
total 140.6 ms (v1) vs 1.0 ms (v2), p95 61.5 ms vs 0.4 ms, wall time
280.1 ms vs 17.1 ms. Caveat: the model is a local deterministic stand-in,
so its latency is local text processing over the prompt and varies
noticeably between runs (other v1 runs measured 150.3–349.3 ms total). The token and call counts above are
deterministic and identical on every run; treat latency as directional
only. With a real hosted model, the token reduction is what would dominate
both latency and cost. In v2 the slowest tool is `extract_fields` —
extraction is the remaining local cost,
and it is what buys the 99% token cut.

## What the traces proved

1. **Wasted tokens:** 209,264 input tokens to summarise 4 readable listings
   twice — 99.07% of that was raw HTML the model never needed.
2. **Broken tool calls:** both Devpost listings fail (403 / dropped
   connection). v1 turned 2 real failures into 8 broken calls by retrying
   immediately on every pass. v2 negative-caches: 2 broken calls, agent
   still completes and ranks the other 4.
3. **Redundant work:** pass 2 re-fetched and re-summarised unchanged pages.
   v2's cache skips fetch + model for unchanged listings (model calls 8 → 4).
4. **A latent crash:** v1's `score_listing` raises `ValueError` when no
   prize is extracted (covered by a unit test; it did not trigger on this
   listing set because every readable page had a prize). v2 returns 0.0.

## Honest limitations

- Token counts are regex-tokenizer **estimates** measured on the real
  prompts, not provider-billed tokens. The model is a local stand-in behind
  the same interface; swapping in a real model changes the tokenizer, not
  the conclusion (raw HTML vs extracted text).
- Prize/deadline extraction is heuristic regex: e.g. it reads the $3,000
  prize pool on the DEV pages and can pick a start date instead of the
  deadline. Ranking was identical in v1 and v2, which is the comparison
  that matters here; extraction accuracy is a separate improvement.
- Offline replay: fetch durations in the runs are local snapshot reads.
  Real network fetch times are in `snapshots/*.meta.json` (2.3–3.0 s/page),
  which is exactly why v1's 10 extra fetches would hurt more live.
- No Sentry DSN was available during this build, so these numbers come from
  the local span export (`traces/*.json`), which records the identical span
  tree/attributes the Sentry SDK path sends. The SDK path was verified
  against real sentry-sdk 3.1.0 with a localhost DSN (spans created, flush
  clean; nothing was sent to Sentry). Real dashboard screenshots require
  the owner's DSN.
