# Federal Register Change Monitor — Effective-Date Diffs, Comment Deadlines & Delay/Correction Alerts

Monitor the **official, key-free Federal Register API** (federalregister.gov) for new rules, proposed rules and notices — and, unlike a plain scraper, **diff rulemakings over time**: when a later document in the same rulemaking family (RIN / docket) moves the effective date or the comment deadline, or is a delay / postponement / withdrawal / correction notice, this Actor says so, with the previous value and the number of days moved.

One normalized row per document (39 fields), stateful `trackChanges` monitor mode (emit only new or changed documents), keyword / agency / type / CFR / docket / RIN / significance filters and full-text search. Built for compliance, regulatory-affairs, legal, government-affairs and GRC teams that run it on a daily schedule.

No login, no cookies, no API key, no proxy, no HTML scraping, no paid data provider. Federal Register data is public-domain U.S. government data.

## Why this Actor?

The Store already has Federal Register *scrapers* (30+ little search wrappers, none with meaningful usage). What compliance teams actually need is **change detection**: "did the rule I prepared for get delayed, extended, corrected or withdrawn, and by how many days?"

1. **Rulemaking-family timeline diff.** Documents are grouped by RIN (`regulation_id_numbers`) → first docket ID → document number. The Actor walks each family chronologically (across the current window and the previous run) and compares `effective_on` and `comments_close_on` between consecutive documents. A delay notice that pushes a rule from 2026-12-28 to 2027-06-21 is emitted with `change_types: ["new","related_action","effective_date_changed","delay_notice"]`, `previous_effective_on: "2026-12-28"` and `effective_date_change_days: 175`.
2. **Delay / withdrawal / correction signals.** `delay_signal` + `delay_signal_terms` flag timing-change language (delay, postpone, extension, stay, suspend, withdraw, rescind, vacatur, reopen, defer, toll) in the title, action, abstract and dates text. `is_correction` / `correction_of` flag correction documents (Federal Register `correction_of`).
3. **One flat schema (39 fields)** — document number, title, type/subtype, abstract, action, publication/effective/comment dates, effective status + days-to-effective, comment status + days-to-close, E.O. 12866 significance, agencies + slugs, docket IDs, RINs, CFR references, topics, president / executive order number, links (HTML, PDF, raw text), citation, change annotations.
4. **Stateful monitor (`trackChanges`, default on).** Seen documents and each family's latest effective date / comment deadline are stored in the named key-value store `federal-register-change-monitor-state`. On the next scheduled run only new or changed documents are pushed — an unchanged day costs the start event only. `onlyNew` is available as a lighter "new document numbers only" mode.
5. **Filters at collection time** — agencies (slugs), document types (`RULE`, `PRORULE`, `NOTICE`, `PRESDOC`), full-text terms, CFR titles, docket IDs, RINs, E.O. 12866 significant only, lookback window or explicit `since`/`until`, plus client-side include / exclude keywords and a `delaySignalsOnly` "what got delayed or corrected" radar.
6. **Stays polite and resilient** — minimum 0.5 s between Federal Register API requests, 429/5xx exponential backoff with `Retry-After`, and a failing query never stops the other queries (a run always finishes with exit code 0 and a `SUMMARY` record).

## Input

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `agencies` | string[] | `[]` | Agency slugs, e.g. `["food-and-drug-administration","securities-and-exchange-commission"]` (OR) |
| `documentTypes` | string[] | `[]` | `RULE`, `PRORULE`, `NOTICE`, `PRESDOC` (display names like "Proposed Rule" also accepted) |
| `terms` | string[] | `[]` | Full-text queries, one per entry (each run as its own search, results merged / de-duplicated) |
| `cfrTitles` | string[] | `[]` | CFR title numbers, e.g. `["21","29"]` (single title filtered by API, multiple by `cfr_references`) |
| `dockets` | string[] | `[]` | Docket IDs, e.g. `["USCIS-2026-0595"]` (any match) |
| `rinIds` | string[] | `[]` | Regulation Identifier Numbers, e.g. `["1903-AA24"]` (any match) |
| `significantOnly` | boolean | `false` | E.O. 12866 significant rules only |
| `keywords` | string[] | `[]` | Case-insensitive include filter on title/abstract/action/topics/agencies/dockets/RINs/CFR/citation (ANY) |
| `excludeKeywords` | string[] | `[]` | Drop document when ANY matches the same text |
| `lookbackHours` | integer | `168` | Publication window in hours (1–8760) when `since` is empty |
| `since` | string | – | Explicit start date `YYYY-MM-DD` (UTC); overrides `lookbackHours` |
| `until` | string | – | Explicit end date `YYYY-MM-DD` (UTC); defaults to today (UTC) |
| `maxItems` | integer | `200` | Cap on raw documents pulled per run (newest first), 1–2000 |
| `trackChanges` | boolean | `true` | Stateful monitor: emit new + changed documents with change annotations; takes precedence over `onlyNew` |
| `onlyNew` | boolean | `false` | With `trackChanges: false`: emit only document numbers never delivered before |
| `delaySignalsOnly` | boolean | `false` | Emit only delay / correction / effective-date / comment-deadline change documents |
| `requestDelaySecs` | number | `0.5` | Pause between API requests (the Actor keeps ≥ 0.5 s) |

### Example inputs

**Daily FDA rule watch (only new or changed, change-annotated):**
```json
{
  "agencies": ["food-and-drug-administration"],
  "documentTypes": ["RULE", "PRORULE"],
  "lookbackHours": 168,
  "maxItems": 200,
  "trackChanges": true
}
```

**"What got delayed or corrected this month?" radar:**
```json
{
  "terms": ["delay of effective date"],
  "lookbackHours": 720,
  "maxItems": 100,
  "delaySignalsOnly": true,
  "trackChanges": true
}
```

**Watch one rulemaking by RIN (effective-date / comment-deadline diff):**
```json
{
  "rinIds": ["1903-AA24"],
  "lookbackHours": 8760,
  "maxItems": 200,
  "trackChanges": false
}
```

**Significant rules touching artificial intelligence, last 30 days:**
```json
{
  "terms": ["artificial intelligence"],
  "significantOnly": true,
  "lookbackHours": 720,
  "maxItems": 100,
  "trackChanges": false
}
```

**Open comment deadlines for a topic, closing soon (use `comment_status` / `days_until_comment_close`):**
```json
{
  "agencies": ["centers-for-medicare-medicaid-services"],
  "documentTypes": ["PRORULE"],
  "keywords": ["comment"],
  "lookbackHours": 336,
  "maxItems": 100,
  "trackChanges": false
}
```

## Output

Every emitted document is one dataset row (39 fields):

| Field | Example |
| --- | --- |
| `id` | `fedreg:2026-26018` |
| `document_number` | `2026-26018` |
| `title` | `Rescinding New Construction Requirements Related to Nondiscrimination in Federally Assisted Programs or Activities` |
| `type` / `subtype` | `Rule` / `` |
| `abstract`, `action` | agency summary; `Direct final rule; further delay of effective date.` |
| `publication_date` | `2026-12-22` |
| `effective_on` | `2027-06-21` |
| `comments_close_on` | `` or `2027-02-02` |
| `days_until_effective` | `180` (negative = days since it took effect; `-1` = no date) |
| `effective_status` | `scheduled` \| `effective_soon` (≤30 days) \| `in_effect` \| `unknown` |
| `days_until_comment_close` | `41` (negative = closed; `-1` = none) |
| `comment_status` | `open` \| `closing_soon` (≤7 days) \| `closed` \| `none` |
| `significant` | `true` / `false` (E.O. 12866) |
| `agencies` / `agency_slugs` | `["Health and Human Services Department","Food and Drug Administration"]` / `["health-and-human-services-department","food-and-drug-administration"]` |
| `docket_ids` | `["DOE-HQ-2025-0015"]` |
| `rin_ids` | `["1903-AA24"]` |
| `cfr_references` | `["21 CFR 314","21 CFR 314 ch. I"]` |
| `topics` | `["Administrative practice and procedure","Drugs"]` |
| `president` / `executive_order_number` | presidential documents only, else `` |
| `is_correction` / `correction_of` | `true` / document number being corrected |
| `delay_signal` / `delay_signal_terms` | `true` / `["delay","extension","rescind"]` |
| `change_types` | `["new","related_action","effective_date_changed","delay_notice"]` |
| `previous_effective_on` | `2026-12-28` (set when `effective_date_changed`) |
| `previous_comments_close_on` | `2027-01-04` (set when `comment_deadline_changed`) |
| `effective_date_change_days` | `175` (positive = pushed later, negative = pulled earlier) |
| `comment_deadline_change_days` | `29` |
| `previous_document_number` | `2026-13347` (earlier document in the same family) |
| `matched_term` | term query that returned the document, or matching include keyword |
| `html_url` / `pdf_url` / `raw_text_url` | federalregister.gov / govinfo.gov / full-text URLs |
| `citation` | `91 FR 84469` |
| `collected_at` | `2026-12-22T22:44:44Z` |

### How change detection works

- **Family key:** `rin:<first RIN>` → `docket:<first docket ID>` → `doc:<document number>`.
- **Timeline:** for each family the Actor sorts the current window's documents chronologically, and prepends the stored family snapshot (latest effective date / comment deadline / document number) when that stored document is not itself in the batch. For each document it compares `effective_on` and `comments_close_on` with the previous value in the family.
- **`change_types`** (order): `new` → `related_action` → `effective_date_changed` → `comment_deadline_changed` → `delay_notice` → `correction`.
- **Across runs (`trackChanges`):** the state (`FEDERAL_REGISTER_MONITOR_STATE` in the named store `federal-register-change-monitor-state`) keeps `documents` (snapshot per seen document number, capped at 60,000) and `families` (latest effective date, comment deadline, document number, publication date; capped at 50,000).
  - An unseen document is emitted (with `new` and any diff against the family's previous document).
  - A seen document is emitted again only if its own effective date or comment deadline changed.
  - An unchanged day emits nothing — the dataset stays empty and only the start event is billed.
- **Within one window (stateless too):** if both an original rule and its delay/extension notice fall inside the lookback window, the second document is still flagged `related_action` + `effective_date_changed` / `comment_deadline_changed` with the previous value, even with `trackChanges: false`.

### Delay signal vocabulary

`delay`, `postpone`, `extension`, `stay`, `suspend`, `withdraw`, `rescind`, `vacatur`, `reopen`, `defer`, `toll` — matched with word-boundary regexes on `title + action + abstract + dates` text. Signals are advisory; always confirm the effective date in the document text.

## Data source & limits

| Source | Endpoint | Auth | Notes |
| --- | --- | --- | --- |
| Federal Register documents API | `https://www.federalregister.gov/api/v1/documents.json` | none | Official API v1. Public-domain U.S. government data. Key-free. |
| Fields requested via `fields[]` | `document_number, title, type, subtype, publication_date, effective_on, comments_close_on, abstract, action, agencies, docket_ids, regulation_id_numbers, cfr_references, significant, html_url, pdf_url, raw_text_url, citation, topics, dates, correction_of, president, executive_order_number` | – | Verified live; `significance`/`publisher` are not valid field names (use `significant`). |

- **Not affiliated with or endorsed by the U.S. Office of the Federal Register / GPO.** Always confirm critical compliance decisions on the original document page. This is not legal advice.
- Volume measured live (2026-12-23 KST): 114 documents published on 2026-12-22; 1,695 documents 2026-12-01…12-22; 189 final rules in December to date; 26 E.O. 12866 significant rules 2026-12-01…12-22; full-text `"delay of effective date"` → 8 documents 2026-11-01…12-22.
- Type filter codes are `RULE`, `PRORULE`, `NOTICE`, `PRESDOC` (the API returns `PROPOSED_RULE`=0; the Actor maps display names).
- `comments_close_on` and RINs cannot be filtered server-side; the Actor filters them client-side (use `maxItems` large enough for your window, or narrow with agencies/types/terms server-side first).
- `maxItems` caps raw documents pulled per run per query (newest first, 100 per page); use `terms` / `agencies` / `documentTypes` / `lookbackHours` to focus.
- 4xx errors other than 429 skip that request; 429/5xx are retried up to 4 times with exponential backoff and `Retry-After` support; a failing query never stops the rest.
- Document numbers are stable per published document; the Federal Register does not edit published documents — changes arrive as new documents in the same RIN/docket family, which is exactly what this Actor diffs.

## Use cases

- **Compliance / regulatory affairs** — daily "what changed for our portfolios" feed (agencies, CFR titles, keywords) with effective-date moves, comment deadlines and corrections.
- **Legal & government affairs** — detect delays, stays, rescissions and comment-period extensions on watched RINs/dockets before clients ask.
- **GRC / regulatory-change-management SaaS** — scheduled incremental pulls of change-annotated rows into a warehouse or ticketing system.
- **Policy research / journalism** — "what got delayed this month" radar via `delaySignalsOnly`.
- **Trade associations / lobbyists** — monitor open comment periods (comment_status, days_until_comment_close) and significant rules by topic.
- **AI agents** — structured decision feed: one flat JSON row per change, with `change_types`, previous values and day deltas.

## Pricing (suggested PAY_PER_EVENT)

- `apify-actor-start`: **$0.003** per run
- `apify-default-dataset-item`: **$0.0015** per emitted document (new or changed)

A 100-document run costs about $0.153. A daily `trackChanges` schedule that finds 15 new or changed documents costs roughly $0.026 per day; an unchanged day costs $0.003. No charge for filtered-out or unchanged documents. (Competitor benchmarks: `pink_comic/federal-register-search` $0.002/doc, `fortuitous_pirate/federal-register-scraper` $1.86/1K, `factpipe/federal-register-monitor` $2.50/1K, `best_apis/federal-register-api` $3/1K, `nexgenwatch` start $0.02 + source checks.)

## Local development

```bash
pip install -r requirements.txt
python3 tests/test_actor.py     # live end-to-end tests (11 scenarios) -> test_results/
```

The Actor entry point is `python -m src`; local runs use `APIFY_LOCAL_STORAGE_DIR` with `INPUT.json` in `key_value_stores/default/`. All test scenarios call the real public Federal Register API; the backoff scenario uses a mocked HTTP transport and the failure-isolation scenario injects a simulated outage.
