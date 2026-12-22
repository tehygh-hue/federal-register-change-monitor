"""Local end-to-end tests for the Federal Register Change Monitor Actor.

Runs the real Actor (`python -m src`) against the live official FederalRegister.gov
API (key-free, public domain) using the Apify SDK's local storage, and checks the
datasets / state it produces.

Usage (from the actor folder):
    python3 tests/test_actor.py

Outputs:
    test_results/test_report.json   – pass/fail + measured numbers
    test_results/sample_output.json – real normalized records
    test_results/<scenario>/        – raw local Apify storage per scenario
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ACTOR_DIR = Path(__file__).resolve().parent.parent
RESULTS_DIR = ACTOR_DIR / "test_results"

SCHEMA = json.loads((ACTOR_DIR / ".actor" / "output_schema.json").read_text())
SCHEMA_FIELDS = set(SCHEMA["fields"].keys())

ARRAY_FIELDS = {
    "agencies",
    "agency_slugs",
    "docket_ids",
    "rin_ids",
    "cfr_references",
    "topics",
    "delay_signal_terms",
    "change_types",
}
INT_FIELDS = {
    "days_until_effective",
    "days_until_comment_close",
    "effective_date_change_days",
    "comment_deadline_change_days",
}
BOOL_FIELDS = {"significant", "is_correction", "delay_signal"}
STRING_FIELDS = SCHEMA_FIELDS - ARRAY_FIELDS - INT_FIELDS - BOOL_FIELDS

STATE_STORE = "federal-register-change-monitor-state"
STATE_KEY = "FEDERAL_REGISTER_MONITOR_STATE"


def prepare_scenario(name: str, input_data: dict) -> Path:
    scenario_dir = RESULTS_DIR / name
    if scenario_dir.exists():
        shutil.rmtree(scenario_dir)
    kv = scenario_dir / "key_value_stores" / "default"
    kv.mkdir(parents=True)
    (kv / "INPUT.json").write_text(json.dumps(input_data, ensure_ascii=False, indent=2))
    return scenario_dir


def run_actor(scenario_dir: Path) -> tuple[int, str, float]:
    env = dict(os.environ)
    env["APIFY_LOCAL_STORAGE_DIR"] = str(scenario_dir)
    env["APIFY_LOG_LEVEL"] = "WARNING"
    t0 = time.time()
    proc = subprocess.run(
        [sys.executable, "-m", "src"],
        cwd=str(ACTOR_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=420,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or ""), time.time() - t0


def read_items(scenario_dir: Path) -> list[dict]:
    ds = scenario_dir / "datasets" / "default"
    if not ds.exists():
        return []
    items = []
    for f in sorted(ds.glob("0*.json")):
        items.append(json.loads(f.read_text()))
    return items


def read_kv(scenario_dir: Path, key: str, store: str = "default"):
    for name in (key + ".json", key):
        p = scenario_dir / "key_value_stores" / store / name
        if p.exists():
            return json.loads(p.read_text())
    return None


def write_state(scenario_dir: Path, state: dict) -> None:
    store = scenario_dir / "key_value_stores" / STATE_STORE
    store.mkdir(parents=True, exist_ok=True)
    (store / STATE_KEY).write_text(json.dumps(state, ensure_ascii=False, indent=2))


def search_blob(it: dict) -> str:
    parts = [
        str(it.get(k) or "")
        for k in ("document_number", "title", "abstract", "action", "subtype", "citation")
    ]
    for k in ("agencies", "agency_slugs", "docket_ids", "rin_ids", "cfr_references", "topics"):
        parts.extend(str(v) for v in (it.get(k) or []))
    return " ".join(parts).lower()


def validate_records(items: list[dict]) -> list[str]:
    problems: list[str] = []
    for idx, it in enumerate(items):
        missing = SCHEMA_FIELDS - set(it.keys())
        extra = set(it.keys()) - SCHEMA_FIELDS
        if missing:
            problems.append(f"item {idx}: missing fields {sorted(missing)}")
        if extra:
            problems.append(f"item {idx}: unexpected fields {sorted(extra)}")
        if not isinstance(it.get("id"), str) or it.get("id") != "fedreg:" + str(it.get("document_number")):
            problems.append(f"item {idx}: bad id {it.get('id')!r}")
        for k in STRING_FIELDS:
            if not isinstance(it.get(k), str):
                problems.append(f"item {idx}: {k} is not a string")
        for k in INT_FIELDS:
            if not isinstance(it.get(k), int) or isinstance(it.get(k), bool):
                problems.append(f"item {idx}: {k} is not an integer")
        for k in BOOL_FIELDS:
            if not isinstance(it.get(k), bool):
                problems.append(f"item {idx}: {k} is not a boolean")
        for k in ARRAY_FIELDS:
            v = it.get(k)
            if not isinstance(v, list) or any(not isinstance(x, str) for x in v):
                problems.append(f"item {idx}: {k} is not a list of strings")
        if not (it.get("html_url") or "").startswith("http"):
            problems.append(f"item {idx}: bad html_url")
        if not it.get("collected_at"):
            problems.append(f"item {idx}: missing collected_at")
        if it.get("effective_status") not in ("in_effect", "effective_soon", "scheduled", "unknown"):
            problems.append(f"item {idx}: bad effective_status {it.get('effective_status')!r}")
        if it.get("comment_status") not in ("open", "closing_soon", "closed", "none"):
            problems.append(f"item {idx}: bad comment_status {it.get('comment_status')!r}")
        # effective/comment day fields consistent with dates
        if it.get("effective_on"):
            try:
                days = (date.fromisoformat(it["effective_on"]) - datetime.now(timezone.utc).date()).days
                # tolerate a one-day rollover between collection and assertion
                if abs(days - it["days_until_effective"]) > 1:
                    problems.append(f"item {idx}: days_until_effective mismatch ({days} vs {it['days_until_effective']})")
            except ValueError:
                problems.append(f"item {idx}: bad effective_on {it.get('effective_on')!r}")
        elif it.get("days_until_effective") != -1:
            problems.append(f"item {idx}: days_until_effective should be -1 without effective_on")
        if not it.get("is_correction") and it.get("correction_of"):
            problems.append(f"item {idx}: correction_of set without is_correction")
        if it.get("effective_date_change_days") and not it.get("previous_effective_on"):
            problems.append(f"item {idx}: change days without previous_effective_on")
    return problems


def check_accounting(summary: dict) -> bool:
    """raw_fetched - duplicates - filtered == emitted + unchanged_skipped."""
    return summary.get("raw_fetched", 0) - summary.get("duplicates", 0) - summary.get("filtered", 0) == (
        summary.get("emitted", 0) + summary.get("unchanged_skipped", 0)
    )


def main() -> int:
    RESULTS_DIR.mkdir(exist_ok=True)
    report: dict = {
        "run_at_kst": time.strftime("%Y-%m-%d %H:%M:%S"),
        "actor": "federal-register-change-monitor",
        "static_checks": {},
        "scenarios": {},
    }
    all_ok = True

    # ------------------------------------------------------------------ #
    # Static checks: schemas, actor name, PPE anti-synthetic-event pattern
    # ------------------------------------------------------------------ #
    input_schema = json.loads((ACTOR_DIR / ".actor" / "input_schema.json").read_text())
    actor_json = json.loads((ACTOR_DIR / ".actor" / "actor.json").read_text())
    main_src = (ACTOR_DIR / "src" / "main.py").read_text()
    enum_in_array_items: list[str] = []

    def _walk(schema: dict, path: str = "") -> None:
        for key, value in (schema.get("properties") or {}).items():
            if isinstance(value, dict) and value.get("type") == "array":
                items = value.get("items") or {}
                if "enum" in items:
                    enum_in_array_items.append(path + key)
            if isinstance(value, dict):
                _walk(value, path + key + ".")

    _walk(input_schema)
    ppe_line = 'PPE_EVENT_NAME = _PPE_ENV if _PPE_ENV and not _PPE_ENV.startswith("apify-") else None'
    required_files = [
        "Dockerfile",
        "requirements.txt",
        "README.md",
        "src/main.py",
        "src/__main__.py",
        ".actor/actor.json",
        ".actor/input_schema.json",
        ".actor/output_schema.json",
        ".actor/dataset_schema.json",
    ]
    static = {
        "input_schema_schemaVersion_is_1": input_schema.get("schemaVersion") == 1,
        "input_schema_has_no_actorSpecification": "actorSpecification" not in input_schema,
        "input_schema_no_array_items_enum": not enum_in_array_items,
        "actor_name": actor_json.get("name") == "federal-register-change-monitor",
        "ppe_pattern_present": ppe_line in main_src,
        "charged_event_used": "charged_event_name=PPE_EVENT_NAME" in main_src,
        "required_files_present": all((ACTOR_DIR / f).exists() for f in required_files),
        "output_schema_has_expected_field_count": len(SCHEMA_FIELDS) == 39,
    }
    static_ok = all(static.values())
    report["static_checks"] = {"pass": bool(static_ok), "details": static}
    all_ok &= bool(static_ok)

    # ------------------------------------------------------------------ #
    # A. Agency + document type search (stateless)
    # ------------------------------------------------------------------ #
    a_dir = prepare_scenario(
        "scenario_a_agency_type",
        {
            "agencies": ["food-and-drug-administration"],
            "documentTypes": ["RULE"],
            "lookbackHours": 720,
            "maxItems": 5,
            "trackChanges": False,
        },
    )
    rc, log, elapsed = run_actor(a_dir)
    a_items = read_items(a_dir)
    a_summary = read_kv(a_dir, "SUMMARY") or {}
    a_ids = [i["id"] for i in a_items]
    a_problems = validate_records(a_items)
    a_cutoff = (datetime.now(timezone.utc).date() - timedelta(hours=720) - timedelta(days=1)).isoformat()
    a_ok = (
        rc == 0
        and 0 < len(a_items) <= 5
        and len(a_ids) == len(set(a_ids))
        and all(i["type"] == "Rule" for i in a_items)
        and all("food-and-drug-administration" in i["agency_slugs"] for i in a_items)
        and all(i["publication_date"] >= a_cutoff for i in a_items)
        and all(i["change_types"] == [] for i in a_items)
        and a_summary.get("mode") == "stateless"
        and a_summary.get("specs_ok") == 1
        and a_summary.get("specs_failed") == 0
        and check_accounting(a_summary)
        and not a_problems
    )
    report["scenarios"]["A_agency_type"] = {
        "pass": bool(a_ok),
        "exit_code": rc,
        "elapsed_secs": round(elapsed, 1),
        "items": len(a_items),
        "sample": [
            {
                "id": i["id"],
                "type": i["type"],
                "publication_date": i["publication_date"],
                "effective_on": i["effective_on"],
                "effective_status": i["effective_status"],
                "rin_ids": i["rin_ids"],
                "cfr_references": i["cfr_references"],
                "title": i["title"][:90],
            }
            for i in a_items[:3]
        ],
        "summary": a_summary,
        "schema_problems": a_problems[:5],
    }
    all_ok &= bool(a_ok)

    # ------------------------------------------------------------------ #
    # B. Full-text term search (stateless)
    # ------------------------------------------------------------------ #
    b_dir = prepare_scenario(
        "scenario_b_term_search",
        {
            "terms": ["artificial intelligence"],
            "lookbackHours": 720,
            "maxItems": 8,
            "trackChanges": False,
        },
    )
    rc, log, elapsed = run_actor(b_dir)
    b_items = read_items(b_dir)
    b_summary = read_kv(b_dir, "SUMMARY") or {}
    b_problems = validate_records(b_items)
    b_ok = (
        rc == 0
        and 0 < len(b_items) <= 8
        and all(i["matched_term"] == "artificial intelligence" for i in b_items)
        and len({i["document_number"] for i in b_items}) == len(b_items)
        and b_summary.get("specs_ok") == 1
        and b_summary.get("specs_failed") == 0
        and check_accounting(b_summary)
        and not b_problems
    )
    report["scenarios"]["B_term_search"] = {
        "pass": bool(b_ok),
        "exit_code": rc,
        "elapsed_secs": round(elapsed, 1),
        "items": len(b_items),
        "sample": [
            {"id": i["id"], "type": i["type"], "publication_date": i["publication_date"], "title": i["title"][:90]}
            for i in b_items[:3]
        ],
        "summary": b_summary,
        "schema_problems": b_problems[:5],
    }
    all_ok &= bool(b_ok)

    # ------------------------------------------------------------------ #
    # C. Within-window timeline diff: comment deadline extension detected
    # ------------------------------------------------------------------ #
    c_dir = prepare_scenario(
        "scenario_c_deadline_diff",
        {
            "terms": ["Child Nutrition Programs"],
            "lookbackHours": 720,
            "maxItems": 20,
            "trackChanges": False,
        },
    )
    rc, log, elapsed = run_actor(c_dir)
    c_items = read_items(c_dir)
    c_summary = read_kv(c_dir, "SUMMARY") or {}
    c_problems = validate_records(c_items)
    c_changed = [i for i in c_items if "comment_deadline_changed" in i["change_types"]]
    c_consistency = True
    for i in c_changed:
        try:
            d = (
                date.fromisoformat(i["comments_close_on"]) - date.fromisoformat(i["previous_comments_close_on"])
            ).days
            if d != i["comment_deadline_change_days"] or not i["previous_document_number"]:
                c_consistency = False
        except ValueError:
            c_consistency = False
    c_ok = (
        rc == 0
        and len(c_items) > 0
        and len(c_changed) >= 1
        and c_consistency
        and all("related_action" in i["change_types"] for i in c_changed)
        and (c_summary.get("comment_deadline_changes") or 0) >= 1
        and check_accounting(c_summary)
        and not c_problems
    )
    report["scenarios"]["C_deadline_diff"] = {
        "pass": bool(c_ok),
        "exit_code": rc,
        "elapsed_secs": round(elapsed, 1),
        "items": len(c_items),
        "items_with_comment_deadline_change": len(c_changed),
        "changed": [
            {
                "id": i["id"],
                "publication_date": i["publication_date"],
                "previous_comments_close_on": i["previous_comments_close_on"],
                "comments_close_on": i["comments_close_on"],
                "comment_deadline_change_days": i["comment_deadline_change_days"],
                "previous_document_number": i["previous_document_number"],
                "change_types": i["change_types"],
                "delay_signal_terms": i["delay_signal_terms"],
            }
            for i in c_changed[:5]
        ],
        "summary": c_summary,
        "schema_problems": c_problems[:5],
    }
    all_ok &= bool(c_ok)

    # ------------------------------------------------------------------ #
    # D. Delay / effective-date-change radar (stateless)
    # ------------------------------------------------------------------ #
    d_dir = prepare_scenario(
        "scenario_d_delay_radar",
        {
            "terms": ["delay of effective date"],
            "lookbackHours": 1440,
            "maxItems": 15,
            "trackChanges": False,
        },
    )
    rc, log, elapsed = run_actor(d_dir)
    d_items = read_items(d_dir)
    d_summary = read_kv(d_dir, "SUMMARY") or {}
    d_problems = validate_records(d_items)
    d_delay = [i for i in d_items if i["delay_signal"]]
    d_ok = (
        rc == 0
        and len(d_items) > 0
        and len(d_delay) >= 1
        and all("delay_notice" in i["change_types"] for i in d_delay)
        and all(i["delay_signal_terms"] for i in d_delay)
        and any("delay" in i["delay_signal_terms"] for i in d_delay)
        and all(i["matched_term"] == "delay of effective date" for i in d_items)
        and (d_summary.get("delay_notices") or 0) >= 1
        and check_accounting(d_summary)
        and not d_problems
    )
    report["scenarios"]["D_delay_radar"] = {
        "pass": bool(d_ok),
        "exit_code": rc,
        "elapsed_secs": round(elapsed, 1),
        "items": len(d_items),
        "items_with_delay_signal": len(d_delay),
        "sample": [
            {
                "id": i["id"],
                "publication_date": i["publication_date"],
                "effective_on": i["effective_on"],
                "delay_signal_terms": i["delay_signal_terms"],
                "change_types": i["change_types"],
                "action": i["action"][:80],
            }
            for i in d_delay[:3]
        ],
        "summary": d_summary,
        "schema_problems": d_problems[:5],
    }
    all_ok &= bool(d_ok)

    # ------------------------------------------------------------------ #
    # E. trackChanges stateful monitor: run1 delivers -> run2 = 0 ->
    #    seeded family effective date produces effective_date_changed
    # ------------------------------------------------------------------ #
    e_input = {
        "agencies": ["food-and-drug-administration"],
        "documentTypes": ["RULE"],
        "lookbackHours": 240,
        "maxItems": 10,
        "trackChanges": True,
    }
    e_dir = prepare_scenario("scenario_e_track_changes", e_input)
    rc1, log1, el1 = run_actor(e_dir)
    e_run1 = read_items(e_dir)
    e_state1 = read_kv(e_dir, STATE_KEY, store=STATE_STORE) or {}
    first_ds = e_dir / "datasets" / "default"
    if first_ds.exists():
        shutil.move(str(first_ds), str(e_dir / "run1_dataset"))
    rc2, log2, el2 = run_actor(e_dir)
    e_run2 = read_items(e_dir)
    e_summary2 = read_kv(e_dir, "SUMMARY") or {}
    e_state2 = read_kv(e_dir, STATE_KEY, store=STATE_STORE) or {}

    # Seed state: pretend the family's previous effective date was 2020-01-02 coming
    # from an older document so the current document must be flagged as changed.
    e_seed_doc = next((i for i in e_run1 if i["effective_on"] and i["rin_ids"]), None)
    e_run3: list[dict] = []
    e_summary3: dict = {}
    e_seed_ok = False
    if e_seed_doc is not None:
        fam = "rin:" + e_seed_doc["rin_ids"][0]
        seeded_state = json.loads(json.dumps(e_state2))
        seeded_state["families"][fam] = {"eff": "2020-01-02", "cc": "", "doc": "1999-00001", "pub": "2020-01-02"}
        seeded_state["documents"].pop(e_seed_doc["document_number"], None)
        write_state(e_dir, seeded_state)
        ds2 = e_dir / "datasets" / "default"
        if ds2.exists():
            shutil.rmtree(ds2)
        rc3, log3, el3 = run_actor(e_dir)
        e_run3 = read_items(e_dir)
        e_summary3 = read_kv(e_dir, "SUMMARY") or {}
        want_delta = (date.fromisoformat(e_seed_doc["effective_on"]) - date.fromisoformat("2020-01-02")).days
        e_flag = [i for i in e_run3 if i["document_number"] == e_seed_doc["document_number"]]
        e_seed_ok = (
            rc3 == 0
            and len(e_flag) == 1
            and "effective_date_changed" in e_flag[0]["change_types"]
            and e_flag[0]["previous_effective_on"] == "2020-01-02"
            and e_flag[0]["previous_document_number"] == "1999-00001"
            and e_flag[0]["effective_date_change_days"] == want_delta
        )
    else:
        rc3, el3 = 1, 0.0

    e_ok = (
        rc1 == 0
        and rc2 == 0
        and len(e_run1) > 0
        and all("new" in i["change_types"] for i in e_run1)
        and len(e_state1.get("documents") or {}) >= len(e_run1)
        and len(e_state1.get("families") or {}) >= 1
        and len(e_run2) == 0
        and (e_summary2.get("unchanged_skipped") or 0) >= len(e_run1)
        and e_summary2.get("emitted") == 0
        and e_state2.get("last_run_emitted") == 0
        and e_seed_ok
        and check_accounting(e_summary2)
    )
    report["scenarios"]["E_track_changes"] = {
        "pass": bool(e_ok),
        "exit_code": [rc1, rc2, rc3],
        "elapsed_secs": [round(el1, 1), round(el2, 1), round(el3, 1)],
        "run1_items": len(e_run1),
        "run2_items_after_rerun": len(e_run2),
        "run2_unchanged_skipped": e_summary2.get("unchanged_skipped"),
        "state_seen_documents": len(e_state1.get("documents") or {}),
        "state_families": len(e_state1.get("families") or {}),
        "seeded_change_detected": bool(e_seed_ok),
        "seeded_document": e_seed_doc["document_number"] if e_seed_doc else None,
        "run3_emitted": len(e_run3),
        "run3_change": (
            {
                "id": e_run3[0]["id"],
                "change_types": e_run3[0]["change_types"],
                "previous_effective_on": e_run3[0]["previous_effective_on"],
                "effective_on": e_run3[0]["effective_on"],
                "effective_date_change_days": e_run3[0]["effective_date_change_days"],
                "previous_document_number": e_run3[0]["previous_document_number"],
            }
            if e_run3
            else None
        ),
        "summary_run2": e_summary2,
        "summary_run3": e_summary3,
        "log_tail_run3": log3.strip().splitlines()[-3:] if e_seed_doc else [],
    }
    all_ok &= bool(e_ok)

    # ------------------------------------------------------------------ #
    # F. onlyNew: first run delivers, immediate second run = 0
    # ------------------------------------------------------------------ #
    f_input = {
        "documentTypes": ["NOTICE"],
        "lookbackHours": 24,
        "maxItems": 10,
        "trackChanges": False,
        "onlyNew": True,
    }
    f_dir = prepare_scenario("scenario_f_only_new", f_input)
    rc1, log1, el1 = run_actor(f_dir)
    f_run1 = read_items(f_dir)
    f_state1 = read_kv(f_dir, STATE_KEY, store=STATE_STORE) or {}
    ds1 = f_dir / "datasets" / "default"
    if ds1.exists():
        shutil.move(str(ds1), str(f_dir / "run1_dataset"))
    rc2, log2, el2 = run_actor(f_dir)
    f_run2 = read_items(f_dir)
    f_summary2 = read_kv(f_dir, "SUMMARY") or {}
    f_ok = (
        rc1 == 0
        and rc2 == 0
        and len(f_run1) > 0
        and all("new" in i["change_types"] for i in f_run1)
        and len(f_state1.get("documents") or {}) >= len(f_run1)
        and len(f_run2) == 0
        and (f_summary2.get("unchanged_skipped") or 0) >= len(f_run1)
        and f_summary2.get("emitted") == 0
        and f_summary2.get("mode") == "only_new"
        and check_accounting(f_summary2)
    )
    report["scenarios"]["F_only_new"] = {
        "pass": bool(f_ok),
        "exit_code": [rc1, rc2],
        "run1_items": len(f_run1),
        "run2_items_after_rerun": len(f_run2),
        "run2_unchanged_skipped": f_summary2.get("unchanged_skipped"),
        "run2_summary": f_summary2,
        "sample": [{"id": i["id"], "type": i["type"], "title": i["title"][:80]} for i in f_run1[:3]],
    }
    all_ok &= bool(f_ok)

    # ------------------------------------------------------------------ #
    # G. CFR title + include/exclude keywords + delaySignalsOnly
    # ------------------------------------------------------------------ #
    g_dir = prepare_scenario(
        "scenario_g_cfr_keywords",
        {
            "cfrTitles": ["21"],
            "keywords": ["drug"],
            "excludeKeywords": ["food"],
            "lookbackHours": 720,
            "maxItems": 100,
            "trackChanges": False,
        },
    )
    rc, log, elapsed = run_actor(g_dir)
    g_items = read_items(g_dir)
    g_summary = read_kv(g_dir, "SUMMARY") or {}
    g_problems = validate_records(g_items)
    g_ok = (
        rc == 0
        and len(g_items) > 0
        and all(any(ref.startswith("21 CFR") for ref in i["cfr_references"]) for i in g_items)
        and all("drug" in search_blob(i) for i in g_items)
        and all("food" not in search_blob(i) for i in g_items)
        and all(i["matched_term"] == "drug" for i in g_items)
        and (g_summary.get("filtered") or 0) > 0
        and check_accounting(g_summary)
        and not g_problems
    )
    report["scenarios"]["G_cfr_keywords"] = {
        "pass": bool(g_ok),
        "exit_code": rc,
        "elapsed_secs": round(elapsed, 1),
        "items_after_filters": len(g_items),
        "raw_fetched": g_summary.get("raw_fetched"),
        "filtered_out": g_summary.get("filtered"),
        "sample": [
            {"id": i["id"], "cfr_references": i["cfr_references"], "matched_term": i["matched_term"], "title": i["title"][:90]}
            for i in g_items[:3]
        ],
        "summary": g_summary,
        "schema_problems": g_problems[:5],
    }
    all_ok &= bool(g_ok)

    # ------------------------------------------------------------------ #
    # H. significantOnly (E.O. 12866 significant rules)
    # ------------------------------------------------------------------ #
    h_dir = prepare_scenario(
        "scenario_h_significant",
        {
            "significantOnly": True,
            "documentTypes": ["RULE"],
            "lookbackHours": 1440,
            "maxItems": 5,
            "trackChanges": False,
        },
    )
    rc, log, elapsed = run_actor(h_dir)
    h_items = read_items(h_dir)
    h_summary = read_kv(h_dir, "SUMMARY") or {}
    h_problems = validate_records(h_items)
    h_ok = (
        rc == 0
        and len(h_items) == 5
        and all(i["significant"] is True for i in h_items)
        and all(i["type"] == "Rule" for i in h_items)
        and check_accounting(h_summary)
        and not h_problems
    )
    report["scenarios"]["H_significant_only"] = {
        "pass": bool(h_ok),
        "exit_code": rc,
        "elapsed_secs": round(elapsed, 1),
        "items": len(h_items),
        "sample": [
            {"id": i["id"], "significant": i["significant"], "effective_on": i["effective_on"], "title": i["title"][:90]}
            for i in h_items[:3]
        ],
        "summary": h_summary,
        "schema_problems": h_problems[:5],
    }
    all_ok &= bool(h_ok)

    # ------------------------------------------------------------------ #
    # I. Explicit since/until window
    # ------------------------------------------------------------------ #
    i_dir = prepare_scenario(
        "scenario_i_explicit_window",
        {
            "since": "2026-12-01",
            "until": "2026-12-05",
            "maxItems": 10,
            "trackChanges": False,
        },
    )
    rc, log, elapsed = run_actor(i_dir)
    i_items = read_items(i_dir)
    i_summary = read_kv(i_dir, "SUMMARY") or {}
    i_problems = validate_records(i_items)
    i_ok = (
        rc == 0
        and len(i_items) == 10
        and all("2026-12-01" <= i["publication_date"] <= "2026-12-05" for i in i_items)
        and i_summary.get("since") == "2026-12-01"
        and i_summary.get("until") == "2026-12-05"
        and check_accounting(i_summary)
        and not i_problems
    )
    report["scenarios"]["I_explicit_window"] = {
        "pass": bool(i_ok),
        "exit_code": rc,
        "elapsed_secs": round(elapsed, 1),
        "items": len(i_items),
        "sample": [
            {"id": i["id"], "publication_date": i["publication_date"], "type": i["type"], "title": i["title"][:90]}
            for i in i_items[:3]
        ],
        "summary": i_summary,
        "schema_problems": i_problems[:5],
    }
    all_ok &= bool(i_ok)

    # ------------------------------------------------------------------ #
    # J. 429/5xx exponential backoff + Retry-After (mocked HTTP transport)
    # ------------------------------------------------------------------ #
    j_code = r'''
import asyncio, sys, time
sys.path.insert(0, '.')
import httpx
import src.main as m

calls = {"n": 0}
def handler(request):
    calls["n"] += 1
    if calls["n"] == 1:
        return httpx.Response(503, text="service unavailable")
    if calls["n"] == 2:
        return httpx.Response(429, headers={"Retry-After": "1"}, text="slow down")
    return httpx.Response(200, json={"count": 0, "results": []})

async def run():
    t0 = time.time()
    c = m.HttpClient(0.0)
    await c._client.aclose()
    c._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    data = await c.get_json(m.FR_API, [("conditions[publication_date][gte]", "2026-12-01")])
    elapsed = time.time() - t0
    await c.aclose()
    print("RESULT", data, "REQUESTS", c.requests, "ERRORS", c.errors, "CALLS", calls["n"], "ELAPSED %.2f" % elapsed)

asyncio.run(run())
'''
    j_proc = subprocess.run(
        [sys.executable, "-c", j_code],
        cwd=str(ACTOR_DIR),
        capture_output=True,
        text=True,
        timeout=120,
    )
    j_out = (j_proc.stdout or "").strip()
    j_vals: dict[str, str] = {}
    parts = j_out.split()
    for k in range(0, len(parts) - 1):
        if parts[k] in ("REQUESTS", "ERRORS", "CALLS", "ELAPSED"):
            j_vals[parts[k]] = parts[k + 1]
    j_elapsed = float(j_vals.get("ELAPSED", "0") or 0)
    j_ok = (
        j_proc.returncode == 0
        and "RESULT {'count': 0, 'results': []}" in j_out
        and j_vals.get("REQUESTS") == "3"
        and j_vals.get("ERRORS") == "2"
        and j_vals.get("CALLS") == "3"
        and j_elapsed >= 2.0
    )
    report["scenarios"]["J_backoff_429_5xx"] = {
        "pass": bool(j_ok),
        "exit_code": j_proc.returncode,
        "output": j_out,
        "elapsed_secs": round(j_elapsed, 2),
        "note": "Mocked 503 (1.5s backoff) -> 429 Retry-After:1 -> 200: the client must retry and succeed.",
    }
    all_ok &= bool(j_ok)

    # ------------------------------------------------------------------ #
    # K. Spec failure isolation: one failing query must not stop the run
    # ------------------------------------------------------------------ #
    k_dir = prepare_scenario(
        "scenario_k_spec_failure",
        {
            "terms": ["artificial intelligence"],
            "lookbackHours": 720,
            "maxItems": 5,
            "trackChanges": False,
        },
    )
    k_code = (
        "import asyncio, sys\n"
        "sys.path.insert(0, '.')\n"
        "import src.main as m\n"
        "async def boom(*args, **kwargs):\n"
        "    raise RuntimeError('simulated Federal Register API outage')\n"
        "m.harvest_spec = boom\n"
        "asyncio.run(m.main())\n"
    )
    k_env = dict(os.environ)
    k_env["APIFY_LOCAL_STORAGE_DIR"] = str(k_dir)
    k_env["APIFY_LOG_LEVEL"] = "WARNING"
    k_proc = subprocess.run(
        [sys.executable, "-c", k_code],
        cwd=str(ACTOR_DIR),
        env=k_env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    k_items = read_items(k_dir)
    k_summary = read_kv(k_dir, "SUMMARY") or {}
    k_ok = (
        k_proc.returncode == 0
        and k_summary.get("specs_failed") == 1
        and k_summary.get("specs_ok") == 0
        and k_summary.get("emitted") == 0
        and len(k_items) == 0
    )
    report["scenarios"]["K_spec_failure_isolation"] = {
        "pass": bool(k_ok),
        "exit_code": k_proc.returncode,
        "items": len(k_items),
        "summary": k_summary,
        "log_tail": (k_proc.stdout or "").strip().splitlines()[-3:] + (k_proc.stderr or "").strip().splitlines()[-2:],
    }
    all_ok &= bool(k_ok)

    report["all_passed"] = bool(all_ok)
    (RESULTS_DIR / "test_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
    (RESULTS_DIR / "last_run_stdout.txt").write_text(log)

    # Sample output: real normalized records
    sample_pool = []
    for pool in (c_changed[:2], d_delay[:2], a_items[:3], b_items[:2], g_items[:2], h_items[:2]):
        sample_pool.extend(pool)
    seen_ids: set[str] = set()
    deduped: list[dict] = []
    for it in sample_pool:
        if it["id"] in seen_ids:
            continue
        seen_ids.add(it["id"])
        deduped.append(it)
    (RESULTS_DIR / "sample_output.json").write_text(json.dumps(deduped[:12], ensure_ascii=False, indent=2))

    print(json.dumps(report["scenarios"], ensure_ascii=False, indent=2))
    print("ALL PASSED:", all_ok)
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
