"""Federal Register Change Monitor — Effective-Date Diffs, Comment Deadlines & Delay/Correction Alerts.

Collects documents from the **official, public, key-free Federal Register API**
(https://www.federalregister.gov/api/v1/documents.json — public-domain U.S. government data).
No login, no API key, no cookies, no HTML scraping.

Every document is normalized into one flat record (document number, title, type,
abstract, action, dates, effective status, comment status, significance, agencies,
dockets, RINs, CFR references, topics, links) and — because this is a *change
monitor* rather than a one-shot search —

  * documents are grouped into **rulemaking families** by RIN (regulation identifier
    number), else first docket ID, else document number;
  * the Actor keeps each family's latest effective date / comment deadline and the
    snapshot of every document it has seen in the named key-value store
    `federal-register-change-monitor-state`;
  * on each run it annotates new documents with `change_types`:
      - ``new``                      document number never seen before
      - ``related_action``           another document in the same rulemaking family
      - ``effective_date_changed``   effective date moved vs the previous document
      - ``comment_deadline_changed`` comment deadline moved vs the previous document
      - ``delay_notice``             delay / postponement / withdrawal / stay signal
      - ``correction``               correction document (correction_of set)
    together with previous values and day deltas; and
  * in the default ``trackChanges`` mode only new or changed documents are emitted,
    so a daily schedule stays quiet until Washington actually moves something.

Rate limiting: at least 0.5 seconds between Federal Register API requests; 429/5xx
responses are retried with exponential backoff (Retry-After honored).
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

import httpx
from apify import Actor

USER_AGENT = "apify-federal-register-change-monitor/0.1 (+https://apify.com)"
STATE_KEY = "FEDERAL_REGISTER_MONITOR_STATE"
STATE_STORE_NAME = "federal-register-change-monitor-state"  # named store -> survives between runs
MAX_SEEN_DOCS = 60000
MAX_FAMILIES = 50000
RETRY_ATTEMPTS = 4

FR_API = "https://www.federalregister.gov/api/v1/documents.json"
PER_PAGE = 100
REQUEST_MIN_INTERVAL = 0.5

# Apify pay-per-event: when the Actor is configured with a custom PPE event named in
# PPE_EVENT_NAME, every pushed dataset item is billed under that event. Synthetic
# Apify events (apify-*) such as apify-default-dataset-item are charged automatically
# by the SDK and must NOT be passed as charged_event_name (the SDK raises ValueError).
_PPE_ENV = (os.environ.get("PPE_EVENT_NAME") or "").strip()
PPE_EVENT_NAME = _PPE_ENV if _PPE_ENV and not _PPE_ENV.startswith("apify-") else None

# Field list accepted by the Federal Register API `fields[]` parameter (validated live).
FR_FIELDS = [
    "document_number",
    "title",
    "type",
    "subtype",
    "publication_date",
    "effective_on",
    "comments_close_on",
    "abstract",
    "action",
    "agencies",
    "docket_ids",
    "regulation_id_numbers",
    "cfr_references",
    "significant",
    "html_url",
    "pdf_url",
    "raw_text_url",
    "citation",
    "topics",
    "dates",
    "correction_of",
    "president",
    "executive_order_number",
]

# Federal Register API document type codes (conditions[type][]); display names are mapped too.
TYPE_CODES = {
    "rule": "RULE",
    "rules": "RULE",
    "final rule": "RULE",
    "final rules": "RULE",
    "prorule": "PRORULE",
    "proposed rule": "PRORULE",
    "proposed rules": "PRORULE",
    "proposed_rule": "PRORULE",
    "proposed rules (prorule)": "PRORULE",
    "notice": "NOTICE",
    "notices": "NOTICE",
    "presdoc": "PRESDOC",
    "presidential document": "PRESDOC",
    "presidential documents": "PRESDOC",
    "presidential_document": "PRESDOC",
    "executive order": "PRESDOC",
}

# Timing-change signals looked for in title + action + abstract + dates text.
DELAY_SIGNALS: list[tuple[str, re.Pattern[str]]] = [
    ("delay", re.compile(r"\bdelay(?:s|ed|ing)?\b", re.I)),
    ("postpone", re.compile(r"\bpostpon(?:e|es|ed|ing|ement)\b", re.I)),
    ("extension", re.compile(r"\bexten(?:d|ds|ded|ding|sion|sions)\b", re.I)),
    ("stay", re.compile(r"\bstay(?:s|ed)?\b", re.I)),
    ("suspend", re.compile(r"\bsuspend(?:s|ed|ing|sion|sions)?\b", re.I)),
    ("withdraw", re.compile(r"\bwithdraw(?:s|n|al|als)?\b", re.I)),
    ("rescind", re.compile(r"\brescind(?:s|ed|ing|sion)?\b", re.I)),
    ("vacatur", re.compile(r"\bvacat(?:e|ed|es|ing|ur)?\b", re.I)),
    ("reopen", re.compile(r"\breopen(?:s|ed|ing)?\b", re.I)),
    ("defer", re.compile(r"\bdefer(?:s|red|ring|ral)?\b", re.I)),
    ("toll", re.compile(r"\btoll(?:s|ed|ing)?\b", re.I)),
]

_WS_RE = re.compile(r"\s+")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    return _WS_RE.sub(" ", str(value)).strip()


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def parse_date(value: Any) -> date | None:
    raw = _clean_text(value)
    if len(raw) < 10:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def parse_param_date(value: Any) -> date | None:
    """Parse 'YYYY-MM-DD' or an ISO-8601 datetime into a UTC date."""
    raw = _clean_text(value)
    if not raw:
        return None
    if len(raw) == 10 and _DATE_RE.match(raw):
        return parse_date(raw)
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).date()


def iso_from_date(d: date) -> str:
    return d.isoformat()


def iso_from_ts(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def quote_term(value: Any) -> str:
    return _WS_RE.sub(" ", str(value).replace('"', " ")).strip()


def diff_days(later: str, earlier: str) -> int:
    a = parse_date(later)
    b = parse_date(earlier)
    if a is None or b is None:
        return 0
    return (a - b).days


# --------------------------------------------------------------------------- #
# input
# --------------------------------------------------------------------------- #
def parse_input(raw: dict[str, Any] | None) -> dict[str, Any]:
    raw = raw or {}

    def _list(key: str) -> list[str]:
        val = raw.get(key) or []
        if isinstance(val, str):
            val = re.split(r"[,\n]", val)
        out: list[str] = []
        for v in val:
            if v is None:
                continue
            s = _clean_text(v)
            if s and s not in out:
                out.append(s)
        return out

    def _int(key: str, default: int, lo: int, hi: int | None = None) -> int:
        try:
            val = int(raw.get(key, default))
        except (TypeError, ValueError):
            val = default
        val = max(lo, val)
        if hi is not None:
            val = min(hi, val)
        return val

    document_types: list[str] = []
    for t in _list("documentTypes"):
        code = TYPE_CODES.get(t.strip().lower())
        if code and code not in document_types:
            document_types.append(code)

    agencies: list[str] = []
    for a in _list("agencies"):
        slug = a.strip().lower().replace(" ", "-")
        if slug and slug not in agencies:
            agencies.append(slug)

    now_utc = datetime.now(timezone.utc)
    today = now_utc.date()
    lookback_hours = _int("lookbackHours", 168, 1, 8760)
    since_date = parse_param_date(raw.get("since")) or (today - timedelta(hours=lookback_hours))
    until_parsed = parse_param_date(raw.get("until"))
    until_explicit = until_parsed is not None
    until_date = until_parsed or today
    if until_date < since_date:
        since_date, until_date = until_date, since_date

    try:
        delay = float(raw.get("requestDelaySecs", 0.5))
    except (TypeError, ValueError):
        delay = 0.5
    delay = min(10.0, max(0.0, delay))

    track_changes = bool(raw.get("trackChanges", True))
    only_new = bool(raw.get("onlyNew", False)) and not track_changes

    return {
        "agencies": agencies,
        "documentTypes": document_types,
        "terms": _list("terms"),
        "cfrTitles": _list("cfrTitles"),
        "dockets": _list("dockets"),
        "rinIds": [r.strip().upper() for r in _list("rinIds")],
        "significantOnly": bool(raw.get("significantOnly", False)),
        "keywords": _list("keywords"),
        "excludeKeywords": _list("excludeKeywords"),
        "since_date": since_date,
        "until_date": until_date,
        "until_explicit": until_explicit,
        "today": today,
        "maxItems": _int("maxItems", 200, 1, 2000),
        "trackChanges": track_changes,
        "onlyNew": only_new,
        "delaySignalsOnly": bool(raw.get("delaySignalsOnly", False)),
        "requestDelaySecs": delay,
    }


def spec_count(cfg: dict[str, Any]) -> int:
    return max(1, len(cfg["terms"]))


# --------------------------------------------------------------------------- #
# normalization
# --------------------------------------------------------------------------- #
def format_cfr_reference(ref: dict[str, Any]) -> str:
    title = _clean_text(ref.get("title"))
    part = _clean_text(ref.get("part"))
    chapter = _clean_text(ref.get("chapter"))
    if not title and not part:
        return ""
    if part:
        text = f"{title} CFR {part}" if title else f"CFR {part}"
    else:
        text = f"{title} CFR"
    if chapter:
        text += f" ch. {chapter}"
    return text


def detect_delay_signals(text: str) -> list[str]:
    found: list[str] = []
    for label, rx in DELAY_SIGNALS:
        if rx.search(text) and label not in found:
            found.append(label)
    return found


def normalize_doc(raw: dict[str, Any], collected_at: str, cfg: dict[str, Any] | None = None) -> dict[str, Any] | None:
    docnum = _clean_text(raw.get("document_number"))
    if not docnum:
        return None
    title = _clean_text(raw.get("title"))
    if not title:
        return None
    today: date = (cfg or {}).get("today") or datetime.now(timezone.utc).date()

    agencies_raw = raw.get("agencies") or []
    agencies: list[str] = []
    agency_slugs: list[str] = []
    for a in agencies_raw:
        if not isinstance(a, dict):
            continue
        name = _clean_text(a.get("name")) or _clean_text(a.get("raw_name"))
        slug = _clean_text(a.get("slug"))
        if name and name not in agencies:
            agencies.append(name)
        if slug and slug not in agency_slugs:
            agency_slugs.append(slug)

    docket_ids: list[str] = []
    for d in raw.get("docket_ids") or []:
        s = _clean_text(d)
        if s and s not in docket_ids:
            docket_ids.append(s)

    rin_ids: list[str] = []
    for r in raw.get("regulation_id_numbers") or []:
        s = _clean_text(r).upper()
        if s and s not in rin_ids:
            rin_ids.append(s)

    cfr_refs: list[str] = []
    for ref in raw.get("cfr_references") or []:
        if not isinstance(ref, dict):
            continue
        s = format_cfr_reference(ref)
        if s and s not in cfr_refs:
            cfr_refs.append(s)

    topics: list[str] = []
    for t in raw.get("topics") or []:
        s = _clean_text(t)
        if s and s not in topics:
            topics.append(s)

    president_obj = raw.get("president")
    president = _clean_text(president_obj.get("name")) if isinstance(president_obj, dict) else ""
    eo = raw.get("executive_order_number")
    executive_order_number = _clean_text(eo) if eo not in (None, "") else ""
    correction_of = _clean_text(raw.get("correction_of"))
    subtype = _clean_text(raw.get("subtype"))
    action = _clean_text(raw.get("action"))
    abstract = _clean_text(raw.get("abstract"))
    pub = _clean_text(raw.get("publication_date"))
    effective_on = _clean_text(raw.get("effective_on"))
    comments_close_on = _clean_text(raw.get("comments_close_on"))
    if not _DATE_RE.match(effective_on):
        effective_on = ""
    if not _DATE_RE.match(comments_close_on):
        comments_close_on = ""

    eff_d = parse_date(effective_on)
    cc_d = parse_date(comments_close_on)
    if eff_d is not None:
        days_until_effective = (eff_d - today).days
        if days_until_effective < 0:
            effective_status = "in_effect"
        elif days_until_effective <= 30:
            effective_status = "effective_soon"
        else:
            effective_status = "scheduled"
    else:
        days_until_effective = -1
        effective_status = "unknown"

    if cc_d is not None:
        days_until_comment_close = (cc_d - today).days
        if days_until_comment_close < 0:
            comment_status = "closed"
        elif days_until_comment_close <= 7:
            comment_status = "closing_soon"
        else:
            comment_status = "open"
    else:
        days_until_comment_close = -1
        comment_status = "none"

    signal_text = " ".join([title, action, abstract, _clean_text(raw.get("dates"))])
    delay_signal_terms = detect_delay_signals(signal_text)

    return {
        "id": f"fedreg:{docnum}",
        "document_number": docnum,
        "title": title,
        "type": _clean_text(raw.get("type")),
        "subtype": subtype,
        "abstract": abstract,
        "action": action,
        "publication_date": pub,
        "effective_on": effective_on,
        "comments_close_on": comments_close_on,
        "days_until_effective": int(days_until_effective),
        "effective_status": effective_status,
        "days_until_comment_close": int(days_until_comment_close),
        "comment_status": comment_status,
        "significant": bool(raw.get("significant")),
        "agencies": agencies,
        "agency_slugs": agency_slugs,
        "docket_ids": docket_ids,
        "rin_ids": rin_ids,
        "cfr_references": cfr_refs,
        "topics": topics,
        "president": president,
        "executive_order_number": executive_order_number,
        "is_correction": bool(correction_of),
        "correction_of": correction_of,
        "delay_signal": bool(delay_signal_terms),
        "delay_signal_terms": delay_signal_terms,
        "change_types": [],
        "previous_effective_on": "",
        "previous_comments_close_on": "",
        "effective_date_change_days": 0,
        "comment_deadline_change_days": 0,
        "previous_document_number": "",
        "matched_term": "",
        "html_url": _clean_text(raw.get("html_url")),
        "pdf_url": _clean_text(raw.get("pdf_url")),
        "raw_text_url": _clean_text(raw.get("raw_text_url")),
        "citation": _clean_text(raw.get("citation")),
        "collected_at": collected_at,
    }


# --------------------------------------------------------------------------- #
# filters
# --------------------------------------------------------------------------- #
def search_blob(item: dict[str, Any]) -> str:
    return " ".join(
        [
            item.get("document_number") or "",
            item.get("title") or "",
            item.get("abstract") or "",
            item.get("action") or "",
            item.get("subtype") or "",
            item.get("citation") or "",
            " ".join(item.get("agencies") or []),
            " ".join(item.get("agency_slugs") or []),
            " ".join(item.get("docket_ids") or []),
            " ".join(item.get("rin_ids") or []),
            " ".join(item.get("cfr_references") or []),
            " ".join(item.get("topics") or []),
        ]
    ).lower()


def first_keyword_match(item: dict[str, Any], keywords: list[str]) -> str:
    if not keywords:
        return ""
    blob = search_blob(item)
    for kw in keywords:
        if kw.lower() in blob:
            return kw
    return ""


def passes_filters(item: dict[str, Any], cfg: dict[str, Any]) -> bool:
    if cfg["rinIds"]:
        if not any(r in cfg["rinIds"] for r in item.get("rin_ids") or []):
            return False
    if len(cfg["dockets"]) > 1:
        wanted = {d.lower() for d in cfg["dockets"]}
        if not any(d.lower() in wanted for d in item.get("docket_ids") or []):
            return False
    if len(cfg["cfrTitles"]) > 1:
        wanted_titles = {t.strip() for t in cfg["cfrTitles"]}
        refs = item.get("cfr_references") or []
        if not any(ref.split(" ")[0] in wanted_titles for ref in refs):
            return False
    if cfg["significantOnly"] and not item.get("significant"):
        return False
    blob = search_blob(item)
    if cfg["keywords"] and not any(kw.lower() in blob for kw in cfg["keywords"]):
        return False
    if cfg["excludeKeywords"] and any(kw.lower() in blob for kw in cfg["excludeKeywords"]):
        return False
    return True


# --------------------------------------------------------------------------- #
# HTTP client (official Federal Register API only, rate-limit aware, backoff)
# --------------------------------------------------------------------------- #
class HttpClient:
    def __init__(self, delay: float) -> None:
        self._delay = delay
        self._client = httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            follow_redirects=True,
            timeout=httpx.Timeout(60.0, connect=15.0),
        )
        self.requests = 0
        self.errors = 0
        self._last_finished: dict[str, float] = {}

    async def aclose(self) -> None:
        await self._client.aclose()

    def _min_interval(self) -> float:
        return max(REQUEST_MIN_INTERVAL, self._delay)

    async def _pace(self, host: str) -> None:
        last = self._last_finished.get(host)
        if last is None:
            return
        wait = last + self._min_interval() - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)

    async def get_json(self, url: str, params: list[tuple[str, str]] | None = None) -> dict[str, Any] | None:
        host = (urlparse(url).hostname or "").lower()
        for attempt in range(1, RETRY_ATTEMPTS + 1):
            await self._pace(host)
            try:
                resp = await self._client.get(url, params=params or [])
            except httpx.HTTPError as exc:
                self.errors += 1
                self._last_finished[host] = time.monotonic()
                Actor.log.warning(f"request error {url}: {exc!r} (attempt {attempt}/{RETRY_ATTEMPTS})")
                await asyncio.sleep(min(10.0, 2.0 * attempt))
                continue

            self._last_finished[host] = time.monotonic()
            self.requests += 1
            status = resp.status_code

            if status == 200:
                try:
                    data = resp.json()
                except ValueError as exc:
                    self.errors += 1
                    Actor.log.warning(f"invalid JSON from {url}: {exc!r}")
                    return None
                return data if isinstance(data, dict) else None

            if status == 429 or status >= 500:
                self.errors += 1
                wait = None
                retry_after = resp.headers.get("Retry-After")
                if retry_after:
                    try:
                        wait = float(retry_after)
                    except ValueError:
                        wait = None
                if wait is None:
                    wait = min(30.0, 1.5 * (2 ** (attempt - 1)))
                wait = min(60.0, max(1.0, wait))
                Actor.log.warning(
                    f"HTTP {status} from {url} — backing off {wait:.1f}s (attempt {attempt}/{RETRY_ATTEMPTS})"
                )
                await asyncio.sleep(wait)
                continue

            self.errors += 1
            Actor.log.warning(f"HTTP {status} from {url}: {resp.text[:300]}")
            return None
        return None


# --------------------------------------------------------------------------- #
# harvest
# --------------------------------------------------------------------------- #
def build_base_params(cfg: dict[str, Any]) -> list[tuple[str, str]]:
    params: list[tuple[str, str]] = [
        ("conditions[publication_date][gte]", iso_from_date(cfg["since_date"])),
        ("conditions[publication_date][lte]", iso_from_date(cfg["until_date"])),
        ("order", "newest"),
        ("per_page", str(PER_PAGE)),
    ]
    for a in cfg["agencies"]:
        params.append(("conditions[agencies][]", a))
    for t in cfg["documentTypes"]:
        params.append(("conditions[type][]", t))
    if cfg["significantOnly"]:
        params.append(("conditions[significant]", "1"))
    if len(cfg["cfrTitles"]) == 1:
        params.append(("conditions[cfr][title]", cfg["cfrTitles"][0]))
    if len(cfg["dockets"]) == 1:
        params.append(("conditions[docket_id]", cfg["dockets"][0]))
    for f in FR_FIELDS:
        params.append(("fields[]", f))
    return params


async def harvest_spec(
    client: HttpClient,
    base_params: list[tuple[str, str]],
    term: str | None,
    want: int,
    cfg: dict[str, Any],
    collected_at: str,
) -> list[dict[str, Any]]:
    params = list(base_params)
    if term:
        params.append(("conditions[term]", f'"{quote_term(term)}"'))
    records: list[dict[str, Any]] = []
    page = 1
    while len(records) < want:
        page_params = params + [("page", str(page))]
        data = await client.get_json(FR_API, page_params)
        if data is None:
            break
        results = data.get("results") or []
        if not results:
            break
        for raw in results:
            if len(records) >= want:
                break
            if not isinstance(raw, dict):
                continue
            rec = normalize_doc(raw, collected_at, cfg)
            if rec is None:
                continue
            records.append(rec)
        total_pages = _to_int(data.get("total_pages"), 1)
        if page >= total_pages or len(results) < PER_PAGE:
            break
        page += 1
    return records[:want]


# --------------------------------------------------------------------------- #
# rulemaking families & change detection
# --------------------------------------------------------------------------- #
def family_key(doc: dict[str, Any]) -> str:
    rin_ids = doc.get("rin_ids") or []
    if rin_ids:
        return "rin:" + rin_ids[0]
    docket_ids = doc.get("docket_ids") or []
    if docket_ids:
        return "docket:" + docket_ids[0]
    return "doc:" + doc["document_number"]


def doc_snapshot(doc: dict[str, Any]) -> dict[str, str]:
    return {
        "eff": doc.get("effective_on") or "",
        "cc": doc.get("comments_close_on") or "",
        "pub": doc.get("publication_date") or "",
    }


def apply_timeline_and_changes(
    candidates: list[dict[str, Any]],
    state: dict[str, Any],
    cfg: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any], dict[str, int]]:
    """Annotate candidate documents with change info and decide which to emit.

    Returns (to_emit, updated_documents_snapshot, updated_families, counters).
    """
    track_changes = cfg["trackChanges"]
    only_new = cfg["onlyNew"]
    prev_docs: dict[str, Any] = state.get("documents") if isinstance(state.get("documents"), dict) else {}
    prev_fams: dict[str, Any] = state.get("families") if isinstance(state.get("families"), dict) else {}

    ordered = sorted(candidates, key=lambda d: (d.get("publication_date") or "", d["document_number"]))
    batch_docnums = {d["document_number"] for d in ordered}

    by_family: dict[str, list[dict[str, Any]]] = {}
    for doc in ordered:
        by_family.setdefault(family_key(doc), []).append(doc)

    to_emit: list[dict[str, Any]] = []
    counters = {
        "new_documents": 0,
        "related_actions": 0,
        "effective_date_changes": 0,
        "comment_deadline_changes": 0,
        "delay_notices": 0,
        "corrections": 0,
        "unchanged_skipped": 0,
    }

    new_documents_snapshot: dict[str, Any] = dict(prev_docs)
    new_families: dict[str, Any] = dict(prev_fams)

    for fam, docs in by_family.items():
        fam_state = prev_fams.get(fam) if isinstance(prev_fams.get(fam), dict) else {}
        prev_eff = str(fam_state.get("eff") or "")
        prev_cc = str(fam_state.get("cc") or "")
        prev_doc = str(fam_state.get("doc") or "")
        # If the family's latest stored document is itself in this batch, rebuild the
        # timeline from the batch only (the stored snapshot would be that same doc).
        if prev_doc and prev_doc in batch_docnums:
            prev_eff, prev_cc, prev_doc = "", "", ""

        last_docnum = prev_doc
        last_pub = str(fam_state.get("pub") or "")

        for doc in docs:  # chronological within the family
            docnum = doc["document_number"]
            eff = doc.get("effective_on") or ""
            cc = doc.get("comments_close_on") or ""
            seen_before = docnum in prev_docs
            stored = prev_docs.get(docnum) if isinstance(prev_docs.get(docnum), dict) else {}
            doc_snapshot_changed = bool(seen_before) and (
                eff != str(stored.get("eff") or "") or cc != str(stored.get("cc") or "")
            )
            eff_changed = bool(eff and prev_eff and eff != prev_eff)
            cc_changed = bool(cc and prev_cc and cc != prev_cc)
            related = bool(prev_doc and prev_doc != docnum)

            change_types: list[str] = []
            if not seen_before and (track_changes or only_new):
                change_types.append("new")
            if related:
                change_types.append("related_action")
            if eff_changed or (doc_snapshot_changed and eff and str(stored.get("eff") or "") and eff != str(stored.get("eff") or "")):
                change_types.append("effective_date_changed")
            if cc_changed or (doc_snapshot_changed and cc and str(stored.get("cc") or "") and cc != str(stored.get("cc") or "")):
                change_types.append("comment_deadline_changed")
            if doc.get("delay_signal"):
                change_types.append("delay_notice")
            if doc.get("is_correction"):
                change_types.append("correction")

            doc["change_types"] = change_types
            if "effective_date_changed" in change_types:
                if eff_changed and prev_eff:
                    doc["previous_effective_on"] = prev_eff
                    doc["effective_date_change_days"] = diff_days(eff, prev_eff)
                elif doc_snapshot_changed and str(stored.get("eff") or ""):
                    doc["previous_effective_on"] = str(stored.get("eff") or "")
                    doc["effective_date_change_days"] = diff_days(eff, str(stored.get("eff") or ""))
            if "comment_deadline_changed" in change_types:
                if cc_changed and prev_cc:
                    doc["previous_comments_close_on"] = prev_cc
                    doc["comment_deadline_change_days"] = diff_days(cc, prev_cc)
                elif doc_snapshot_changed and str(stored.get("cc") or ""):
                    doc["previous_comments_close_on"] = str(stored.get("cc") or "")
                    doc["comment_deadline_change_days"] = diff_days(cc, str(stored.get("cc") or ""))
            if related:
                doc["previous_document_number"] = prev_doc

            # emission decision
            # - trackChanges: emit unseen documents, plus seen documents whose own
            #   snapshot (effective date / comment deadline) changed.
            # - onlyNew: emit unseen documents only.
            # - stateless search: emit every document that matched the filters.
            if track_changes:
                emit = (not seen_before) or doc_snapshot_changed
            elif only_new:
                emit = not seen_before
            else:
                emit = True

            doc["change_types"] = change_types

            if emit:
                to_emit.append(doc)
                if "new" in change_types:
                    counters["new_documents"] += 1
                if "related_action" in change_types:
                    counters["related_actions"] += 1
                if "effective_date_changed" in change_types:
                    counters["effective_date_changes"] += 1
                if "comment_deadline_changed" in change_types:
                    counters["comment_deadline_changes"] += 1
                if "delay_notice" in change_types:
                    counters["delay_notices"] += 1
                if "correction" in change_types:
                    counters["corrections"] += 1
            else:
                counters["unchanged_skipped"] += 1

            # advance the family timeline
            if eff:
                prev_eff = eff
            if cc:
                prev_cc = cc
            prev_doc = docnum
            last_docnum = docnum
            last_pub = doc.get("publication_date") or last_pub
            new_documents_snapshot[docnum] = doc_snapshot(doc)

        new_families[fam] = {"eff": prev_eff, "cc": prev_cc, "doc": last_docnum, "pub": last_pub}

    if len(new_documents_snapshot) > MAX_SEEN_DOCS:
        keys = list(new_documents_snapshot.keys())[-MAX_SEEN_DOCS:]
        new_documents_snapshot = {k: new_documents_snapshot[k] for k in keys}
    if len(new_families) > MAX_FAMILIES:
        keys = list(new_families.keys())[-MAX_FAMILIES:]
        new_families = {k: new_families[k] for k in keys}

    return to_emit, new_documents_snapshot, new_families, counters


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
async def main() -> None:
    async with Actor:
        raw_input = await Actor.get_input()
        cfg = parse_input(raw_input)
        mode = "track_changes" if cfg["trackChanges"] else ("only_new" if cfg["onlyNew"] else "stateless")
        Actor.log.info(
            "Starting Federal Register Change Monitor: "
            f"agencies={cfg['agencies']} documentTypes={cfg['documentTypes']} terms={cfg['terms']} "
            f"cfrTitles={cfg['cfrTitles']} dockets={cfg['dockets']} rinIds={cfg['rinIds']} "
            f"significantOnly={cfg['significantOnly']} keywords={cfg['keywords']} "
            f"excludeKeywords={cfg['excludeKeywords']} window={iso_from_date(cfg['since_date'])}..{iso_from_date(cfg['until_date'])} "
            f"maxItems={cfg['maxItems']} mode={mode} delaySignalsOnly={cfg['delaySignalsOnly']}"
        )

        stateful = cfg["trackChanges"] or cfg["onlyNew"]
        state_store = await Actor.open_key_value_store(name=STATE_STORE_NAME) if stateful else None
        state = await state_store.get_value(STATE_KEY) if state_store else None
        state = state if isinstance(state, dict) else {}

        collected_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        client = HttpClient(cfg["requestDelaySecs"])
        base_params = build_base_params(cfg)
        terms: list[str | None] = list(cfg["terms"]) if cfg["terms"] else [None]
        n_specs = len(terms)
        per_spec_budget = max(1, cfg["maxItems"] // n_specs)

        stats: dict[str, Any] = {
            "specs": n_specs,
            "specs_ok": 0,
            "specs_failed": 0,
            "raw_fetched": 0,
            "duplicates": 0,
            "filtered": 0,
        }
        collected: dict[str, dict[str, Any]] = {}

        try:
            for term in terms:
                remaining = cfg["maxItems"] - len(collected)
                if remaining <= 0:
                    break
                want = min(per_spec_budget, remaining) if n_specs > 1 else remaining
                try:
                    raw_records = await harvest_spec(client, base_params, term, want, cfg, collected_at)
                except Exception as exc:  # a failing query must not stop the rest
                    stats["specs_failed"] += 1
                    Actor.log.warning(f"spec term={term!r} failed: {exc!r}")
                    continue
                stats["specs_ok"] += 1
                stats["raw_fetched"] += len(raw_records)
                for rec in raw_records:
                    docnum = rec["document_number"]
                    if docnum in collected:
                        stats["duplicates"] += 1
                        if term and not collected[docnum].get("matched_term"):
                            collected[docnum]["matched_term"] = term
                        continue
                    if term:
                        rec["matched_term"] = term
                    collected[docnum] = rec
                Actor.log.info(f"spec term={term!r}: {len(raw_records)} documents")
        finally:
            await client.aclose()

        candidates: list[dict[str, Any]] = []
        for rec in collected.values():
            if not passes_filters(rec, cfg):
                stats["filtered"] += 1
                continue
            if not rec.get("matched_term") and cfg["keywords"]:
                kw = first_keyword_match(rec, cfg["keywords"])
                if kw:
                    rec["matched_term"] = kw
            candidates.append(rec)

        to_emit, new_docs_snapshot, new_families, counters = apply_timeline_and_changes(candidates, state, cfg)

        if cfg["delaySignalsOnly"]:
            kept: list[dict[str, Any]] = []
            for doc in to_emit:
                ct = doc.get("change_types") or []
                if doc.get("delay_signal") or doc.get("is_correction") or any(
                    c in ("delay_notice", "correction", "effective_date_changed", "comment_deadline_changed") for c in ct
                ):
                    kept.append(doc)
                else:
                    counters["unchanged_skipped"] += 1
            to_emit = kept

        stats.update(counters)
        stats["emitted"] = len(to_emit)
        stats["mode"] = mode

        if to_emit:
            await Actor.push_data(to_emit, charged_event_name=PPE_EVENT_NAME)
            Actor.log.info(f"pushed {len(to_emit)} documents")
        else:
            Actor.log.info("no new or changed documents to push")

        if stateful and state_store is not None:
            await state_store.set_value(
                STATE_KEY,
                {
                    "documents": new_docs_snapshot,
                    "families": new_families,
                    "last_run_at": collected_at,
                    "last_run_emitted": len(to_emit),
                },
            )

        summary = {
            **stats,
            "api_requests": client.requests,
            "api_errors": client.errors,
            "since": iso_from_date(cfg["since_date"]),
            "until": iso_from_date(cfg["until_date"]),
            "collected_at": collected_at,
        }
        await Actor.set_value("SUMMARY", summary)
        Actor.log.info(f"Finished: {summary}")


if __name__ == "__main__":
    asyncio.run(main())
