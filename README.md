# Log Intelligence for Hyca Heat

Automated monitoring and analysis of the Cloud Run request logs using
Gemini on Vertex AI — plus an interactive Google Chat bot to ask questions about the
logs. Monitored services: hycaheat-web-prod and
hycaheat-configurator-prod (project premium-gear-486210-f2) plus the TCO
simulator tco.hyca.app (tco-frontend-prod / tco-backend-prod, read
cross-project from GCP project `hyboid`).

**[ARCHITECTURE.md](ARCHITECTURE.md)** describes the whole implementation —
components, data flow, state design, and the design principles behind the
alerting — and is written to be shareable on its own.

## Features

- **LLM bot tracking:** GPTBot, ClaudeBot, PerplexityBot, Googlebot, …
- **Chat with your logs:** mention the bot in Google Chat ("welche AI-Crawler
  waren heute da?") — answers from the last 24 h of raw request logs, per-day
  aggregates (~3 weeks, for trend questions like "wie war die Bot-Aktivität
  die letzten Wochen?") and the archived weekly digests.
- **Slash commands** (everything else is treated as a chat question):
  `/remember <text>` stores a standing instruction for future analyses
  (persisted in the GCS state; unlike baselines, never rewritten by the
  model — e.g. the known-benign list of scanner patterns),
  `/analyze` triggers the Scheduler job (report arrives via webhook),
  `/status` shows cursors and instruction counts without a Gemini call.
- **Hourly anomaly checks:** Cloud Scheduler run per service; posts to
  Google Chat ONLY when immediate action is required (service down,
  sustained user-facing 5xx, an attack actually succeeding). Everything
  else — new crawlers, 404s, traffic shifts, scanner noise — accumulates
  in the baselines for the weekly digest.
- **Weekly digest:** Mondays 07:00 Europe/Berlin, posted unconditionally
  (in German) — traffic level & trend, error picture, crawler/GEO activity
  per service, aggregated from the full raw-log archive rather than the
  500-entry live-query cap.
- **Raw-log archive with rotation:** every scheduled run appends the batch as
  JSONL to `gs://<bucket>/logs/<service>/YYYY/MM/DD/HHMMSS.jsonl`; a GCS
  lifecycle rule deletes archive objects after 90 days (configurable).
- **Weekly digest archive:** every Monday digest is also stored as
  `gs://<bucket>/digests/YYYY-MM-DD.md` (kept forever, unlike the raw logs) —
  the long-term record of how traffic and error patterns develop.
- **State in GCS:** baseline summaries, cursors and instructions live in
  `gs://<bucket>/intelligence_state.json` — Cloud Function filesystems are
  ephemeral.

## Weekly LLM-visibility probe (GEO)

Server logs show whether AI crawlers *fetch* hycaheat.com; they cannot show
whether assistants *recommend* Hyca Heat. `geo_probe.py` asks ChatGPT,
Claude, Gemini and Grok (via their APIs) 17 German prospect questions that
never name Hyca Heat, and reports the hit rate per stage plus a question ×
model grid:

- **Technik** (10): a problem, no vendor asked for ("1 MW Thermalöl, welche
  Technologie?", "Netzanschluss reicht nicht", "NOx-Grenzwerte Trockner",
  Schwachgas, Holzgas, VOC-Abluft …). The hardest stage and the one worth most.
- **Anbieter** (7): which vendors offer hybrid thermal oil heaters, hybrid
  steam generators, catalytic combustion, low-calorific gas use, alternatives
  to electrode boilers …

Baseline 2026-11-02 (Claude + Gemini, 3 samples with search): Technik
0/54, Anbieter 13/42, only on "katalytisch", "Start-ups" and "FZJ
spin-offs"; hybrid thermal oil / steam and Schwachgas 0. Search runs as a German buyer: location Köln/DE for Claude and ChatGPT web
search, de-DE + Cologne coordinates for Gemini. It matters: for
`v-thermaloel`, gemini-3.5-flash (the free Gemini app's model) named Hyca
0/3 without a location and 2/3 with it, which matches what rib saw in the
app (also incognito, logged out).

Every answer that mentions Hyca is also checked for outdated claims
("30–1,000 °C", "Heizdrähte"). Two questions are rib's real prompts verbatim
(`t-thermaloel`, `v-thermaloel`).

Scheduler job `log-intelligence-geo` runs it Mondays 06:30 Berlin
(`{"mode": "geo"}`), 30 min before the log digest.

- Scoring is deterministic (regex on the answer, domain match on the
  sources). Gemini only writes the short narrative under the numbers.
- With web search each question is asked 3× (`GEO_SAMPLES_SEARCH`), without
  tools once for Anbieter questions only (training data won't name a start-up
  for a generic problem question). 58 calls per provider and week. Deltas are in percentage points per stage.
- Sources: every retrieved domain is stored per answer; the report lists the
  most-used third-party domains and how often fz-juelich.de / fau.de were
  retrieved (the research-credibility route).
- The real outcome is tracked in the log stats, not the probe: visits from
  AI assistants (`ai_referrals`, by referer or `utm_source`, with landing
  page) appear in the GEO section of the weekly digest.
- Every answer is archived to `gs://<bucket>/geo/YYYY-MM-DD.json` (kept
  forever) — read it to see *what* each assistant says about the category.
- One sample per question per week is noisy — read trends over weeks.
  "Ohne Suche" only moves with new model releases (months); "mit Websuche"
  is what GEO work on the site and on third-party pages can move.
- API answers approximate, but are not identical to, the consumer apps
  (different system prompts, memory, personalization).

Keys (Secret Manager in the main project; a missing secret skips that provider):

```bash
printf %s "$KEY" | gcloud secrets create geo-openai-api-key    --project=premium-gear-486210-f2 --data-file=-
printf %s "$KEY" | gcloud secrets create geo-anthropic-api-key --project=premium-gear-486210-f2 --data-file=-
printf %s "$KEY" | gcloud secrets create geo-xai-api-key       --project=premium-gear-486210-f2 --data-file=-
./deploy.sh --setup && ./deploy.sh   # IAM binding + job, then deploy with --set-secrets
gcloud scheduler jobs run log-intelligence-geo --project=premium-gear-486210-f2 --location=europe-west3
```

Model overrides: `GEO_OPENAI_MODEL` (default `gpt-5.5`), `GEO_CLAUDE_MODEL`
(`claude-opus-5-5`), `GEO_GROK_MODEL` (`grok-4.5`), `GEO_GEMINI_MODEL`
(`gemini-4-argon`, always via the global endpoint). Rule: newest model per
provider; a model change shows up as a step in the trend, so note it. Edit `QUESTIONS` in `geo_probe.py` to change
the catalogue — keep ids stable, the week-over-week delta is per provider/mode.

## Deployment

```bash
./deploy.sh             # deploy the Cloud Function (reads secrets from .env)
./deploy.sh --setup     # one-time: bucket, lifecycle rule, hourly + weekly
                        # scheduler jobs, IAM (jobRunner for /analyze,
                        # cross-project logging.viewer on hyboid)
./deploy.sh --snapshot  # copy the live GCS state into the repo (commit manually)
```

Secrets live in a local `.env` (gitignored, see `.env` keys below) — never in
the scripts; GitHub push protection blocks pushes containing keys.

Inference needs no key at all: the function calls Vertex AI as its own service
account via ADC, so there is nothing to store in the function config or rotate
at offboarding. `./deploy.sh --setup` enables `aiplatform.googleapis.com` and
grants that service account `roles/aiplatform.user`; without both, every
Gemini call returns 403.

### Environment variables

- `VERTEX_LOCATION` — Vertex AI location (default `global`). `global` maximises
  model availability but routes prompts anywhere in the world; the prompts
  contain request logs (IPs, URLs, user agents), so set an EU region such as
  `europe-west4` to keep that data in the EU — provided the model is served
  there. Check with `gcloud ai models list --region=<region>`.
- `VERTEX_MODEL` — model id (default `gemini-3.8-flash`)
- `CHAT_WEBHOOK_URL` — Google Chat incoming webhook (scheduled reports)
- `ANALYZE_TOKEN` — shared secret for the Scheduler trigger (`openssl rand -hex 24`)
- `STATE_BUCKET` — GCS bucket for state + log archive (default: `<project>-log-intelligence-state`)
- `LOG_RETENTION_DAYS` — archive rotation, deploy-time only (default 90)
- `CHAT_AUDIENCE` — set automatically by deploy.sh (project number); enables
  verification of the Google-signed bearer token on Chat events
- `ANALYZE_JOB` — set automatically by deploy.sh; full resource name of the
  hourly Scheduler job that `/analyze` triggers

## Google Chat channel setup

Fair warning: this was by far the most painful part of the whole setup.
The channel consists of **two separate identities** that look like one bot
but are configured in completely different places:

1. **Incoming webhook** (posts the scheduled reports & digests): created in
   the Chat space itself — space name → *Apps & integrations* → *Webhooks*.
   The generated URL is `CHAT_WEBHOOK_URL`. A webhook can only *post*; it
   can never read or answer anything.
2. **Chat app** ("@LogBot", answers questions): registered via the Google
   Chat API configuration in the GCP console (below). It receives events at
   the function URL and replies synchronously.

### Setup gotchas (each of these cost real time)

- **Webhook ≠ app.** They appear as two different members in the space.
  Nothing you configure on the webhook affects the app or vice versa — if
  scheduled reports arrive but mentions go unanswered (or the reverse),
  you're debugging the wrong identity.
- **Two event formats.** The current console configuration ("HTTP endpoint
  URL") delivers events in the new **add-on format** (`chat.messagePayload`,
  User-Agent `Google-gsuiteaddons`), not the legacy format (`type: MESSAGE`)
  most documentation and examples show. `main.py` parses both
  (`parse_chat_event`), and replies must also match the format
  (`chat_reply`: `hostAppDataAction` vs. plain `{"text": ...}`).
- **Token verification differs per format.** Legacy events are signed by
  `chat@system.gserviceaccount.com` with audience = project *number*;
  add-on events are signed with Google's standard OIDC keys, audience =
  the **endpoint URL**, sender
  `service-<project-number>@gcp-sa-gsuiteaddons.iam.gserviceaccount.com`.
  Verifying only the legacy way silently 401s every real event.
- **Errors hide in oddly-named logs.** Delivery failures land in Cloud
  Logging under `chat.googleapis.com%2Ferrors` and
  `gsuiteaddons.googleapis.com%2Ferrors` — and only if "Log errors to
  Logging" is enabled in the Chat API configuration. Without it, failures
  are completely invisible.
- **The app is findable only if "Join spaces" is enabled** in the app's
  visibility settings, and the space search needs the literal `@` prefix
  ("@logbot"), not just the name.
- **Log ingestion lags minutes.** "No logs for my test message" does not
  mean the event never arrived — wait before concluding the config is
  broken.
- **Slash-command IDs are matched by number**, and they arrive as JSON
  floats (`3.0`), not strings — the IDs configured in the console must
  match `CMD_*` in `main.py`, which normalizes the type.

### Registering the Chat app

The incoming webhook can only *post*; to make @LogBot answer, the function
must be registered as a Chat app:

1. GCP Console → **Google Chat API** → aktivieren → **Configuration**.
2. App name/avatar/description setzen, **Interactive features** an.
3. **Connection settings**: HTTP endpoint URL = URL der deployten Function
   (`gcloud functions describe log-intelligence --gen2 --region=europe-west10
   --format="value(serviceConfig.uri)"`).
4. **Visibility**: eigene Domain/Nutzer freigeben, speichern.
5. **Commands** (im Abschnitt "Commands"/"Slash commands" der Konfiguration) —
   die IDs müssen zu `main.py` (CMD_*) passen:
   | ID | Name | Beschreibung |
   |---|---|---|
   | 1 | `/remember` | Dauerhafte Anweisung für die Analysen speichern |
   | 2 | `/analyze` | Analyse-Lauf sofort starten (Bericht kommt per Webhook) |
   | 3 | `/status` | Cursor & Anweisungen pro Service anzeigen |
6. Im Chat-Space: Apps hinzufügen → LogBot → mit `@LogBot <Frage>` testen.

Die Function versteht beide Event-Formate: das Legacy-Format (`type:
MESSAGE`) und das neue Add-on-Format (`chat.messagePayload` /
`chat.appCommandPayload`), das die aktuelle Console-Konfiguration
("common HTTP endpoint URL" bzw. per-Trigger-URLs) sendet.

The endpoint is `--allow-unauthenticated` at the HTTP level, but hardened in
code: Chat events must carry a valid Google-signed bearer token (issuer
`chat@system.gserviceaccount.com`, audience = project number via
`CHAT_AUDIENCE`), and the Scheduler trigger must send the shared
`ANALYZE_TOKEN`. Requests without either are rejected (401/403).

## Local usage

```bash
pip install -r requirements.txt
python -m functions_framework --target log_intelligence_webhook  # serve locally
```
