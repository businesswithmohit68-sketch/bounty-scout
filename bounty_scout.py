#!/usr/bin/env python3
"""
Bounty Scout — a small agent that scans public bounty/hackathon listings,
extracts prize/deadline/eligibility with tools, asks a model to summarise
each listing, and ranks what is worth entering.

It is instrumented with Sentry Agent Tracing (manual GenAI spans):
    invoke_agent Bounty Scout            (gen_ai.invoke_agent)
    ├── execute_tool fetch_listing       (gen_ai.execute_tool)
    ├── execute_tool extract_fields      (gen_ai.execute_tool)
    ├── chat <model>                     (gen_ai.chat, token usage)
    └── execute_tool score_listing       (gen_ai.execute_tool)

Two versions of the same agent, same listings, same model interface:
  v1  naive: re-fetches every page on every scan pass, stuffs the RAW HTML
      into the model prompt, retries failed fetches immediately, and its
      score tool crashes when a prize cannot be extracted.
  v2  fixed: fetch cache (incl. negative caching of bot-check failures),
      extract-before-prompt (only the useful text reaches the model),
      unchanged listings skip the model call entirely, score tool
      tolerates a missing prize.

Model: by default a deterministic local stand-in (`mock-extractive-v1`)
behind the exact same call_model() interface, so the whole experiment
runs offline with no API key and no spending. Token counts are measured
on the real prompts with a regex tokenizer (labelled estimates, not
provider-billed tokens). Set MODEL_API_KEY / MODEL_API_BASE / MODEL_NAME
to swap in any OpenAI-compatible endpoint; nothing else changes.

Sentry: set SENTRY_DSN (env only, never commit it) and install
sentry-sdk; the same spans then go to Sentry. Without a DSN, spans are
still recorded locally and exported as JSON (traces/<version>.json).

Listings are fetched once into snapshots/ (respectful: 6 public pages,
identified User-Agent) and replayed offline by default, so v1 and v2 see
byte-identical input. Use --live to fetch for real.
"""

from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SNAPSHOT_DIR = ROOT / "snapshots"
TRACE_DIR = ROOT / "traces"
USER_AGENT = "BountyScout/1.0 (personal bounty tracker; public listings only)"

# Fixed set of real public listing pages (the ones I actually track).
LISTINGS = [
    {"slug": "dev-sentry", "name": "DEV Sentry Agent Tracing Challenge",
     "url": "https://dev.to/challenges/sentry-2026-12-02"},
    {"slug": "dev-presage", "name": "DEV Presage SmartSpectra Challenge",
     "url": "https://dev.to/challenges/presage-2026-12-09"},
    {"slug": "superteam-build-station", "name": "Superteam Build Station Winter Challenge",
     "url": "https://superteam.fun/earn/listing/build-station-winter-challenge-race-updates"},
    {"slug": "superteam-tokenpocket", "name": "Superteam TokenPocket Holiday Creator Challenge",
     "url": "https://superteam.fun/earn/listing/tokenpocket-holiday-creator-challenge"},
    {"slug": "devpost-twilio", "name": "Devpost Twilio Voice AI Hackathon",
     "url": "https://twilio.devpost.com/"},
    {"slug": "devpost-agentic-web", "name": "Devpost Open Agentic Web Challenge",
     "url": "https://cognizant-agenticweb.devpost.com/"},
]

MODEL_NAME = os.environ.get("MODEL_NAME", "mock-extractive-v1")
TOKEN_RE = re.compile(r"\w+|[^\w\s]")


def count_tokens(text: str) -> int:
    """Regex-tokenizer estimate of the tokens in `text` (measured, not billed)."""
    return len(TOKEN_RE.findall(text))


# --------------------------------------------------------------------------
# Tracing: local JSON recorder + optional Sentry Agent Tracing spans
# --------------------------------------------------------------------------

class Tracer:
    def __init__(self, version: str):
        self.version = version
        self.spans: list[dict] = []
        self._stack: list[dict] = []
        self._t0 = time.perf_counter()
        self.sentry = None
        dsn = os.environ.get("SENTRY_DSN", "").strip()
        if dsn:
            try:
                import sentry_sdk
                sentry_sdk.init(
                    dsn=dsn,
                    traces_sample_rate=1.0,
                    release=f"bounty-scout@{version}",
                    environment=os.environ.get("SENTRY_ENVIRONMENT", "local"),
                )
                self.sentry = sentry_sdk
                print(f"[sentry] DSN found in env — spans will be sent to Sentry "
                      f"(release bounty-scout@{version})")
            except ImportError:
                print("[sentry] SENTRY_DSN is set but sentry-sdk is not installed; "
                      "run: pip install -r requirements.txt  (continuing with local traces)")
        else:
            print("[sentry] no SENTRY_DSN in env — recording local trace JSON only")

    @contextmanager
    def span(self, op: str, name: str, attributes: dict | None = None):
        attrs = dict(attributes or {})
        record = {
            "name": name, "op": op,
            "parent": self._stack[-1]["name"] if self._stack else None,
            "start_offset_ms": round((time.perf_counter() - self._t0) * 1000, 3),
            "attributes": attrs, "status": "ok",
        }
        sentry_span = None
        cm = None
        if self.sentry is not None:
            # sentry-sdk 3.x: op is the "sentry.op" attribute; 2.x: op= kwarg.
            try:
                cm = self.sentry.start_span(
                    name=name, attributes={"sentry.op": op, **attrs})
            except TypeError:
                cm = self.sentry.start_span(op=op, name=name)
            sentry_span = cm.__enter__()
            for k, v in attrs.items():
                self._set_attr(sentry_span, k, v)
        self._stack.append(record)
        start = time.perf_counter()
        try:
            yield SpanHandle(record, sentry_span, self)
        except Exception as exc:
            record["status"] = "error"
            record["attributes"]["error.type"] = type(exc).__name__
            if sentry_span is not None:
                self._set_attr(sentry_span, "error.type", type(exc).__name__)
                try:
                    sentry_span.set_status("internal_error")
                except Exception:
                    pass
            raise
        finally:
            record["duration_ms"] = round((time.perf_counter() - start) * 1000, 3)
            self._stack.pop()
            self.spans.append(record)
            if cm is not None:
                cm.__exit__(None, None, None)

    @staticmethod
    def _set_attr(span, key, value):
        try:
            span.set_attribute(key, value)
        except Exception:
            try:
                span.set_data(key, value)
            except Exception:
                pass

    def flush(self):
        if self.sentry is not None:
            self.sentry.flush(timeout=10)


class SpanHandle:
    def __init__(self, record, sentry_span, tracer):
        self.record, self.sentry_span, self.tracer = record, sentry_span, tracer

    def set_attribute(self, key, value):
        self.record["attributes"][key] = value
        if self.sentry_span is not None:
            self.tracer._set_attr(self.sentry_span, key, value)


# --------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------

class FetchError(Exception):
    def __init__(self, status: int, url: str):
        super().__init__(f"HTTP {status} fetching {url}")
        self.status = status


def _live_fetch(url: str) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:  # bot-checks also drop the connection outright
        return 0, f"{type(e).__name__}: {e}"


def snapshot_all() -> None:
    """Fetch each public listing exactly once and save it for offline replay."""
    SNAPSHOT_DIR.mkdir(exist_ok=True)
    for listing in LISTINGS:
        if (SNAPSHOT_DIR / f"{listing['slug']}.meta.json").exists():
            print(f"{listing['slug']}: snapshot exists, skipping (delete to re-fetch)")
            continue
        start = time.perf_counter()
        status, body = _live_fetch(listing["url"])
        duration = round((time.perf_counter() - start) * 1000, 1)
        (SNAPSHOT_DIR / f"{listing['slug']}.html").write_text(body, encoding="utf-8")
        meta = {"url": listing["url"], "http_status": status, "bytes": len(body.encode()),
                "fetch_duration_ms": duration,
                "fetched_at_utc": datetime.now(timezone.utc).isoformat()}
        (SNAPSHOT_DIR / f"{listing['slug']}.meta.json").write_text(
            json.dumps(meta, indent=2), encoding="utf-8")
        print(f"{listing['slug']}: HTTP {status}, {meta['bytes']} bytes, {duration} ms")
        time.sleep(1)  # be polite


def tool_fetch_listing(tracer: Tracer, listing: dict, live: bool) -> str:
    """Tool: fetch_listing(url) -> raw HTML. Raises FetchError on HTTP >= 400."""
    with tracer.span("gen_ai.execute_tool", "execute_tool fetch_listing", {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": "fetch_listing",
            "gen_ai.agent.name": "Bounty Scout",
            "gen_ai.tool.call.arguments": json.dumps({"url": listing["url"]}),
    }) as span:
        if live:
            status, body = _live_fetch(listing["url"])
        else:
            meta = json.loads((SNAPSHOT_DIR / f"{listing['slug']}.meta.json")
                              .read_text(encoding="utf-8"))
            status = meta["http_status"]
            body = (SNAPSHOT_DIR / f"{listing['slug']}.html").read_text(encoding="utf-8")
        span.set_attribute("http.response.status_code", status)
        span.set_attribute("bounty_scout.bytes", len(body.encode()))
        if status == 0 or status >= 400:
            raise FetchError(status, listing["url"])
        return body


PRIZE_RE = re.compile(r"\$\s?([\d,]{3,})|([\d,]{3,})\s?(?:USDC|USD)")
DEADLINE_RE = re.compile(
    r"(?:December|January|February)\s+\d{1,2}(?:,?\s*20\d\d)?|"
    r"\d{1,2}\s+(?:Dec|Jan|Feb)[a-z]*\s+20\d\d", re.I)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


def strip_html(raw: str) -> str:
    text = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw)
    text = re.sub(r"(?s)<[^>]+>", "\n", text)
    text = html_lib.unescape(text)
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def tool_extract_fields(tracer: Tracer, listing: dict, raw_html: str) -> dict:
    """Tool: extract_fields(html) -> {title, prize_usd, deadline_text, useful_text}."""
    with tracer.span("gen_ai.execute_tool", "execute_tool extract_fields", {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": "extract_fields",
            "gen_ai.agent.name": "Bounty Scout",
            "gen_ai.tool.call.arguments": json.dumps({"listing": listing["slug"]}),
    }) as span:
        text = strip_html(raw_html)
        title_m = TITLE_RE.search(raw_html)
        title = html_lib.unescape(title_m.group(1)).strip() if title_m else listing["name"]
        prizes = [int((a or b).replace(",", "")) for a, b in PRIZE_RE.findall(text)]
        deadline_m = DEADLINE_RE.search(text)
        # The only lines the model actually needs: prize / deadline / eligibility.
        useful = [ln for ln in text.splitlines()
                  if re.search(r"\$|USDC|prize|winner|deadline|ends|eligible|18\+|"
                               r"December|January", ln, re.I)][:40]
        fields = {
            "title": title,
            "prize_usd": max(prizes) if prizes else None,
            "deadline_text": deadline_m.group(0) if deadline_m else None,
            "useful_text": "\n".join(useful)[:4000],
        }
        span.set_attribute("bounty_scout.prize_found", fields["prize_usd"] is not None)
        span.set_attribute("bounty_scout.useful_chars", len(fields["useful_text"]))
        return fields


def tool_score_listing(tracer: Tracer, listing: dict, fields: dict, version: str) -> float:
    """Tool: score(prize, deadline) -> 0..100. v1 crashes on a missing prize."""
    with tracer.span("gen_ai.execute_tool", "execute_tool score_listing", {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": "score_listing",
            "gen_ai.agent.name": "Bounty Scout",
            "gen_ai.tool.call.arguments": json.dumps(
                {"listing": listing["slug"], "prize_usd": fields["prize_usd"]}),
    }) as span:
        prize = fields["prize_usd"]
        if prize is None and version == "v1":
            raise ValueError("score_listing: prize_usd is None")
        score = 0.0 if prize is None else min(100.0, prize / 100.0)
        if fields["deadline_text"]:
            score += 5.0
        span.set_attribute("bounty_scout.score", score)
        return score


# --------------------------------------------------------------------------
# Model (local stand-in by default; OpenAI-compatible endpoint if configured)
# --------------------------------------------------------------------------

def call_model(prompt: str) -> str:
    api_key = os.environ.get("MODEL_API_KEY", "").strip()
    if api_key:  # optional real model; same interface, provider-reported usage
        base = os.environ.get("MODEL_API_BASE", "https://api.openai.com/v1").rstrip("/")
        payload = json.dumps({"model": MODEL_NAME, "messages": [
            {"role": "user", "content": prompt}]}).encode()
        req = urllib.request.Request(
            f"{base}/chat/completions", data=payload,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {api_key}"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read())
        return data["choices"][0]["message"]["content"]
    # Deterministic local stand-in: scans the prompt for the facts it needs.
    # Its latency is real measured work over the real prompt, so a prompt
    # stuffed with raw HTML genuinely costs more time and tokens.
    prizes = PRIZE_RE.findall(prompt)
    deadline = DEADLINE_RE.search(prompt)
    top = max((int((a or b).replace(",", "")) for a, b in prizes), default=None)
    return (f"Prize: {top if top is not None else 'not stated'}; "
            f"deadline: {deadline.group(0) if deadline else 'not stated'}; "
            f"verdict: {'worth entering' if top and top >= 500 else 'check rules first'}.")


def model_call(tracer: Tracer, listing: dict, prompt: str) -> str:
    with tracer.span("gen_ai.chat", f"chat {MODEL_NAME}", {
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": "local" if MODEL_NAME.startswith("mock") else "openai-compatible",
            "gen_ai.request.model": MODEL_NAME,
            "gen_ai.agent.name": "Bounty Scout",
            "gen_ai.input.messages": json.dumps(
                [{"role": "user", "content": prompt[:2000]}]),
    }) as span:
        reply = call_model(prompt)
        span.set_attribute("gen_ai.response.model", MODEL_NAME)
        span.set_attribute("gen_ai.usage.input_tokens", count_tokens(prompt))
        span.set_attribute("gen_ai.usage.output_tokens", count_tokens(reply))
        span.set_attribute("gen_ai.output.messages", json.dumps(
            [{"role": "assistant", "content": reply}]))
        return reply


# --------------------------------------------------------------------------
# Agent loop: two scan passes over the same listings (morning + evening)
# --------------------------------------------------------------------------

def run_agent(version: str, live: bool) -> dict:
    tracer = Tracer(version)
    results: dict[str, dict] = {}
    cache: dict[str, dict] = {}   # v2 only: url -> {hash, fields, summary, score} / {error}
    run_start = time.perf_counter()

    with tracer.span("gen_ai.invoke_agent", "invoke_agent Bounty Scout", {
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": "Bounty Scout",
            "gen_ai.conversation.id": f"bounty-scout-{version}",
            "bounty_scout.version": version,
            "bounty_scout.listings": len(LISTINGS),
            "bounty_scout.passes": 2,
    }):
        for pass_no in (1, 2):
            for listing in LISTINGS:
                slug = listing["slug"]
                # --- fetch (v2: cache, incl. negative caching) ---
                if version == "v2" and listing["url"] in cache:
                    cached = cache[listing["url"]]
                    if "error" in cached:
                        results[slug] = {"name": listing["name"], "score": 0.0,
                                         "summary": f"unreachable (cached): {cached['error']}"}
                        continue
                    # Unchanged listing: reuse fields/summary/score, no model call.
                    results[slug] = cached["result"]
                    continue
                try:
                    raw = tool_fetch_listing(tracer, listing, live)
                except FetchError as e:
                    if version == "v1":
                        # Naive immediate retry of a bot-check page: same 403.
                        try:
                            raw = tool_fetch_listing(tracer, listing, live)
                        except FetchError:
                            results[slug] = {"name": listing["name"], "score": 0.0,
                                             "summary": f"unreachable: HTTP {e.status}"}
                            continue
                    else:
                        cache[listing["url"]] = {"error": f"HTTP {e.status}"}
                        results[slug] = {"name": listing["name"], "score": 0.0,
                                         "summary": f"unreachable: HTTP {e.status}"}
                        continue

                fields = tool_extract_fields(tracer, listing, raw)

                # --- model summary (v1: raw HTML in prompt; v2: extracted text) ---
                if version == "v1":
                    prompt = (f"Summarise this bounty listing: prize, deadline, "
                              f"eligibility, is it worth entering?\n\n{raw}")
                else:
                    prompt = (f"Summarise this bounty listing: prize, deadline, "
                              f"eligibility, is it worth entering?\n"
                              f"Title: {fields['title']}\n{fields['useful_text']}")
                summary = model_call(tracer, listing, prompt)

                # --- score (v1 tool crashes when no prize was extracted) ---
                try:
                    score = tool_score_listing(tracer, listing, fields, version)
                except ValueError:
                    score = 0.0
                result = {"name": listing["name"], "score": score, "summary": summary,
                          "prize_usd": fields["prize_usd"],
                          "deadline_text": fields["deadline_text"]}
                results[slug] = result
                if version == "v2":
                    cache[listing["url"]] = {
                        "hash": hashlib.sha256(raw.encode()).hexdigest(),
                        "result": result}

    wall_ms = round((time.perf_counter() - run_start) * 1000, 1)
    summary = summarise(version, tracer.spans, wall_ms)
    TRACE_DIR.mkdir(exist_ok=True)
    (TRACE_DIR / f"{version}.json").write_text(json.dumps(
        {"version": version, "model": MODEL_NAME, "live": live,
         "summary": summary, "spans": tracer.spans,
         "ranked": sorted(results.values(), key=lambda r: -r["score"])},
        indent=2), encoding="utf-8")
    tracer.flush()
    return {"summary": summary, "results": results}


def summarise(version: str, spans: list[dict], wall_ms: float) -> dict:
    def of(op, tool=None):
        return [s for s in spans if s["op"] == op
                and (tool is None or s["attributes"].get("gen_ai.tool.name") == tool)]
    chats, tools = of("gen_ai.chat"), of("gen_ai.execute_tool")
    fetches = of("gen_ai.execute_tool", "fetch_listing")
    broken = [s for s in tools if s["status"] == "error"]
    chat_ms = sorted(s["duration_ms"] for s in chats)
    p95 = chat_ms[min(len(chat_ms) - 1, int(0.95 * len(chat_ms)))] if chat_ms else 0
    slowest = max(tools, key=lambda s: s["duration_ms"], default=None)
    return {
        "version": version,
        "listings": len(LISTINGS), "passes": 2,
        "fetch_calls": len(fetches),
        "fetch_errors": sum(1 for s in fetches if s["status"] == "error"),
        "tool_calls": len(tools), "broken_tool_calls": len(broken),
        "broken_tools": sorted({s["attributes"].get("gen_ai.tool.name", "?")
                                for s in broken}),
        "model_calls": len(chats),
        "input_tokens_est": sum(s["attributes"].get("gen_ai.usage.input_tokens", 0)
                                for s in chats),
        "output_tokens_est": sum(s["attributes"].get("gen_ai.usage.output_tokens", 0)
                                 for s in chats),
        "model_latency_ms_total": round(sum(chat_ms), 1),
        "model_latency_ms_p95": round(p95, 1),
        "slowest_tool": (f"{slowest['attributes'].get('gen_ai.tool.name')} "
                         f"{slowest['duration_ms']} ms") if slowest else None,
        "wall_ms": wall_ms,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Bounty Scout agent")
    ap.add_argument("--version", choices=["v1", "v2"], default="v2")
    ap.add_argument("--live", action="store_true",
                    help="fetch listing pages for real instead of replaying snapshots")
    ap.add_argument("--snapshot", action="store_true",
                    help="fetch each public listing once into snapshots/ and exit")
    args = ap.parse_args()

    if args.snapshot:
        snapshot_all()
        return 0
    if not args.live and not (SNAPSHOT_DIR / f"{LISTINGS[0]['slug']}.html").exists():
        print("No snapshots yet. Run:  python3 bounty_scout.py --snapshot")
        return 1

    out = run_agent(args.version, args.live)
    print(f"\n=== Bounty Scout {args.version} — ranked listings ===")
    for r in sorted(out["results"].values(), key=lambda r: -r["score"]):
        print(f"  {r['score']:6.1f}  {r['name']}\n          {r['summary']}")
    print(f"\n=== {args.version} trace summary ===")
    for k, v in out["summary"].items():
        print(f"  {k}: {v}")
    print(f"\nLocal trace written to traces/{args.version}.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
