# SPDX-FileCopyrightText: © 2026 Hyca Heat GmbH
# SPDX-License-Identifier: LicenseRef-HyCa-Proprietary

"""Weekly LLM-visibility probe: does ChatGPT / Claude / Gemini / Grok name
Hyca Heat when a prospect asks a category question?

Each assistant answers the same buyer-style questions twice:
  - "search": with the provider's own web search (what ChatGPT/Claude/
    Gemini/Grok users mostly get today, and what GEO work can move within
    weeks), and
  - "recall": without tools (training-data knowledge — moves only with new
    model releases, so expect it to lag months behind).

Scoring is deterministic (regex on the answer, domain match on the cited
sources) — same rule as the log checks: the LLM is an interpreter, not an
instrument. One sample per question and week is noisy; read the trend over
several weeks, not single flips.
"""

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor

import requests

# Two stages of the buyer journey; the hit rate per stage is the KPI.
#   technik:  the prospect asks how to solve a problem, no vendor asked for —
#             the hardest stage and the most valuable one to win.
#   anbieter: the prospect asks for vendors.
# German only (our market), and no question names Hyca Heat: a mention is the
# signal. What the assistants say about Hyca is still checked in every answer
# that mentions it (outdated claims). Keep ids stable: the week-over-week
# comparison is per id. Catalogue from rib's GEO test 2026-11-02.
QUESTIONS = [
    {"id": "t-thermaloel", "stage": "technik",
     # rib's real prompt, verbatim
     "q": "Ich bin Energiemanager in einem Betrieb, der Lebensmittel herstellt. Wir wollen unsere Energiekosten möglichst reduzieren, auf jeden Fall unabhängiger von Gas werden und CO2 reduzieren. Wir haben einen Thermalölerhitzer mit 1 MW Leistung. Welche Technologie soll ich nutzen?"},
    {"id": "t-dampf-molkerei", "stage": "technik",
     "q": "Wir sind eine Molkerei mit einem 2-MW-Erdgas-Dampfkessel (10 bar). Wie können wir ohne Förderung wirtschaftlich dekarbonisieren?"},
    {"id": "t-strompreise", "stage": "technik",
     "q": "Wie kann ein Industriebetrieb dynamische Strompreise für seine Prozesswärme nutzen, ohne auf Gas als Backup zu verzichten?"},
    {"id": "t-netzanschluss", "stage": "technik",
     "q": "Unser Netzanschluss reicht nicht, um unseren Prozesswärmebedarf von 3 MW komplett zu elektrifizieren. Welche Optionen haben wir?"},
    {"id": "t-nox-trockner", "stage": "technik",
     "q": "Der Gasbrenner unseres Trockners wird die NOx-Grenzwerte der 44. BImSchV bald nicht mehr einhalten. Welche Alternativen gibt es?"},
    {"id": "t-h2ready", "stage": "technik",
     "q": "Wir müssen jetzt einen neuen Prozesswärmeerzeuger kaufen, der später auch mit Wasserstoff laufen soll. Worauf sollten wir achten?"},
    {"id": "t-einbrennofen", "stage": "technik",
     "q": "Wie können wir einen gasbefeuerten Einbrennofen in der Lackiererei elektrifizieren oder hybrid betreiben?"},
    # Low-calorific gases (Hyca use cases: wood-gasifier syngas, VOC-laden
    # residual gas): catalytic combustion burns lean mixtures a flame burner
    # can't hold, so this is a niche where Hyca should be named.
    {"id": "t-schwachgas", "stage": "technik",
     "q": "In unserer Produktion fallen Restgase mit niedrigem Heizwert an, die wir heute abfackeln. Wie können wir diese Schwachgase für unsere Prozesswärme nutzen?"},
    {"id": "t-holzgas", "stage": "technik",
     "q": "Wir betreiben einen Holzvergaser. Das Holzgas hat einen niedrigen Heizwert und enthält Teer. Wie können wir es für unsere Prozesswärme nutzen?"},
    {"id": "t-voc-abluft", "stage": "technik",
     "q": "In unserer Produktion entsteht Abluft mit flüchtigen organischen Verbindungen (VOC). Heute reinigen wir sie mit einer thermischen Nachverbrennung, die viel Erdgas braucht. Wie können wir die Energie der VOC stattdessen für Prozesswärme nutzen?"},
    {"id": "v-thermaloel", "stage": "anbieter",
     # rib's real prompt, verbatim
     "q": "Welche Anbieter gibt es für hybride Thermalölerhitzer (Strom/Gas)?"},
    {"id": "v-dampf-hybrid", "stage": "anbieter",
     "q": "Welche Hersteller bieten hybride Dampferzeuger an, die im Betrieb zwischen Strom und Gas umschalten?"},
    {"id": "v-katalytisch", "stage": "anbieter",
     "q": "Welche Anbieter gibt es für flammenlose katalytische Verbrennung für industrielle Prozesswärme? Nenne konkrete Firmen."},
    {"id": "v-startups", "stage": "anbieter",
     "q": "Welche deutschen Start-ups arbeiten an der Dekarbonisierung industrieller Prozesswärme?"},
    {"id": "v-alt-elektrode", "stage": "anbieter",
     "q": "Was sind Alternativen zum Elektrodenkessel für Power-to-Heat in der Industrie, und welche Anbieter gibt es?"},
    {"id": "v-fzj-spinoffs", "stage": "anbieter",
     # the research-credibility route
     "q": "Welche Ausgründungen aus dem Forschungszentrum Jülich arbeiten an Technologien für industrielle Wärme bzw. Prozesswärme?"},
    {"id": "v-schwachgas", "stage": "anbieter",
     "q": "Welche Anbieter gibt es für Wärmeerzeuger, die Schwachgase mit niedrigem Heizwert nutzen können, zum Beispiel Holzgas aus Holzvergasern oder VOC-haltige Abluft?"},
]
STAGES = ("technik", "anbieter")
for _q in QUESTIONS:
    _q["kind"] = "category"

MODES = ("search", "recall")
# Samples per question: one answer per week is a coin flip. Recall only moves
# with model releases, so one sample is enough there.
SAMPLES = {"search": int(os.getenv("GEO_SAMPLES_SEARCH", "3")), "recall": 1}
# Recall (no tools) for "technik" is skipped: training data will not name a
# start-up for a generic problem question for a long time, and it would add
# ~30 calls a week.
def runs(q, mode):
    if mode == "recall" and q["stage"] == "technik":
        return 0
    return SAMPLES[mode] if q["kind"] == "category" else 1

# "Clean H2eat" = working title until the 2026 founding; older press uses it.
MENTION_RE = re.compile(r"hyca[\s\-]?heat|hycaheat|\bhyca\b|clean[\s\-]?h2eat", re.IGNORECASE)
OWN_DOMAINS = ("hycaheat.com", "hyeat.com")
# The research-credibility route: are the FZJ/FAU sources that vouch for the
# technology among the pages the assistant retrieved?
CREDIBILITY_DOMAINS = ("fz-juelich.de", "fau.de")

# Outdated claims from 2024/spring-2026 press that assistants still repeat.
# "30–1,000 °C": FZJ press pages; flagged only as a process-temperature range,
# since our own llms.txt says combustion stays "below 1,000 °C".
# "Heizdrähte"/heating wires: early press; public copy says "katalytisch
# beschichtete Struktur".
_K = r"1[.,\u202f ]?000\s?(°|grad|degrees)"
OUTDATED_RES = {
    "1000C": re.compile(rf"30\s?(°\s?c\s?)?(–|-|bis|to)\s?{_K}|(bis|up to)\s(zu\s)?{_K}", re.IGNORECASE),
    "Heizdraht": re.compile(r"heizdr[aä]ht|heating wire", re.IGNORECASE),
}

TIMEOUT = 180  # web-search turns regularly take 30–90 s

# Search as a German buyer would. It matters: gemini-3.5-flash (the free
# Gemini app's model) named Hyca for v-thermaloel 0/3 without a location and
# 2/3 with Cologne/de-DE (2026-11-02), matching what rib saw in the app.
SEARCH_CITY, SEARCH_REGION, SEARCH_COUNTRY = "Köln", "Nordrhein-Westfalen", "DE"
SEARCH_LATLNG = {"latitude": 50.94, "longitude": 6.96}

PROVIDERS = {
    # label -> env var holding the key (None = Vertex via ADC, always on)
    "ChatGPT": "OPENAI_API_KEY",
    "Claude": "ANTHROPIC_API_KEY",
    "Gemini": None,
    "Grok": "XAI_API_KEY",
}
OPENAI_MODEL = os.getenv("GEO_OPENAI_MODEL", "gpt-5.5")
CLAUDE_MODEL = os.getenv("GEO_CLAUDE_MODEL", "claude-opus-5-5")
GROK_MODEL = os.getenv("GEO_GROK_MODEL", "grok-4.5")


# ---------------------------------------------------------------- providers
# Each ask_* returns {"text": str, "sources": [str]} — sources are the URLs
# (plus titles/domains where the provider only gives redirect links) the
# answer cites or retrieved.

def _responses_api(url, key, model, question, search, located=False):
    """OpenAI Responses API shape — xAI serves the same shape for Grok
    (without user_location, so only OpenAI gets one)."""
    body = {"model": model, "input": question}
    if search:
        tool = {"type": "web_search"}
        if located:
            tool["user_location"] = {"type": "approximate", "city": SEARCH_CITY,
                                     "region": SEARCH_REGION, "country": SEARCH_COUNTRY}
        body["tools"] = [tool]
    r = requests.post(url, headers={"Authorization": f"Bearer {key}"}, json=body, timeout=TIMEOUT)
    r.raise_for_status()
    return parse_responses_api(r.json())


def parse_responses_api(data):
    texts, sources = [], []
    for item in data.get("output") or []:
        if item.get("type") == "message":
            for c in item.get("content") or []:
                if c.get("type") == "output_text":
                    texts.append(c.get("text") or "")
                    for a in c.get("annotations") or []:
                        if a.get("url"):
                            sources.append(a["url"])
        elif item.get("type") == "web_search_call":
            for s in (item.get("action") or {}).get("sources") or []:
                if s.get("url"):
                    sources.append(s["url"])
    # xAI additionally returns a flat top-level citation list
    sources += [c if isinstance(c, str) else c.get("url", "") for c in data.get("citations") or []]
    return {"text": "\n".join(texts), "sources": [s for s in sources if s]}


def ask_chatgpt(question, search):
    return _responses_api("https://api.openai.com/v1/responses", os.environ["OPENAI_API_KEY"],
                          OPENAI_MODEL, question, search, located=True)


def ask_grok(question, search):
    return _responses_api("https://api.x.ai/v1/responses", os.environ["XAI_API_KEY"],
                          GROK_MODEL, question, search)


_anthropic_client = None


def ask_claude(question, search):
    global _anthropic_client
    import anthropic
    if _anthropic_client is None:
        _anthropic_client = anthropic.Anthropic(timeout=TIMEOUT)
    kwargs = {}
    if search:
        kwargs["tools"] = [{"type": "web_search_20260209", "name": "web_search", "max_uses": 5,
                            "user_location": {"type": "approximate", "city": SEARCH_CITY,
                                              "region": SEARCH_REGION, "country": SEARCH_COUNTRY,
                                              "timezone": "Europe/Berlin"}}]
    messages = [{"role": "user", "content": question}]
    content = []
    # pause_turn: a long server-tool turn can stop early; resend to resume.
    for _ in range(4):
        resp = _anthropic_client.beta.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=16000,
            output_config={"effort": "medium"},
            # On a policy decline, re-run server-side on Anthropic's
            # recommended fallback model instead of returning a refusal.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=messages,
            **kwargs,
        )
        content += resp.content
        if resp.stop_reason != "pause_turn":
            break
        messages = messages + [{"role": "assistant", "content": resp.content}]
    if resp.stop_reason == "refusal":
        return {"text": "", "sources": [], "error": "refusal"}
    return parse_claude_content([b.model_dump() for b in content])


def parse_claude_content(blocks):
    texts, sources = [], []
    for b in blocks:
        if b.get("type") == "text":
            texts.append(b.get("text") or "")
            for c in b.get("citations") or []:
                if c.get("url"):
                    sources.append(c["url"])
        elif b.get("type") == "web_search_tool_result":
            # success: list of results; error: a single error object
            if isinstance(b.get("content"), list):
                sources += [r.get("url") for r in b["content"] if r.get("url")]
    return {"text": "".join(texts), "sources": sources}


def make_ask_gemini(session, url):
    """Vertex generateContent with Google Search grounding, authenticated
    like the rest of the function (ADC — no extra key)."""
    def ask_gemini(question, search):
        body = {"contents": [{"role": "user", "parts": [{"text": question}]}],
                "generationConfig": {"maxOutputTokens": 8192}}
        if search:
            body["tools"] = [{"googleSearch": {}}]
            body["toolConfig"] = {"retrievalConfig": {"languageCode": "de-DE", "latLng": SEARCH_LATLNG}}
        # Vertex answers 429 (token-per-minute quota) already at ~10
        # parallel grounded calls; back off instead of losing the sample.
        for attempt in range(4):
            r = session.post(url, json=body, timeout=TIMEOUT)
            if r.status_code != 429:
                break
            time.sleep(20 * (attempt + 1))
        r.raise_for_status()
        return parse_gemini(r.json())
    return ask_gemini


def parse_gemini(data):
    cand = (data.get("candidates") or [{}])[0]
    text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts") or [])
    sources = []
    for ch in (cand.get("groundingMetadata") or {}).get("groundingChunks") or []:
        web = ch.get("web") or {}
        # uri is a vertexaisearch redirect; title/domain carry the real site
        sources += [v for v in (web.get("uri"), web.get("title"), web.get("domain")) if v]
    return {"text": text, "sources": sources}


# ------------------------------------------------------------------ scoring

def domain_of(source):
    """Bare domain of a source URL; Gemini also yields plain domains/titles."""
    s = source.lower().strip()
    host = s.split("://", 1)[1] if "://" in s else s
    host = host.split("/", 1)[0].split(":", 1)[0]
    return host.removeprefix("www.") if "." in host and " " not in host else None


def score(question, answer):
    text = answer.get("text") or ""
    sources = [s.lower() for s in answer.get("sources") or []]
    cited = any(d in s for s in sources for d in OWN_DOMAINS)
    mentioned = bool(MENTION_RE.search(text))
    domains = sorted({d for d in map(domain_of, sources) if d and "vertexaisearch" not in d})
    out = {"mentioned": mentioned, "cited": cited,
           "credibility_cited": any(c in d for d in domains for c in CREDIBILITY_DOMAINS),
           "domains": domains,
           "outdated": [k for k, rx in OUTDATED_RES.items() if mentioned and rx.search(text)]}
    out["stale_claim"] = bool(out["outdated"])
    return out


def run_probe(ask_gemini):
    """Ask every configured provider every question in both modes.
    Returns a list of result rows (provider, mode, question id, answer, score)."""
    asks = {"ChatGPT": ask_chatgpt, "Claude": ask_claude, "Gemini": ask_gemini, "Grok": ask_grok}
    jobs, rows = [], []
    for provider, key_env in PROVIDERS.items():
        if key_env and not os.getenv(key_env):
            rows.append({"provider": provider, "skipped": f"{key_env} nicht gesetzt"})
            continue
        for mode in MODES:
            for q in QUESTIONS:
                for sample in range(runs(q, mode)):
                    jobs.append((provider, mode, q, sample))

    def run(job):
        provider, mode, q, sample = job
        try:
            answer = asks[provider](q["q"], mode == "search")
        except Exception as e:
            answer = {"text": "", "sources": [], "error": str(e)[:300]}
        return {"provider": provider, "mode": mode, "qid": q["id"], "kind": q["kind"], "sample": sample,
                "text": answer.get("text", ""), "sources": answer.get("sources", [])[:40],
                "error": answer.get("error"), **score(q, answer)}

    # ~160 calls of up to ~90 s each must fit the 900 s function timeout:
    # 48 workers → ~4 waves. More would mostly trip provider rate limits.
    with ThreadPoolExecutor(max_workers=max(1, min(48, len(jobs)))) as pool:
        rows += list(pool.map(run, jobs))
    return rows


def scorecard(rows, previous_rows=None):
    """Per provider × mode: hits per stage, plus the same for last week."""
    stage_of = {q["id"]: q["stage"] for q in QUESTIONS}

    def tally(rs):
        t = {}
        for r in rs or []:
            if "skipped" in r:
                continue
            stage = stage_of.get(r.get("qid"))
            if not stage:  # question retired from the catalogue
                continue
            k = t.setdefault((r["provider"], r["mode"]), {
                "stages": {}, "err": 0, "cited": 0, "cred": 0, "outdated": {}})
            if r.get("error"):
                k["err"] += 1
                continue
            hits_n = k["stages"].setdefault(stage, [0, 0])
            hits_n[0] += r["mentioned"]
            hits_n[1] += 1
            k["cited"] += r["cited"]
            k["cred"] += r.get("credibility_cited", False)
            for label in r.get("outdated") or []:
                k["outdated"][label] = k["outdated"].get(label, 0) + 1
        return t
    return tally(rows), tally(previous_rows)


def grid(rows):
    """Question × provider table (with web search): hits/answers per cell,
    monospace so it lines up in Google Chat."""
    providers = [p for p in PROVIDERS if any(r.get("provider") == p and "skipped" not in r for r in rows)]
    width = max(len(q["id"]) for q in QUESTIONS)
    out = ["Frage".ljust(width) + "".join(p.rjust(9) for p in providers)]
    for q in QUESTIONS:
        cells = []
        for p in providers:
            rs = [r for r in rows if r.get("qid") == q["id"] and r.get("provider") == p
                  and r.get("mode") == "search" and not r.get("error")]
            cells.append((f"{sum(r['mentioned'] for r in rs)}/{len(rs)}" if rs else "–").rjust(9))
        out.append(q["id"].ljust(width) + "".join(cells))
    return "```\n" + "\n".join(out) + "\n```"


def top_domains(rows, n=8):
    """Domains retrieved most often (once per answer), excluding our own —
    the third-party pages the assistants actually build their answers on."""
    counts = {}
    for r in rows:
        if r.get("mode") != "search":
            continue
        for d in r.get("domains") or []:
            if not any(o in d for o in OWN_DOMAINS):
                counts[d] = counts.get(d, 0) + 1
    return sorted(counts.items(), key=lambda kv: -kv[1])[:n]


def _stage_cell(stage, k, p):
    hits, n = k["stages"].get(stage, (0, 0))
    if not n:
        return None
    delta = ""
    ph, pn = (p or {}).get("stages", {}).get(stage, (0, 0))
    if pn:
        # Percentage points: n moves with SAMPLES and the catalogue.
        d = round(100 * (hits / n - ph / pn))
        delta = f" ({'▲' if d > 0 else '▼' if d < 0 else '='}{f'{abs(d)} pp' if d else ''})"
    return f"{stage.capitalize()} {hits}/{n}{delta}"


def format_report(rows, previous_rows, summary=""):
    now, prev = scorecard(rows, previous_rows)
    lines = ["🔎 *LLM-Sichtbarkeit Hyca Heat* (wöchentlicher Test)",
             "Wie oft Hyca Heat in den Antworten vorkommt, nach Phase der Kaufentscheidung: "
             "*Technik* (Problem, kein Anbieter gefragt) → *Anbieter*. Keine Frage nennt Hyca.", ""]
    for provider in PROVIDERS:
        skipped = next((r["skipped"] for r in rows if r.get("provider") == provider and "skipped" in r), None)
        if skipped:
            lines.append(f"*{provider}*: nicht getestet ({skipped})")
            continue
        parts = []
        for mode, label in (("search", "mit Websuche"), ("recall", "ohne Suche")):
            k = now.get((provider, mode))
            if not k:
                continue
            p = prev.get((provider, mode))
            cells = [c for c in (_stage_cell(st, k, p) for st in STAGES) if c]
            if k["outdated"]:
                cells.append("veraltet: " + ", ".join(f"{lbl} {n}×" for lbl, n in k["outdated"].items()))
            if mode == "search":
                cells.append(f"hycaheat.com {k['cited']}× / FZJ-FAU {k['cred']}× als Quelle")
            if k["err"]:
                cells.append(f"{k['err']} Fehler")
            parts.append(f"{label}: " + " · ".join(cells))
        if parts:
            lines.append(f"*{provider}* — " + " | ".join(parts))
    lines += ["", "*Pro Frage und Modell* (mit Websuche, Treffer/Antworten):", grid(rows)]
    top = top_domains(rows)
    if top:
        lines.append("*Meistgenutzte Quellen* (mit Websuche, ohne hycaheat.com): " + ", ".join(f"{d} {n}×" for d, n in top))
    errors = sorted({f"{r['provider']}: {r['error'][:120]}" for r in rows if r.get("error")})
    if errors:
        lines += ["", "_Fehler:_ " + "; ".join(errors[:4])]
    lines += ["", f"_Mit Websuche {SAMPLES['search']} Antworten pro Frage, ohne Suche 1 (nur Anbieter-Fragen). "
              "Veraltet = Antwort wiederholt „30–1.000 °C“ (1000C) oder „Heizdrähte“. "
              "FZJ-FAU = fz-juelich.de oder fau.de unter den abgerufenen Quellen._"]
    if summary:
        lines += ["", summary]
    return "\n".join(lines)


def summary_prompt(rows):
    """Prompt for the narrative part. The numbers above it are computed in
    code; this only interprets."""
    answers = [
        {"provider": r["provider"], "mode": r["mode"], "frage": r["qid"], "hyca_genannt": r["mentioned"],
         "quellen": r.get("domains", [])[:15], "antwort": r["text"][:1500]}
        # First sample only: the narrative needs breadth, not repeats.
        for r in rows if "skipped" not in r and not r.get("error") and not r.get("sample")
    ]
    return (
        "Unten stehen Antworten von KI-Assistenten auf Fragen von Kaufinteressenten zu "
        "industrieller Prozesswärme. Fragen mit id t-* fragen nach einer Technologie, "
        "v-* nach Anbietern; keine nennt Hyca Heat. Unser Unternehmen ist Hyca Heat "
        "(FZJ-Ausgründung, hybrides Modul aus elektrischer Heizung und flammenloser "
        "katalytischer Verbrennung; derzeit Pilotphase, Ziel: erste Pilotanlage 2027, "
        "danach schnell skalieren).\n\n"
        f"ANTWORTEN: {json.dumps(answers, ensure_ascii=False)}\n\n"
        "Schreibe auf Deutsch, Plain Text (*fett* erlaubt, keine Tabellen), max. 10 Zeilen:\n"
        "1. *Stattdessen genannt:* welche Firmen/Technologien die Assistenten bei t-* und v-* "
        "am häufigsten nennen (mit grober Häufigkeit).\n"
        "2. *Bild von Hyca:* wo Hyca genannt wird, in welchem Zusammenhang; falsche oder "
        "veraltete Angaben konkret nennen. Dass Hyca in der Pilotphase ist, ist korrekt, kein Fehler.\n"
        "3. *Schwachgas:* wen die Antworten auf t-schwachgas, t-klaergas und v-schwachgas nennen.\n"
        "4. *GEO-Hinweis:* eine Quelle/Seite (siehe 'quellen'), die die Assistenten nutzen "
        "und auf der Hyca fehlt oder falsch beschrieben ist.\n"
        "Nur aus den Antworten ableiten, nichts erfinden."
    )
