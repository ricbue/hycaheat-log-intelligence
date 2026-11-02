# SPDX-FileCopyrightText: © 2026 Hyca Heat GmbH
# SPDX-License-Identifier: LicenseRef-HyCa-Proprietary

import os
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import requests
import google.auth
from google.auth.transport import requests as google_auth_requests
from google.cloud import logging as cloud_logging
from google.cloud import storage
from google.oauth2 import id_token
import functions_framework

import geo_probe

# Configuration
PROJECT_ID = os.getenv("PROJECT_ID", "premium-gear-486210-f2")
# Vertex AI. The function's own service account authenticates via ADC, so
# there is no API key to store in the function config, rotate or leak, and
# inference bills to this project instead of a separate Anthropic account.
VERTEX_PROJECT = os.getenv("VERTEX_PROJECT", PROJECT_ID)
# "global" maximises model availability but routes and processes the prompt
# anywhere in the world. These prompts contain request logs — IPs, URLs, user
# agents — so set VERTEX_LOCATION to an EU region to keep them in the EU, at
# the cost of depending on the model being served there. See README.
VERTEX_LOCATION = os.getenv("VERTEX_LOCATION", "global")
VERTEX_MODEL = os.getenv("VERTEX_MODEL", "gemini-3.8-flash")
_VERTEX_HOST = "aiplatform.googleapis.com" if VERTEX_LOCATION == "global" else f"{VERTEX_LOCATION}-aiplatform.googleapis.com"
VERTEX_URL = (
    f"https://{_VERTEX_HOST}/v1/projects/{VERTEX_PROJECT}/locations/{VERTEX_LOCATION}"
    f"/publishers/google/models/{VERTEX_MODEL}:generateContent"
)
CHAT_WEBHOOK_URL = os.getenv("CHAT_WEBHOOK_URL")
STATE_BUCKET = os.getenv("STATE_BUCKET", f"{PROJECT_ID}-log-intelligence-state")
STATE_FILE = "intelligence_state.json"
# Project *number* — audience of the Google-signed bearer token on Chat
# events. Unset = verification skipped (local testing only).
CHAT_AUDIENCE = os.getenv("CHAT_AUDIENCE")
# Shared secret the Cloud Scheduler job sends as {"token": ...}; the
# function endpoint itself is public (--allow-unauthenticated).
ANALYZE_TOKEN = os.getenv("ANALYZE_TOKEN")
# Full resource name of the hourly Scheduler job; /analyze triggers it.
ANALYZE_JOB = os.getenv("ANALYZE_JOB", f"projects/{PROJECT_ID}/locations/europe-west3/jobs/log-intelligence-hourly")

CHAT_ISSUER = "chat@system.gserviceaccount.com"
CHAT_CERTS_URL = f"https://www.googleapis.com/service_accounts/v1/metadata/x509/{CHAT_ISSUER}"

# service -> GCP project hosting it. The TCO sim (tco.hyca.app) moved to
# project "hyboid"; the identically named tco-* services in the main
# project were shut down.
SERVICES = {
    # The Astro relaunch serves hycaheat.com since 2026-10-30 from its own
    # service; hycaheat-website-prod (old React site) gets no traffic since.
    "hycaheat-web-prod": PROJECT_ID,
    "hycaheat-configurator-prod": PROJECT_ID,
    "tco-frontend-prod": "hyboid",
    "tco-backend-prod": "hyboid",
}
# Claude-SearchBot = the crawler behind Claude's web search index.
# Renamed services: new name -> old name (state migration, see the hourly loop).
PREDECESSORS = {"hycaheat-web-prod": "hycaheat-website-prod"}
LLM_BOTS = ["GPTBot", "ClaudeBot", "Claude-SearchBot", "Googlebot", "CCBot", "PerplexityBot", "OAI-SearchBot", "Applebot", "Bytespider",
            # user-triggered AI fetchers — an AI product retrieving a page for a live answer
            "ChatGPT-User", "Claude-User", "Claude-Web", "GoogleAgent-URLContext", "Perplexity-User", "Meta-ExternalAgent", "DuckAssistBot"]
# GEO files whose access we track per user agent (only served by the website)
GEO_FILES = ["llms.txt", "facts.md"]
# Visitors who clicked through from an AI assistant — the outcome GEO is for.
# Matched on the referer and on utm_source (ChatGPT appends
# ?utm_source=chatgpt.com; some apps send no referer at all).
AI_REFERRERS = {"chatgpt.com": "ChatGPT", "chat.openai.com": "ChatGPT", "perplexity.ai": "Perplexity",
                "claude.ai": "Claude", "gemini.google.com": "Gemini", "copilot.microsoft.com": "Copilot",
                "grok.com": "Grok", "chat.mistral.ai": "Mistral", "chat.deepseek.com": "DeepSeek"}

def ai_referrer(hr):
    """Assistant name if the request came from an AI chat app, else None."""
    ref, url = (hr.get("referer") or "").lower(), (hr.get("requestUrl") or "").lower()
    for domain, name in AI_REFERRERS.items():
        if domain in ref or f"utm_source={domain}" in url:
            return name
    return None

def load_state():
    try:
        client = storage.Client(project=PROJECT_ID)
        bucket = client.bucket(STATE_BUCKET)
        blob = bucket.blob(STATE_FILE)
        if blob.exists():
            return json.loads(blob.download_as_text())
    except Exception as e:
        print(f"Error loading state from GCS: {e}")
    return {"services": {service: {"last_timestamp": None, "baseline_summary": "No baseline established yet.", "human_instructions": ""} for service in SERVICES}}

def save_state(state):
    try:
        client = storage.Client(project=PROJECT_ID)
        bucket = client.lookup_bucket(STATE_BUCKET)
        if not bucket:
            bucket = client.create_bucket(STATE_BUCKET, location="europe-west10")
        blob = bucket.blob(STATE_FILE)
        blob.upload_from_string(json.dumps(state, indent=2))
    except Exception as e:
        print(f"Error saving state to GCS: {e}")

def get_logs(service_name, lookback_hours=24, start_from=None):
    client = cloud_logging.Client(project=SERVICES.get(service_name, PROJECT_ID))
    if start_from:
        try:
            start_time = datetime.fromisoformat(start_from.replace("Z", "+00:00"))
        except:
            start_time = (datetime.now(timezone.utc) - timedelta(hours=lookback_hours))
    else:
        start_time = (datetime.now(timezone.utc) - timedelta(hours=lookback_hours))

    # logName restricted to request logs: without it the query also returns
    # container stdout/stderr lines, which have no httpRequest and show up
    # as bogus null-status entries (50 % of the first report's sample).
    filter_str = (
        f'resource.type="cloud_run_revision" AND resource.labels.service_name="{service_name}" '
        f'AND logName:"logs/run.googleapis.com%2Frequests" '
        f'AND timestamp >= "{start_time.strftime("%Y-%m-%dT%H:%M:%SZ")}"'
    )
    # DESCENDING + reverse: with the default ascending order, max_results
    # returns the *oldest* entries of the window instead of the newest.
    entries = client.list_entries(filter_=filter_str, order_by=cloud_logging.DESCENDING, max_results=500)

    logs, latest_ts = [], start_from
    for entry in entries:
        ts = entry.timestamp.isoformat() if entry.timestamp else None
        if ts and (not latest_ts or ts > latest_ts): latest_ts = ts
        logs.append({"timestamp": ts, "httpRequest": entry.http_request if entry.http_request else {}, "resource": entry.resource.labels if entry.resource else {}})
    logs.reverse()  # chronological for archive + prompt
    return logs, latest_ts

def archive_logs(service_name, logs):
    """Append the batch to the raw-log archive: gs://<bucket>/logs/<service>/YYYY/MM/DD/HHMMSS.jsonl.

    Rotation happens via the bucket lifecycle rule on the logs/ prefix
    (deploy.sh --setup, default 90 days) — no in-code cleanup needed.
    """
    if not logs:
        return
    try:
        now = datetime.now(timezone.utc)
        path = f"logs/{service_name}/{now.strftime('%Y/%m/%d')}/{now.strftime('%H%M%S')}.jsonl"
        client = storage.Client(project=PROJECT_ID)
        bucket = client.lookup_bucket(STATE_BUCKET)
        if not bucket:
            bucket = client.create_bucket(STATE_BUCKET, location="europe-west10")
        bucket.blob(path).upload_from_string(
            "\n".join(json.dumps(e, default=str) for e in logs),
            content_type="application/jsonl",
        )
        print(f"Archived {len(logs)} entries to gs://{STATE_BUCKET}/{path}")
    except Exception as e:
        print(f"Error archiving logs to GCS: {e}")

def preprocess_logs(logs):
    processed = []
    stats = {"total_count": len(logs), "status_codes": {}, "bot_hits": {bot: 0 for bot in LLM_BOTS}}
    # A few example lines per status code: without them a ratio shift
    # (e.g. a 301 spike) shows up in STATS but can't be root-caused.
    status_samples = {}
    for entry in logs:
        hr = entry.get("httpRequest", {})
        status, ua, url = hr.get("status"), hr.get("userAgent", ""), hr.get("requestUrl", "")
        stats["status_codes"][status] = stats["status_codes"].get(status, 0) + 1
        is_bot = False
        for bot in LLM_BOTS:
            if bot.lower() in ua.lower():
                stats["bot_hits"][bot] += 1
                is_bot = True; break
        is_geo_file = any(gf in url for gf in GEO_FILES)
        status_samples[status] = status_samples.get(status, 0) + 1
        if is_bot or is_geo_file or (status and status >= 400) or status_samples[status] <= 3:
            # responseSize distinguishes a real file from the SPA fallback
            # document a catch-all serves for any probed path (200 or 206).
            processed.append({"t": entry.get("timestamp"), "s": status, "b": hr.get("responseSize"), "u": url, "ua": ua})
    return processed, stats

def update_daily_stats(service_name, logs):
    """Fold the hourly batch into per-day aggregates:
    gs://<bucket>/stats/<service>/YYYY-MM-DD.json.

    A few hundred bytes per day — cheap, permanent (the lifecycle rule only
    rotates logs/) LLM context for chat questions spanning weeks, which the
    24h live window cannot answer. Entries are bucketed by their own
    timestamp, not the run time; the cursor guarantees no batch overlaps,
    so merging is plain addition."""
    by_day = {}
    for entry in logs:
        day = (entry.get("timestamp") or "")[:10]
        if not day:
            continue
        hr = entry.get("httpRequest", {})
        status, ua, url = hr.get("status"), hr.get("userAgent") or "", hr.get("requestUrl") or ""
        d = by_day.setdefault(day, {"total": 0, "status_codes": {}, "bot_hits": {}, "geo_file_hits": 0, "ai_referrals": {}})
        d["total"] += 1
        d["status_codes"][str(status)] = d["status_codes"].get(str(status), 0) + 1
        for bot in LLM_BOTS:
            if bot.lower() in ua.lower():
                d["bot_hits"][bot] = d["bot_hits"].get(bot, 0) + 1
                break
        if any(gf in url for gf in GEO_FILES):
            d["geo_file_hits"] += 1
        ai = ai_referrer(hr)
        if ai:
            d["ai_referrals"][ai] = d["ai_referrals"].get(ai, 0) + 1
    if not by_day:
        return
    try:
        client = storage.Client(project=PROJECT_ID)
        bucket = client.lookup_bucket(STATE_BUCKET)
        if not bucket:
            return
        for day, add in by_day.items():
            blob = bucket.blob(f"stats/{service_name}/{day}.json")
            cur = json.loads(blob.download_as_text()) if blob.exists() else {"total": 0, "status_codes": {}, "bot_hits": {}, "geo_file_hits": 0}
            cur["total"] += add["total"]
            for k, v in add["status_codes"].items():
                cur["status_codes"][k] = cur["status_codes"].get(k, 0) + v
            for k, v in add["bot_hits"].items():
                cur["bot_hits"][k] = cur["bot_hits"].get(k, 0) + v
            cur["geo_file_hits"] = cur.get("geo_file_hits", 0) + add["geo_file_hits"]
            cur.setdefault("ai_referrals", {})
            for k, v in add["ai_referrals"].items():
                cur["ai_referrals"][k] = cur["ai_referrals"].get(k, 0) + v
            blob.upload_from_string(json.dumps(cur))
    except Exception as e:
        print(f"Error updating daily stats for {service_name}: {e}")

def load_daily_stats(service_name, days=21):
    """The last `days` day-aggregates as {date: stats}, oldest first."""
    out = {}
    try:
        client = storage.Client(project=PROJECT_ID)
        bucket = client.lookup_bucket(STATE_BUCKET)
        if not bucket:
            return out
        for blob in sorted(bucket.list_blobs(prefix=f"stats/{service_name}/"), key=lambda b: b.name)[-days:]:
            try:
                out[blob.name.rsplit("/", 1)[1].removesuffix(".json")] = json.loads(blob.download_as_text())
            except Exception:
                continue
    except Exception as e:
        print(f"Error loading daily stats for {service_name}: {e}")
    return out

def load_recent_digests(n=2):
    """The most recent archived weekly digests as [(date, text)], newest first."""
    out = []
    try:
        client = storage.Client(project=PROJECT_ID)
        bucket = client.lookup_bucket(STATE_BUCKET)
        if not bucket:
            return out
        for blob in sorted(bucket.list_blobs(prefix="digests/"), key=lambda b: b.name)[-n:][::-1]:
            out.append((blob.name.rsplit("/", 1)[1].removesuffix(".md"), blob.download_as_text()))
    except Exception as e:
        print(f"Error loading digests: {e}")
    return out

_vertex_session = None

def vertex_session():
    """One AuthorizedSession per instance — it refreshes the SA token itself."""
    global _vertex_session
    if _vertex_session is None:
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        _vertex_session = google_auth_requests.AuthorizedSession(credentials)
    return _vertex_session

def call_gemini(prompt, max_output_tokens=8192, response_schema=None):
    """One Vertex generateContent call. Returns (text, diagnostics).

    maxOutputTokens is a combined ceiling over the model's thinking tokens and
    the visible answer, so too small a budget yields finishReason MAX_TOKENS
    and an EMPTY text part rather than a truncated one — the same failure that
    used to surface as the "Keine Antwort" fallback on Claude. 8192 leaves
    room for both; do not lower it without checking usageMetadata.

    thinkingConfig is deliberately not set: the model default is fine here and
    an unknown field makes Vertex reject the whole request. Tune it only after
    verifying the field name against a live call.

    Returns the text empty rather than raising — every caller degrades safely
    (fail closed) and logs `diagnostics`, which carries the finish reason and
    the error body that explain an empty answer.
    """
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"maxOutputTokens": max_output_tokens},
    }
    if response_schema:
        # Structured output: the response is valid JSON matching this schema,
        # so there is no text parsing and no fail-open fallback.
        body["generationConfig"]["responseMimeType"] = "application/json"
        body["generationConfig"]["responseSchema"] = response_schema
    try:
        response = vertex_session().post(VERTEX_URL, json=body, timeout=120)
        res_json = response.json()
    except Exception as e:
        return "", f"request failed: {e}"
    candidate = (res_json.get("candidates") or [{}])[0]
    parts = (candidate.get("content") or {}).get("parts") or []
    text = "".join(part["text"] for part in parts if "text" in part)
    diagnostics = (
        f"status={response.status_code} finishReason={candidate.get('finishReason')} "
        f"error={res_json.get('error')} usage={res_json.get('usageMetadata')}"
    )
    return text, diagnostics

def analyze_with_gemini(service_name, processed_logs, stats, service_state, user_message=None):
    mode = f"CHAT MODE. User said: '{user_message}'" if user_message else "SCHEDULED MODE. Perform anomaly check."
    prompt = f"""
    Analyze logs for '{service_name}'. 
    CONTEXT: {mode}
    BASELINE: {service_state['baseline_summary']}
    STANDING INSTRUCTIONS: {service_state.get('human_instructions', 'None')}
    STATS: {json.dumps(stats)}
    LOGS: {json.dumps(processed_logs[:150], indent=2)}
    
    DATA CONTRACT: STATS covers every request in the window. LOGS is a
    deliberately filtered sample — bot hits, GEO-file hits, all 4xx/5xx,
    plus a few example lines per status code. A small or empty LOGS despite
    a nonzero total_count is normal by design, never a defect or anomaly.
    Each LOGS line is {{t: timestamp, s: status, b: response bytes,
    u: URL, ua: user agent}}.

    TASK:
    1. If user sent a message, answer it using the logs. Be technical and detailed.
    2. 'noteworthy' is true ONLY if a human must act right now: service down
       or unreachable, users hit by sustained 5xx, or an attack that is
       actually succeeding (routine scanning/probing is background noise on
       any public site). A status code alone NEVER proves a probe succeeded:
       SPA/static frontends answer EVERY unknown path with the index.html
       fallback — 200, or 206 when the scanner sends a Range header. Claim
       success only with corroborating evidence: a non-HTML content type or
       a response size (b) clearly different from the fallback document.
       Test: name the concrete action the operator should take — if there
       is none, noteworthy is false. Volume swings, status-ratio shifts, new
       crawlers, recurring 404s and similar curiosities are NEVER
       noteworthy; they belong in the weekly digest.
    3. Update the baseline summary so the weekly digest can report the
       non-severe observations. Compact FACTS only (traffic patterns, known
       noise, open observations), max ~1500 characters. No policies,
       thresholds, escalation protocols, occurrence counters or cycle
       numbering — the alerting rules live in this prompt, not in the
       baseline.
    """
    schema = {
        "type": "object",
        "properties": {
            "noteworthy": {"type": "boolean", "description": "True only if immediate human action is required (service down, sustained user-facing 5xx, attack actually succeeding)"},
            "report": {"type": "string", "description": "Report/response for Google Chat. Answer the user directly if they asked."},
            "updated_baseline": {"type": "string", "description": "Updated baseline summary — compact facts only, max ~1500 characters"},
        },
        "required": ["noteworthy", "report", "updated_baseline"],
        # No additionalProperties here: Gemini's responseSchema accepts only a
        # subset of JSON Schema and rejects that keyword outright.
    }
    full_text, diagnostics = call_gemini(prompt, response_schema=schema)
    try:
        result = json.loads(full_text)
        return bool(result["noteworthy"]), result["report"], result["updated_baseline"]
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        # Fail closed: severe-only alert channel — never spam the space on a
        # parse failure; keep the old baseline so nothing is lost.
        print(f"Unexpected Gemini response for {service_name}: {e} | {diagnostics} | {full_text[:300]}")
        return False, full_text, service_state['baseline_summary']

def collect_weekly_stats(service_name, days=7):
    """Aggregate the raw-log archive (written by the hourly runs) for the
    last `days` days — full data, unlike the 500-entry live-query cap."""
    stats = {"total": 0, "daily": {}, "status_codes": {}, "bot_hits": {bot: 0 for bot in LLM_BOTS}, "error_paths": {}, "geo_file_hits": {}, "ai_referrals": {}}
    try:
        client = storage.Client(project=PROJECT_ID)
        bucket = client.lookup_bucket(STATE_BUCKET)
        if not bucket:
            return stats
        today = datetime.now(timezone.utc).date()
        for d in range(days):
            day = today - timedelta(days=d)
            for blob in bucket.list_blobs(prefix=f"logs/{service_name}/{day.strftime('%Y/%m/%d')}/"):
                for line in blob.download_as_text().splitlines():
                    try:
                        hr = json.loads(line).get("httpRequest") or {}
                    except (json.JSONDecodeError, AttributeError):
                        continue
                    status, ua, url = hr.get("status"), hr.get("userAgent") or "", hr.get("requestUrl") or ""
                    stats["total"] += 1
                    stats["daily"][day.isoformat()] = stats["daily"].get(day.isoformat(), 0) + 1
                    stats["status_codes"][str(status)] = stats["status_codes"].get(str(status), 0) + 1
                    for bot in LLM_BOTS:
                        if bot.lower() in ua.lower():
                            stats["bot_hits"][bot] += 1; break
                    if status and status >= 400:
                        key = f"{status} {url.split('?')[0]}"
                        stats["error_paths"][key] = stats["error_paths"].get(key, 0) + 1
                    ai = ai_referrer(hr)
                    if ai:
                        # Landing path per assistant: which page the AI sent them to.
                        hits = stats["ai_referrals"].setdefault(ai, {})
                        path = url.split("?")[0].split("://", 1)[-1].split("/", 1)[-1][:80]
                        hits["/" + path] = hits.get("/" + path, 0) + 1
                    for gf in GEO_FILES:
                        if gf in url:
                            hits = stats["geo_file_hits"].setdefault(gf, {})
                            agent = (ua[:80] or "unknown")
                            hits[agent] = hits.get(agent, 0) + 1
                            break
    except Exception as e:
        print(f"Error collecting weekly stats for {service_name}: {e}")
    stats["error_paths"] = dict(sorted(stats["error_paths"].items(), key=lambda kv: -kv[1])[:15])
    stats["bot_hits"] = {b: c for b, c in stats["bot_hits"].items() if c}
    return stats

def weekly_digest(state):
    """Compose the weekly overview from archive stats + accumulated baselines
    and post it to the Chat space unconditionally."""
    sections = []
    for service in SERVICES:
        stats = collect_weekly_stats(service)
        baseline = state["services"].get(service, {}).get("baseline_summary", "No baseline.")
        sections.append(f"### {service}\nWEEKLY STATS (7 Tage, aus dem Log-Archiv): {json.dumps(stats)}\nBASELINE NOTES (von den stündlichen Checks gepflegt): {baseline}")
    prompt = (
        "You are LogBot, the log-analysis assistant for hycaheat.com and the "
        "TCO simulator tco.hyca.app (tco-frontend-prod / tco-backend-prod, "
        "GCP project 'hyboid').\n\n"
        + "\n\n".join(sections)
        + "\n\nSchreibe die Wochenübersicht für den Google-Chat-Space auf Deutsch "
        "(Plain Text, *fett* erlaubt, keine Markdown-Tabellen). Pro Service kurz: "
        "Traffic-Niveau und -Trend, Fehlerbild (welche 404/5xx relevant sind, was "
        "Rauschen ist), sonstige Auffälligkeiten. Kompakt und lesbar — ein Digest, "
        "kein Daten-Dump.\n"
        "Crawler-/Bot-Aktivität nur für hycaheat-web-prod berichten (für die "
        "anderen Services irrelevant). Dort einen eigenen GEO-Abschnitt: Zugriffe "
        "auf llms.txt und facts.md (geo_file_hits) mit User-Agents ausweisen und "
        "dabei echte AI-Crawler/-Agents (GPTBot, ClaudeBot, PerplexityBot, "
        "GoogleAgent-URLContext, ChatGPT-User …) klar von SEO-Scannern und "
        "Monitoring-Tools (BuiltWith, TheWebReport, PTST, curl …) trennen. "
        "Im selben Abschnitt: Besucher aus KI-Assistenten (ai_referrals: "
        "Assistent → Landingpage → Anzahl) — das ist das eigentliche GEO-Ergebnis, "
        "auch wenn es 0 ist ausdrücklich nennen."
    )
    digest, diagnostics = call_gemini(prompt)
    if not digest:
        # Posting the header with an empty body is worse than staying quiet:
        # it reads as "nothing happened this week" instead of "the call failed".
        print(f"Empty weekly digest, nothing posted: {diagnostics}")
        return
    requests.post(CHAT_WEBHOOK_URL, json={"text": "📊 *Wochenübersicht Logs*\n\n" + digest})
    # Keep the digest beyond the Chat scroll-back: the raw-log archive
    # rotates after 90 days, so these are the long-term trend record. The
    # lifecycle rule only matches the logs/ prefix — digests/ is kept forever.
    try:
        client = storage.Client(project=PROJECT_ID)
        bucket = client.lookup_bucket(STATE_BUCKET)
        if bucket:
            path = f"digests/{datetime.now(timezone.utc).strftime('%Y-%m-%d')}.md"
            bucket.blob(path).upload_from_string(digest, content_type="text/markdown")
            print(f"Archived weekly digest to gs://{STATE_BUCKET}/{path}")
    except Exception as e:
        print(f"Error archiving weekly digest: {e}")

def geo_report():
    """Weekly LLM-visibility probe (see geo_probe.py): ask ChatGPT, Claude,
    Gemini and Grok category questions, score Hyca-Heat mentions in code,
    post the scorecard and archive every answer to geo/YYYY-MM-DD.json."""
    # Newest model of each provider, so the trend shows what buyers get
    # from current assistants. Always the global endpoint: gemini-4-argon is
    # not served in europe-west4/us-central1, and the probe sends no log data
    # (unlike the hourly analysis, which VERTEX_LOCATION may keep in the EU).
    gemini_model = os.getenv("GEO_GEMINI_MODEL", "gemini-4-argon")
    gemini_url = (f"https://aiplatform.googleapis.com/v1/projects/{VERTEX_PROJECT}/locations/global"
                  f"/publishers/google/models/{gemini_model}:generateContent")
    rows = geo_probe.run_probe(geo_probe.make_ask_gemini(vertex_session(), gemini_url))

    previous = None
    bucket = None
    try:
        bucket = storage.Client(project=PROJECT_ID).lookup_bucket(STATE_BUCKET)
        if bucket:
            blobs = sorted(bucket.list_blobs(prefix="geo/"), key=lambda b: b.name)
            if blobs:
                previous = json.loads(blobs[-1].download_as_text()).get("rows")
    except Exception as e:
        print(f"Error loading previous GEO probe: {e}")

    # Narrative only; the counts in the report come from code. Empty on
    # failure — the scorecard is posted either way.
    summary, diagnostics = call_gemini(geo_probe.summary_prompt(rows))
    if not summary:
        print(f"Empty GEO summary: {diagnostics}")
    requests.post(CHAT_WEBHOOK_URL, json={"text": geo_probe.format_report(rows, previous, summary)})

    # Kept forever (lifecycle rule only matches logs/): full answers are the
    # record of what each assistant said about the category week by week.
    try:
        if bucket:
            path = f"geo/{datetime.now(timezone.utc).strftime('%Y-%m-%d')}.json"
            bucket.blob(path).upload_from_string(
                json.dumps({"models": {"ChatGPT": geo_probe.OPENAI_MODEL, "Claude": geo_probe.CLAUDE_MODEL,
                                       "Grok": geo_probe.GROK_MODEL, "Gemini": gemini_url.rsplit("/", 1)[1].split(":")[0]},
                            "rows": rows, "summary": summary}, ensure_ascii=False, indent=1),
                content_type="application/json")
            print(f"Archived GEO probe to gs://{STATE_BUCKET}/{path}")
    except Exception as e:
        print(f"Error archiving GEO probe: {e}")

def answer_chat(state, user_message):
    """Answer a Google Chat question with ONE Gemini call across all services.

    Google Chat expects a synchronous reply within ~30 s; one call per
    service would blow that budget. Read-only: does not advance the
    scheduler cursor, archive logs, or rewrite baselines (except appending
    an explicit standing instruction).
    """
    # All I/O in parallel: the sequential version took 27-29 s and kept
    # hitting Google Chat's ~30 s synchronous reply deadline.
    def gather(service):
        logs, _ = get_logs(service, lookback_hours=24)
        processed, stats = preprocess_logs(logs)
        return service, processed, stats, load_daily_stats(service)

    with ThreadPoolExecutor(max_workers=len(SERVICES) + 1) as pool:
        digests_future = pool.submit(load_recent_digests)
        gathered = list(pool.map(gather, SERVICES))
        digests = digests_future.result()

    sections = []
    for service, processed, stats, daily in gathered:
        s_state = state["services"].get(service, {"baseline_summary": "No baseline established yet.", "human_instructions": ""})
        sections.append(
            f"### Service: {service}\n"
            f"BASELINE: {s_state['baseline_summary']}\n"
            f"STANDING INSTRUCTIONS: {s_state.get('human_instructions') or 'None'}\n"
            f"LAST-24H STATS: {json.dumps(stats)}\n"
            f"LAST-24H LOG SAMPLE (bots, errors, GEO files + a few lines per status code): {json.dumps(processed[:30])}\n"
            f"DAILY STATS (per-day aggregates, last ~3 weeks): {json.dumps(daily)}"
        )
    digest_block = "\n\n".join(f"--- Wochenübersicht {d} ---\n{t}" for d, t in digests) or "None archived yet."

    prompt = (
        "You are LogBot, the log-analysis assistant for hycaheat.com "
        "(Cloud Run services behind a GCP load balancer) and the TCO "
        "simulator at tco.hyca.app (tco-frontend-prod / tco-backend-prod, "
        "hosted in the separate GCP project 'hyboid').\n\n"
        + "\n\n".join(sections)
        + "\n\nRECENT WEEKLY DIGESTS:\n" + digest_block
        + f"\n\nUSER QUESTION: '{user_message}'\n\n"
        "Pick the data source matching the question's time horizon: DAILY "
        "STATS and the WEEKLY DIGESTS for anything spanning days or weeks "
        "(trends, bot/crawler activity over time); the raw LAST-24H sample "
        "(up to 500 most recent requests) only for what is happening right "
        "now. Answer directly and concisely for a Google Chat message "
        "(plain text, *bold* allowed, no markdown tables). Only mention services "
        "relevant to the question. Base claims strictly on the data above; say "
        "so when the available windows do not contain the answer."
    )
    answer, diagnostics = call_gemini(prompt)
    if not answer:
        print(f"Empty chat answer: {diagnostics}")
    return answer or "Keine Antwort erhalten — bitte noch einmal versuchen."

# Slash commands — IDs must match the command configuration in the
# Google Chat API console. Everything else is treated as a chat question.
CMD_REMEMBER, CMD_ANALYZE, CMD_STATUS = "1", "2", "3"

def cmd_remember(state, args):
    if not args:
        return "Nutzung: /remember <Anweisung>, z. B. /remember 404s auf /apple-touch-icon* sind normal."
    for service in SERVICES:
        s_state = state["services"].setdefault(service, {"last_timestamp": None, "baseline_summary": "No baseline established yet.", "human_instructions": ""})
        s_state["human_instructions"] = (s_state.get("human_instructions") or "") + f"\n- {args}"
    save_state(state)
    return f"Gespeichert als dauerhafte Anweisung für alle Analysen:\n_{args}_"

def cmd_analyze():
    """Kick off the hourly Scheduler job instead of analyzing inline —
    a full run takes ~100 s, far beyond Chat's ~30 s reply window.
    The report arrives in the space via the incoming webhook."""
    try:
        from google.cloud import scheduler_v1
        scheduler_v1.CloudSchedulerClient().run_job(name=ANALYZE_JOB)
        return "Analyse gestartet — eine Meldung kommt nur bei gravierenden Problemen in den Space (Routine-Beobachtungen landen in der Wochenübersicht)."
    except Exception as e:
        print(f"cmd_analyze failed: {e}")
        return f"Konnte den Analyse-Job nicht starten: {e}"

def cmd_status(state):
    """Quick state dump without a Claude call."""
    lines = ["*LogBot-Status*"]
    for service in SERVICES:
        s = state["services"].get(service, {})
        cursor = s.get("last_timestamp") or "nie"
        n_instr = len([l for l in (s.get("human_instructions") or "").splitlines() if l.strip()])
        lines.append(f"- {service}: Cursor {cursor}, {n_instr} Anweisung(en)")
    return "\n".join(lines)

def _norm_cmd_id(raw):
    """JSON numbers arrive as floats — str(3.0) would never match '3'."""
    try:
        return str(int(float(raw)))
    except (TypeError, ValueError):
        return str(raw or "")

def parse_chat_event(body):
    """Normalize legacy events (type: MESSAGE, …) and new add-on-style
    events (chat.messagePayload, …) into (kind, text, command_id).

    kind: 'added' | 'message' | 'command' | 'other'
    """
    chat = body.get("chat")
    if chat is not None:  # new add-on format (per-trigger / common URL config)
        if "addedToSpacePayload" in chat:
            return "added", "", None
        if "appCommandPayload" in chat:
            payload = chat["appCommandPayload"]
            cmd = _norm_cmd_id(payload.get("appCommandMetadata", {}).get("appCommandId"))
            msg = payload.get("message", {})
            return "command", (msg.get("argumentText") or msg.get("text") or "").strip(), cmd
        if "messagePayload" in chat:
            msg = chat["messagePayload"].get("message", {})
            slash = msg.get("slashCommand")
            if slash:
                return "command", (msg.get("argumentText") or "").strip(), _norm_cmd_id(slash.get("commandId"))
            return "message", (msg.get("argumentText") or msg.get("text") or "").strip(), None
        return "other", "", None
    # legacy format
    if body.get("type") == "ADDED_TO_SPACE":
        return "added", "", None
    if "message" in body:
        msg = body["message"]
        slash = msg.get("slashCommand")
        text = (msg.get("argumentText") or msg.get("text") or "").strip()
        if slash:
            return "command", text, _norm_cmd_id(slash.get("commandId"))
        return "message", text, None
    return "other", "", None

def chat_reply(body, text):
    """Build the synchronous reply in the format matching the event."""
    if body.get("chat") is not None:
        return json.dumps({"hostAppDataAction": {"chatDataAction": {"createMessageAction": {"message": {"text": text}}}}})
    return json.dumps({"text": text})

def _verify_chat_request(request):
    """Verify the Google-signed bearer token that Chat sends with every event.

    Audience is the project number, issuer chat@system.gserviceaccount.com.
    Without this check anyone who finds the public function URL could pose
    as Chat, query log summaries and burn Claude tokens.
    """
    if not CHAT_AUDIENCE:
        print("WARNING: CHAT_AUDIENCE not set — skipping Chat token verification.")
        return True
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return False
    token = auth[len("Bearer "):]
    req = google_auth_requests.Request()

    # New add-on-style deliveries (UA "Google-gsuiteaddons") are signed with
    # Google's standard OIDC keys and sent by the add-ons service agent;
    # audience+issuer alone would accept ANY Google-minted token with our
    # project number as audience, so the sender email is allowlisted.
    allowed_senders = {
        CHAT_ISSUER,
        f"service-{CHAT_AUDIENCE}@gcp-sa-gsuiteaddons.iam.gserviceaccount.com",
    }
    # Add-on-style deliveries set aud to the endpoint URL, legacy events to
    # the project number — accept both, but only from allowlisted senders.
    allowed_audiences = {CHAT_AUDIENCE, f"https://{request.host}"}
    try:
        # audience=None skips the built-in check; aud is validated manually
        # against the allowed set above.
        claims = id_token.verify_oauth2_token(token, req)
        aud = claims.get("aud", "").rstrip("/")
        if aud not in allowed_audiences:
            print(f"Chat token with unexpected audience: {aud}")
        elif claims.get("email") in allowed_senders and claims.get("email_verified", True):
            return True
        else:
            print(f"Chat token from unexpected sender: {claims.get('email')} (iss {claims.get('iss')})")
    except Exception as e:
        print(f"OIDC-key verification failed, trying legacy Chat certs: {e}")

    # Legacy event format: signed with the Chat system account's x509 certs.
    try:
        claims = id_token.verify_token(
            token,
            req,
            audience=CHAT_AUDIENCE,
            certs_url=CHAT_CERTS_URL,
        )
        return claims.get("iss") == CHAT_ISSUER or claims.get("email") == CHAT_ISSUER
    except Exception as e:
        # Log the (unverified!) claims so the sender allowlist can be
        # extended precisely — diagnostics only, never used for auth.
        try:
            import base64
            payload = token.split(".")[1]
            unverified = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            print(f"Chat token verification failed: {e} | unverified claims: "
                  f"iss={unverified.get('iss')} email={unverified.get('email')} aud={unverified.get('aud')}")
        except Exception:
            print(f"Chat token verification failed: {e}")
        return False

@functions_framework.http
def log_intelligence_webhook(request):
    # Chat vs. Scheduler is decided by the payload (a Chat event carries
    # 'message' or 'type'), not the HTTP method — Cloud Scheduler also POSTs.
    # force=True: Cloud Scheduler posts the body without a JSON content type;
    # without force get_json() returns None and the token check 403s the run.
    body = request.get_json(silent=True, force=True) if request.method == 'POST' else None
    is_chat_event = bool(body) and ('message' in body or 'type' in body or 'chat' in body)

    if is_chat_event and not _verify_chat_request(request):
        return json.dumps({"text": "unauthorized"}), 401
    if not is_chat_event and ANALYZE_TOKEN and (body or {}).get('token') != ANALYZE_TOKEN:
        return "forbidden", 403

    if is_chat_event:
        state = load_state()
        kind, text, command_id = parse_chat_event(body)
        try:
            if kind == "added":
                return chat_reply(body, "Hi! Ich bin LogBot. Frag mich zu den hycaheat.com-Logs, z. B. \"welche AI-Crawler waren heute da?\" (Fenster: letzte 24 h). Commands: /remember, /analyze, /status.")
            if kind == "command":
                if command_id == CMD_REMEMBER:
                    return chat_reply(body, cmd_remember(state, text))
                if command_id == CMD_ANALYZE:
                    return chat_reply(body, cmd_analyze())
                if command_id == CMD_STATUS:
                    return chat_reply(body, cmd_status(state))
                return chat_reply(body, f"Unbekanntes Command (ID {command_id}).")
            if kind == "message" and text:
                return chat_reply(body, answer_chat(state, text))
            return chat_reply(body, "Stell mir eine Frage zu den Logs — oder nutze /remember, /analyze, /status.")
        except Exception as e:
            print(f"Chat handling failed: {e}")
            return chat_reply(body, f"Da ging etwas schief: {e}")

    state = load_state()
    if (body or {}).get("mode") == "weekly":
        # Weekly digest: read-only overview from the archive, always posted.
        weekly_digest(state)
        return "OK", 200
    if (body or {}).get("mode") == "geo":
        # Weekly LLM-visibility probe: does any assistant name Hyca Heat?
        geo_report()
        return "OK", 200

    # Scheduled mode (hourly): per-service check, archive, advance cursor.
    # Posts to the space ONLY on severe problems — routine observations
    # accumulate in the baselines and surface in the weekly digest.
    combined_reports = []
    for service in SERVICES:
        # setdefault, not get: the update below needs the entry to exist for
        # a newly added service. A renamed service inherits its predecessor's
        # standing instructions (the known-benign scanner list).
        s_state = state["services"].setdefault(service, {
            "last_timestamp": None, "baseline_summary": "No baseline established yet.",
            "human_instructions": state["services"].get(PREDECESSORS.get(service), {}).get("human_instructions", "")})
        logs, latest_ts = get_logs(service, lookback_hours=24, start_from=s_state["last_timestamp"])
        if not logs: continue
        archive_logs(service, logs)
        update_daily_stats(service, logs)
        processed, stats = preprocess_logs(logs)
        is_noteworthy, report, new_baseline = analyze_with_gemini(service, processed, stats, s_state)
        state["services"][service].update({"last_timestamp": latest_ts, "baseline_summary": new_baseline})
        if is_noteworthy:
            combined_reports.append(f"*Service: {service}*\n{report}")

    save_state(state)
    if combined_reports:
        requests.post(CHAT_WEBHOOK_URL, json={"text": "\n\n".join(combined_reports)})
    return "OK", 200
