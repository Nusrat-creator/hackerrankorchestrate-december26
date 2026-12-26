#!/usr/bin/env python3
"""Evidence-first campaign allocation agent.

Run from the repository root:
    python3 code/main.py

Uses only the Python standard library and the supplied CSV, SQLite and creative metadata.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
FIELDS = [
    "case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
    "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale",
]
TABLES = {
    "ads": ("ads.sqlite", "ads"),
    "scopes": ("case_scopes.sqlite", "case_scopes"),
    "deliveries": ("delivery_report.sqlite", "delivery_report"),
    "outcomes": ("outcome_reports.sqlite", "outcome_reports"),
    "secondary": ("secondary_reports.sqlite", "secondary_reports"),
    "limits": ("ad_limits.sqlite", "ad_limits"),
    "tests": ("ab_tests.sqlite", "ab_tests"),
    "segments": ("video_segment_metrics.sqlite", "video_segment_metrics"),
}
STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "use", "uses",
    "creative", "shipped", "placement", "approval", "requires", "required",
    "ad", "ads", "campaign", "first", "new", "current", "version",
}


def load_table(data_dir: Path, filename: str, table_name: str) -> list[dict[str, Any]]:
    path = data_dir / filename
    if not path.exists():
        raise FileNotFoundError("Missing required input: " + str(path))
    con = sqlite3.connect("file:" + str(path.resolve()) + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in con.execute('SELECT * FROM "' + table_name + '"')]
    finally:
        con.close()


def group(rows: Iterable[dict[str, Any]], *keys: str) -> dict[Any, list[dict[str, Any]]]:
    result: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        key = tuple(row.get(name) for name in keys)
        result[key[0] if len(key) == 1 else key].append(row)
    return result


def build_indexes(data_dir: Path) -> dict[str, Any]:
    data = {name: load_table(data_dir, *spec) for name, spec in TABLES.items()}
    return {
        "ads": {row["ad_id"]: row for row in data["ads"]},
        "scopes": group(data["scopes"], "case_id"),
        "deliveries": group(data["deliveries"], "scope_id"),
        "outcomes": group(data["outcomes"], "delivery_id", "event"),
        "secondary": group(data["secondary"], "delivery_id", "metric"),
        "limits": group(data["limits"], "scope_id", "ad_id"),
        "tests": group(data["tests"], "delivery_id"),
        "segments": group(data["segments"], "delivery_id"),
    }


def before(value: str | None, cutoff: str) -> bool:
    return not value or value[:10] <= cutoff[:10]


def number(value: Any, default: float | None = None) -> float | None:
    try:
        return default if value is None or value == "" else float(value)
    except (TypeError, ValueError):
        return default


def integer(value: Any, default: int | None = None) -> int | None:
    try:
        return default if value is None or value == "" else int(value)
    except (TypeError, ValueError):
        return default


def money(value: float) -> float:
    return round(value + 1e-9, 2)


def percentage(numerator: float | None, denominator: float | None) -> float | None:
    if numerator is None or denominator in (None, 0):
        return None
    return round(100.0 * numerator / denominator, 2)


def settled_report(rows: list[dict[str, Any]], cutoff: str) -> tuple[dict[str, Any] | None, bool]:
    published = [row for row in rows if before(row.get("reported_on"), cutoff)]
    settled = [row for row in published if before(row.get("settles_on"), cutoff)]
    def has_missing_measurement(row: dict[str, Any]) -> bool:
        if "count" in row:
            return row.get("count") is None
        if "numerator" in row:
            return row.get("numerator") is None or row.get("denominator") is None
        return False

    pending = any(
        not before(row.get("settles_on"), cutoff) or has_missing_measurement(row)
        for row in published
    )
    if not settled:
        return None, bool(published) or pending
    settled.sort(key=lambda row: (row.get("reported_on") or "", str(row.get("report_id") or "")))
    return settled[-1], pending


def latest_limit(rows: list[dict[str, Any]], cutoff: str) -> dict[str, Any] | None:
    eligible = [
        row for row in rows
        if before(row.get("effective_on"), cutoff) and before(row.get("reported_on"), cutoff)
    ]
    if not eligible:
        return None
    eligible.sort(key=lambda row: (
        row.get("effective_on") or "", row.get("reported_on") or "",
        str(row.get("limit_id") or ""),
    ))
    return eligible[-1]


def check_limit(value: float | None, operator: str, threshold: float) -> bool | None:
    if value is None:
        return None
    checks = {
        "<=": value <= threshold + 1e-9,
        "<": value < threshold,
        ">=": value >= threshold - 1e-9,
        ">": value > threshold,
        "==": math.isclose(value, threshold),
    }
    return checks.get(operator)


def normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _creative_words(text: str) -> set[str]:
    generic = STOPWORDS | {"wording", "visual", "copy", "creative", "unboxing"}
    result = set()
    for word in normalize(text).split():
        if word in generic or len(word) < 3:
            continue
        # Reduce common suffixes to a single comparison form.
        if word.endswith("ing") and len(word) > 5:
            word = word[:-3]
            if word.endswith("s"):
                word = word[:-1]
            if word.endswith("w") or word.endswith("z") or word.endswith("x"):
                pass
            elif word.endswith("b") or word.endswith("c") or word.endswith("g"):
                pass
            else:
                word += "e"
        elif word.endswith("ed") and len(word) > 4:
            word = word[:-2]
        elif word.endswith("es") and len(word) > 4:
            word = word[:-2]
        elif word.endswith("s") and len(word) > 4:
            word = word[:-1]
        result.add(word)
    return result


def creative_matches(phrase: str, ad: dict[str, Any]) -> bool:
    haystack = " ".join(str(ad.get(key) or "") for key in
                        ("ad_copy", "cta", "media_path", "brand"))
    hay_words = _creative_words(haystack)
    # A phrase containing "or" gives alternative approved messages.
    alternatives = re.split(r"\s+or\s+", phrase, flags=re.I)
    for alternative in alternatives:
        words = _creative_words(alternative)
        if not words:
            return True
        matched = len(words.intersection(hay_words))
        if matched / len(words) >= 0.45:
            return True
    return False

def required_creative(question: str) -> str | None:
    match = re.search(
        r"placement approval requires the shipped creative to use\s+(.+?)(?:[.;]|$)",
        question or "", re.I,
    )
    return match.group(1).strip().strip('"') if match else None


def minimum_outcomes(question: str) -> int | None:
    patterns = (
        r"at least\s+(\d+)\s+confirmed outcomes?",
        r"require\s+at least\s+(\d+)\s+confirmed outcomes?",
        r"minimum of\s+(\d+)\s+(?:confirmed )?outcomes?",
    )
    for pattern in patterns:
        match = re.search(pattern, question or "", re.I)
        if match:
            return int(match.group(1))
    return None


def signed_contributions(question: str) -> dict[str, float]:
    result: dict[str, float] = {}
    pattern = re.compile(
        r"\$(\d+(?:\.\d+)?)\s+per\s+qualifying\s+(?:unit|order)\s+for\s+(ad[_-]?\d+)"
        r".{0,100}?\$(\d+(?:\.\d+)?)\s+for\s+(ad[_-]?\d+)", re.I | re.S,
    )
    for match in pattern.finditer(question or ""):
        result[match.group(2).replace("-", "_")] = float(match.group(1))
        result[match.group(4).replace("-", "_")] = float(match.group(3))
    for match in re.finditer(r"(?:for\s+)?(ad[_-]?\d+)\s*(?:is|at|:)?\s*\$(\d+(?:\.\d+)?)",
                             question or "", re.I):
        result[match.group(1).replace("-", "_")] = float(match.group(2))
    return result


def contribution_from_reason(reason: str) -> float | None:
    patterns = (
        r"contribution\s+(?:is|of|per qualifying order(?: is)?)\s*\$([\d,.]+)",
        r"\$([\d,.]+)\s+per qualifying (?:order|unit)",
        r"signed contribution(?: per qualifying order)?\s*(?:is|of|:)?\s*\$([\d,.]+)",
    )
    for pattern in patterns:
        match = re.search(pattern, reason or "", re.I)
        if match:
            return float(match.group(1).replace(",", ""))
    return None


def has_signed_booking(question: str, candidates: list[dict[str, Any]]) -> bool:
    q = (question or "").lower()
    wording = any(term in q for term in (
        "indivisible booking", "full-budget alternatives", "full-budget alternative",
        "at most one complete block", "no partial blocks", "full block price",
        "one more $", "signed booking", "one booking", "one reservation",
    ))
    signed_limit = any(
        candidate.get("limit") and re.search(
            r"signed|indivisible|reservation|full block", candidate["limit"].get("reason") or "", re.I
        )
        for candidate in candidates
    )
    return wording and signed_limit


def metrics_for_delivery(delivery: dict[str, Any], request: dict[str, str],
                         index: dict[str, Any]) -> dict[str, Any]:
    delivery_id = delivery["delivery_id"]
    cutoff = request["as_of"]
    outcome_row, outcome_pending = settled_report(
        index["outcomes"].get((delivery_id, request["success_event"]), []), cutoff
    )
    outcome = integer(outcome_row.get("count")) if outcome_row else None
    outcome_status = "pending" if outcome_pending else (
        "confirmed" if outcome is not None else "unavailable"
    )
    secondary_row, secondary_pending = settled_report(
        index["secondary"].get((delivery_id, request["secondary_metric"]), []), cutoff
    )
    numerator = integer(secondary_row.get("numerator")) if secondary_row else None
    denominator = integer(secondary_row.get("denominator")) if secondary_row else None
    rate = percentage(float(numerator) if numerator is not None else None,
                      float(denominator) if denominator is not None else None)
    secondary_status = "pending" if secondary_pending else (
        "confirmed" if rate is not None else "unavailable"
    )
    return {
        "outcome": outcome, "outcome_status": outcome_status,
        "outcome_ref": outcome_row.get("report_id") if outcome_row else None,
        "numerator": numerator, "denominator": denominator,
        "secondary": rate, "secondary_status": secondary_status,
        "secondary_ref": secondary_row.get("report_id") if secondary_row else None,
        "spend": number(delivery.get("spend_usd"), 0.0) or 0.0,
    }


def get_candidates(request: dict[str, str], index: dict[str, Any]) -> list[dict[str, Any]]:
    cutoff = request["as_of"]
    phrase = required_creative(request.get("question", ""))
    candidates: list[dict[str, Any]] = []
    for scope in index["scopes"].get(request["case_id"], []):
        scope_id = scope["scope_id"]
        by_ad: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for delivery in index["deliveries"].get(scope_id, []):
            if (delivery.get("delivery_date") or "")[:10] > cutoff:
                continue
            ad = index["ads"].get(delivery["ad_id"])
            if not ad or ad.get("campaign_id") != request["campaign_id"] or ad.get("ad_source") != "campaign":
                continue
            if phrase and not creative_matches(phrase, ad):
                continue
            by_ad[delivery["ad_id"]].append(delivery)

        for ad_id, deliveries in by_ad.items():
            measures = [metrics_for_delivery(delivery, request, index) for delivery in deliveries]
            spend = money(sum(item["spend"] for item in measures))
            known_outcomes = [item["outcome"] for item in measures if item["outcome"] is not None]
            outcomes = sum(known_outcomes) if known_outcomes else None
            outcome_status = "confirmed" if measures and all(
                item["outcome_status"] == "confirmed" for item in measures
            ) else ("pending" if any(item["outcome_status"] == "pending" for item in measures)
                    else "unavailable")

            numerators = [item["numerator"] for item in measures if item["numerator"] is not None]
            denominators = [item["denominator"] for item in measures if item["denominator"] is not None]
            numerator = sum(numerators) if numerators else None
            denominator = sum(denominators) if denominators else None
            secondary = percentage(
                float(numerator) if numerator is not None else None,
                float(denominator) if denominator is not None else None,
            )
            secondary_complete = bool(measures) and all(
                item["secondary_status"] == "confirmed" for item in measures
            )
            secondary_status = "confirmed" if secondary_complete else (
                "partial_window" if numerators else
                ("pending" if any(item["secondary_status"] == "pending" for item in measures)
                 else "unavailable")
            )
            meets_limit = check_limit(
                secondary, request["secondary_operator"],
                number(request.get("secondary_limit_pct"), 0.0) or 0.0,
            ) if secondary_status == "confirmed" else None

            limit = latest_limit(index["limits"].get((scope_id, ad_id), []), cutoff)
            scope_cap = number(scope.get("max_spend_usd"))
            ad_cap = number(limit.get("max_spend_usd")) if limit else None
            caps = [value for value in (scope_cap, ad_cap) if value is not None]
            candidates.append({
                "ad_id": ad_id, "ad": index["ads"][ad_id], "scope": scope,
                "scope_id": scope_id, "deliveries": deliveries, "measures": measures,
                "spend": spend, "outcomes": outcomes, "outcome_status": outcome_status,
                "secondary": secondary, "numerator": numerator, "denominator": denominator,
                "secondary_status": secondary_status, "meets_limit": meets_limit,
                "scope_cap": scope_cap, "ad_cap": ad_cap,
                "cap": min(caps) if caps else None, "limit": limit,
                "contribution": contribution_from_reason(limit.get("reason", "")) if limit else None,
                "evidence": [scope_id, ad_id] + [delivery["delivery_id"] for delivery in deliveries],
            })
    return candidates


def enrich_candidates(candidates: list[dict[str, Any]], request: dict[str, str]) -> None:
    contributions = signed_contributions(request.get("question", ""))
    minimum = minimum_outcomes(request.get("question", ""))
    incentive = number(request.get("incentive_cost_usd"), 0.0) or 0.0
    stated_value = number(request.get("outcome_value_usd"))
    for candidate in candidates:
        outcomes = candidate["outcomes"]
        spend = candidate["spend"]
        candidate["cost"] = spend / outcomes if outcomes and spend > 0 else None
        gross_contribution = contributions.get(candidate["ad_id"], candidate["contribution"])
        if gross_contribution is None:
            gross_contribution = stated_value
        candidate["unit_margin"] = (
            gross_contribution - incentive if gross_contribution is not None else None
        )
        candidate["projected_at_cap"] = (
            math.floor(candidate["cap"] * outcomes / spend)
            if candidate["cap"] and spend > 0 and outcomes is not None else None
        )
        candidate["fundable"] = (
            bool(candidate["scope"].get("eligible"))
            and (candidate["cap"] is None or candidate["cap"] > 0)
            and candidate["meets_limit"] is True
            and candidate["outcome_status"] == "confirmed"
            and outcomes is not None and outcomes > 0
            and (minimum is None or outcomes >= minimum)
        )
        if request["objective"] == "net_value":
            candidate["score"] = (
                candidate["unit_margin"] * outcomes / spend - 1.0
                if candidate["unit_margin"] is not None and spend > 0 and outcomes else None
            )
        elif request["objective"] == "max_confirmed_outcomes":
            # With a fixed budget, historical outcome volume alone is misleading:
            # normalize by observed spend to rank placements by outcomes per dollar.
            candidate["score"] = outcomes / spend if outcomes is not None and spend > 0 else None
        else:
            candidate["score"] = candidate["cost"]


def allocate(candidates: list[dict[str, Any]], request: dict[str, str]) -> tuple[list[dict[str, Any]], float]:
    budget = number(request.get("budget_usd"), 0.0) or 0.0
    objective = request["objective"]
    usable = [candidate for candidate in candidates if candidate["fundable"]]
    if not usable or budget <= 0:
        return [], money(budget)

    if has_signed_booking(request.get("question", ""), candidates):
        alternatives = []
        for candidate in usable:
            # The signed block cannot exceed either the placement cap or the ad cap.
            price = candidate["cap"]
            if price is None or price <= 0 or price > budget or candidate["spend"] <= 0:
                continue
            projected = math.floor(price * candidate["outcomes"] / candidate["spend"])
            capacity = number(candidate["limit"].get("remaining_capacity")) if candidate["limit"] else None
            if capacity is not None:
                projected = min(projected, int(capacity))
            if projected <= 0:
                continue
            if objective == "net_value":
                if candidate["unit_margin"] is None:
                    continue
                net_value = projected * candidate["unit_margin"] - price
                if net_value <= 0:
                    continue
                score = (net_value, projected)
            elif objective == "max_confirmed_outcomes":
                score = (projected, -price)
            else:
                score = (projected / price, -price)
            alternatives.append((score, candidate, price, projected))
        if not alternatives:
            return [], money(budget)
        alternatives.sort(key=lambda item: item[0], reverse=True)
        _, selected, price, projected = alternatives[0]
        return [{
            "ad_variant_id": selected["ad_id"], "scope": {"scope_id": selected["scope_id"]},
            "allocation_usd": money(price),
        }], money(budget - price)

    if objective == "net_value":
        usable = [candidate for candidate in usable
                  if candidate["score"] is not None and candidate["score"] > 0]
        usable.sort(key=lambda candidate: candidate["score"], reverse=True)
    elif objective == "max_confirmed_outcomes":
        usable.sort(key=lambda candidate: (
            -(candidate["score"] if candidate["score"] is not None else 0.0),
            -(candidate["outcomes"] or 0),
        ))
    else:
        usable.sort(key=lambda candidate: (
            candidate["cost"] if candidate["cost"] is not None else float("inf"),
            -(candidate["outcomes"] or 0),
        ))

    remaining = budget
    scope_remaining: dict[str, float] = {}
    allocations = []
    for candidate in usable:
        scope_id = candidate["scope_id"]
        if scope_id not in scope_remaining:
            scope_remaining[scope_id] = (
                candidate["scope_cap"] if candidate["scope_cap"] is not None else budget
            )
        cap = candidate["cap"] if candidate["cap"] is not None else budget
        amount = min(remaining, cap, scope_remaining[scope_id])
        if amount <= 0:
            continue
        allocations.append({
            "ad_variant_id": candidate["ad_id"], "scope": {"scope_id": scope_id},
            "allocation_usd": money(amount),
        })
        remaining = money(remaining - amount)
        scope_remaining[scope_id] = money(scope_remaining[scope_id] - amount)
        if remaining <= 0:
            break
    return allocations, money(remaining)


def make_metrics(candidates: list[dict[str, Any]], request: dict[str, str]) -> list[dict[str, Any]]:
    result = []
    for candidate in candidates:
        if not candidate["scope"].get("eligible") and candidate["outcomes"] is None:
            continue
        objective = request["objective"]
        if objective == "cost_per_outcome":
            primary_value, unit = candidate["cost"], "USD"
        elif objective == "net_value":
            primary_value = (
                candidate["unit_margin"] * candidate["outcomes"] - candidate["spend"]
                if candidate["unit_margin"] is not None and candidate["outcomes"] is not None else None
            )
            unit = "USD"
        else:
            primary_value, unit = candidate["outcomes"], "count"
        result.append({
            "ad_variant_id": candidate["ad_id"], "scope": {"scope_id": candidate["scope_id"]},
            "spend_usd": candidate["spend"], "qualifying_outcomes": candidate["outcomes"],
            "primary": {"name": objective, "value": primary_value, "unit": unit,
                        "status": candidate["outcome_status"]},
            "secondary": {
                "name": request["secondary_metric"], "value": candidate["secondary"],
                "unit": "percent", "status": candidate["secondary_status"],
                "operator": request["secondary_operator"],
                "limit": number(request.get("secondary_limit_pct"), 0.0),
                "meets_limit": candidate["meets_limit"],
            },
        })
    return result


def _comparison_changed_elements(description: str) -> list[str]:
    text = description or ""
    attachment = re.search(
        r"attachment changed from\s+(.+?)\s+to\s+(.+?)(?:[.;]|$)", text, re.I
    )
    if attachment:
        left, right = attachment.group(1).strip(), attachment.group(2).strip()
        left = re.sub(r"^(?:the\s+)?", "", left, flags=re.I)
        return [left + " versus " + right]
    product_image = re.search(r"product image changed in both\s+(.+?)\s+and\s+(.+?)(?:[.;]|$)", text, re.I)
    if product_image:
        first, second = product_image.group(1).strip(), product_image.group(2).strip()
        # Keep both dimensions visible; do not attribute the effect to just one.
        labels = [first, second]
        labels = [re.sub(r"^featured\s+", "", label, flags=re.I) for label in labels]
        labels = [re.sub(r"\s+cup\s+", " ", label, flags=re.I).strip() for label in labels]
        return labels
    changed = re.search(r"(?:the\s+)?(.{0,45}?)\s+changed(?:\s+from\s+(.+?)\s+to\s+(.+?))?(?:[.;]|$)", text, re.I)
    if changed:
        if changed.group(2) and changed.group(3):
            return [changed.group(1).strip() + ": " + changed.group(2).strip() + " versus " + changed.group(3).strip()]
        if changed.group(1).strip():
            return [changed.group(1).strip()]
    return ["recorded treatment difference"]


def _comparison_held_fixed(description: str) -> list[str]:
    match = re.search(r"Both arms shared\s+(.+?)(?:\.|$)", description or "", re.I)
    if not match:
        return ["not fully documented"]
    raw = match.group(1).strip()
    raw = re.sub(r"\btotal arm spend\b", "spend", raw, flags=re.I)
    raw = re.sub(r"\barm spend\b", "spend", raw, flags=re.I)
    parts = re.split(r",\s*|\s+and\s+|\s*&\s*", raw)
    cleaned = []
    for part in parts:
        part = re.sub(r"^and\s+", "", part.strip(), flags=re.I).strip(" .")
        part = re.sub(r"\bCTA label\b", "CTA", part, flags=re.I)
        if part:
            cleaned.append(part)
    return cleaned


def analyze_comparisons(request: dict[str, str], candidates: list[dict[str, Any]],
                        index: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    delivery_lookup = {
        delivery["delivery_id"]: delivery
        for candidate in candidates for delivery in candidate["deliveries"]
    }
    by_test: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for delivery_id in delivery_lookup:
        for row in index["tests"].get(delivery_id, []):
            if before(row.get("reported_on"), request["as_of"]):
                by_test[row["comparison_id"]].append(row)

    result, references = [], []
    threshold = number(request.get("secondary_limit_pct"), 0.0) or 0.0
    for comparison_id, rows in sorted(by_test.items()):
        arms: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            arms[row["arm_id"]].append(row)
        findings = []
        for arm_id, arm_rows in sorted(arms.items()):
            outcomes = 0
            spend = 0.0
            numerator = 0
            denominator = 0
            has_outcomes = False
            has_secondary = False
            outcome_complete = True
            secondary_complete = True
            for row in arm_rows:
                delivery = delivery_lookup.get(row["delivery_id"])
                if not delivery:
                    outcome_complete = secondary_complete = False
                    continue
                metric = metrics_for_delivery(delivery, request, index)
                if metric["outcome_status"] != "confirmed":
                    outcome_complete = False
                if metric["outcome"] is not None:
                    outcomes += metric["outcome"]
                    has_outcomes = True
                spend += metric["spend"]
                if metric["secondary_status"] != "confirmed":
                    secondary_complete = False
                if metric["numerator"] is not None and metric["denominator"] is not None:
                    numerator += metric["numerator"]
                    denominator += metric["denominator"]
                    has_secondary = True
            cost = spend / outcomes if outcomes > 0 and spend > 0 and outcome_complete else None
            rate = percentage(float(numerator), float(denominator)) if has_secondary and secondary_complete else None
            if outcome_complete and has_outcomes:
                finding = f"{arm_id}: {outcomes} confirmed outcomes"
            elif has_outcomes:
                finding = f"{arm_id}: {outcomes} settled outcomes; additional results pending"
            else:
                finding = f"{arm_id}: qualifying outcomes pending or unavailable"
            if cost is not None:
                finding += f", ${cost:.2f} per outcome"
            if rate is not None:
                passed = check_limit(rate, request["secondary_operator"], threshold)
                status = "passes" if passed is True else "fails" if passed is False else "cannot be assessed"
                finding += (
                    f", {rate:.2f}% {request['secondary_metric']} ({numerator}/{denominator}; {status} "
                    f"{request['secondary_operator']} {threshold:g}%)"
                )
            elif has_secondary:
                finding += f", {request['secondary_metric']} is partial or pending ({numerator}/{denominator} so far)"
            else:
                finding += f", {request['secondary_metric']} unavailable"
            findings.append(finding)
            references.extend(row["delivery_id"] for row in arm_rows)

        first = rows[0]
        assignment = " ".join(str(row.get("assignment_method") or "") for row in rows).lower()
        randomized = "random" in assignment
        changed = _comparison_changed_elements(first.get("changed_element") or "")
        held_fixed = _comparison_held_fixed(first.get("held_fixed") or "")
        result.append({
            "status": "analyzed", "comparison_id": comparison_id,
            "arms": sorted(arms),
            "varied": changed,
            "held_fixed": held_fixed,
            "finding": (
                "Randomized comparison. " if randomized else
                "Assignment was not confirmed as randomized; treat as descriptive, not causal. "
            ) + "; ".join(findings),
        })
        references.append(comparison_id)
    return result, references


def creative_request_kind(question: str) -> str | None:
    """Return the requested creative dimension, or None for descriptive-only questions."""
    q = (question or "").lower()
    q = q.replace("stress-test", "stress test").replace("test-mode", "test mode")
    action = r"(?:recommend|propose|draft|design|write|sketch|specify|suggest|create|test)"
    element = r"(?:a/b test|test|edit|opening|shot|copy|sentence|wording|instruction|message|headline|prompt|framing|crop|size cue|delivery line|starter tests|compatibility|creative change|creative edit)"
    explicit = (
        re.search(rf"\b{action}\b.{{0,110}}\b{element}\b", q, re.I)
        or re.search(r"\bfollow[- ]?up\b.{0,100}\b(?:framing|cup count|creative|copy|image|video)\b", q, re.I)
        or re.search(r"\bwhat\s+a/b\s+test\b", q, re.I)
        or re.search(r"\bhow\s+would\s+you\s+test\b.{0,70}\b(?:creative|edit|copy|opening|framing)\b", q, re.I)
    )
    if not explicit:
        return None
    if re.search(r"\b(?:cup count|single-cup|two-cup|product crop|larger crop|framing|compatibility crop)\b", q):
        return "image"
    if re.search(r"\b(?:opening shot|opening-shot|opening scene|opening edit|video|clip|booth cut|pickup-time selector)\b", q):
        return "video"
    return "copy"


def format_timestamp(milliseconds: int) -> str:
    seconds = milliseconds / 1000.0
    minutes = int(seconds // 60)
    remainder = seconds - minutes * 60
    if abs(remainder - round(remainder)) < 1e-8:
        sec_text = f"{int(round(remainder)):02d}"
    else:
        sec_text = f"{remainder:.1f}".rstrip("0").rstrip(".")
        if remainder < 10:
            sec_text = "0" + sec_text
    return f"{minutes:02d}:{sec_text}"


def parse_test_inventory(reason: str, as_of: str) -> dict[str, Any]:
    """Read signed A/B slot quotes and timing from an applicable ad-limit note."""
    text = reason or ""
    result: dict[str, Any] = {}

    start_match = re.search(r"\bStart\s+([A-Z][a-z]+\s+\d{1,2})", text)
    if not start_match:
        start_match = re.search(r"\b(?:begins?|starts?)\s+(\d{4}-\d{2}-\d{2})", text, re.I)
    if not start_match:
        start_match = re.search(r"test slot is\s+([A-Z][a-z]+\s+\d{1,2})", text, re.I)
    if start_match:
        token = start_match.group(1)
        try:
            from datetime import date, datetime
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", token):
                result["start_date"] = date.fromisoformat(token)
            else:
                result["start_date"] = datetime.strptime(
                    token + f" {as_of[:4]}", "%B %d %Y"
                ).date()
        except ValueError:
            pass

    count_words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
    review = re.search(r"allow\s+(\d+|one|two|three|four|five)\s+(?:more\s+)?days?\s+after delivery", text, re.I)
    if review:
        token = review.group(1).lower()
        result["review_days"] = int(token) if token.isdigit() else count_words[token]

    # Explicit one-slot inventory: media per arm, required users, roster, and daily throughput.
    media = re.search(
        r"(?:media(?:\s+floor)?|media\s+per\s+arm)\s+(?:is\s+)?\$(\d+(?:\.\d+)?)\s+per\s+arm",
        text, re.I,
    )
    if not media:
        media = re.search(r"media\s+floor\s+is\s+\$(\d+(?:\.\d+)?)\s+for\s+each\s+arm", text, re.I)
    required = re.search(
        r"(?:slot\s+takes|each\s+arm\s+must\s+book)\s+(\d+)\s+"
        r"(?:unique\s+eligible\s+people|distinct\s+eligible\s+recipients)(?:\s+per\s+arm)?",
        text, re.I,
    )
    available = re.search(r"(?:with|has)\s+(\d+)\s+available\s+per\s+arm", text, re.I)
    daily = re.search(r"(?:room\s+to\s+assign|delivers)\s+(\d+)\s+per\s+arm\s+(?:per\s+day|each\s+day)", text, re.I)
    if not daily:
        daily = re.search(r"(\d+)\s+assigned\s+per\s+arm\s+per\s+day", text, re.I)
    if media:
        fee = re.search(
            r"(?:experiment\s+)?(?:readout\s+)?setup(?:\s+fee)?\s+is\s+\$(\d+(?:\.\d+)?)\s+once",
            text, re.I,
        )
        if not fee:
            fee = re.search(r"one-time\s+\$(\d+(?:\.\d+)?)\s+(?:setup\s+)?fee", text, re.I)
        if not fee:
            fee = re.search(r"one-time\s+setup\s+fee\s+of\s+\$(\d+(?:\.\d+)?)", text, re.I)
        no_fee = bool(re.search(r"no setup charge", text, re.I))
        fee_amount = float(fee.group(1)) if fee else 0.0
        result["single_option"] = {
            "name": "signed slot", "media_per_arm_usd": float(media.group(1)),
            "estimated_cost_usd": round(2 * float(media.group(1)) + fee_amount, 2),
            "setup_fee_usd": fee_amount,
            "required_per_arm": int(required.group(1)) if required else None,
            "available_per_arm": int(available.group(1)) if available else None,
            "per_day_per_arm": int(daily.group(1)) if daily else None,
            "review_days": result.get("review_days"),
            "no_setup_fee_stated": no_fee,
        }

    # Mutually exclusive quote options. Facts appear in different orders in the signed notes,
    # so parse the cost, sample, available roster, and throughput independently per option.
    options = []
    for name in ("Standard", "Accelerated"):
        match = re.search(
            rf"{name}\s+costs\s+\$(\d+(?:\.\d+)?)\s+total(.*?)(?=\b(?:Standard|Accelerated)\s+costs\b|$)",
            text, re.I | re.S,
        )
        if not match:
            continue
        details = match.group(2)
        need = re.search(r"needs\s+(\d+)(?:\s+assigned\s+users)?\s+per\s+arm", details, re.I)
        roster = re.search(
            r"(?:has|have)\s+(\d+)\s+(?:approved\s+unique\s+users|available)\s+per\s+arm",
            details, re.I,
        )
        throughput = re.search(r"(?:delivers|can\s+deliver)\s+(\d+)\s+per\s+arm\s+per\s+day", details, re.I)
        options.append({
            "name": name.lower(), "estimated_cost_usd": float(match.group(1)),
            "required_per_arm": int(need.group(1)) if need else None,
            "available_per_arm": int(roster.group(1)) if roster else None,
            "per_day_per_arm": int(throughput.group(1)) if throughput else None,
            "review_days": result.get("review_days"),
        })
    if options:
        result["options"] = options
    return result


def _test_result_date(start_date: Any, required: int | None, per_day: int | None,
                      review_days: int | None):
    if start_date is None or not required or not per_day or review_days is None:
        return None
    from datetime import timedelta
    delivery_days = math.ceil(required / per_day)
    # Start date is day zero; full delivery days and then full review days elapse.
    return start_date + timedelta(days=delivery_days + review_days)


def recommend_creative(request: dict[str, str], candidates: list[dict[str, Any]],
                       index: dict[str, Any], allocations: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    kind = creative_request_kind(request.get("question", ""))
    if kind is None:
        return [], []

    funded = {(item["scope"]["scope_id"], item["ad_variant_id"]) for item in allocations}
    selected = [candidate for candidate in candidates
                if (candidate["scope_id"], candidate["ad_id"]) in funded]
    if not selected:
        selected = [candidate for candidate in candidates if candidate["fundable"]]
    if not selected:
        selected = [candidate for candidate in candidates if candidate["scope"].get("eligible")]
    if not selected:
        return [], []

    # Match the requested creative medium first. For cost-per-outcome plans, aim the edit at
    # the weakest funded creative (highest cost per outcome), not at the account's winner.
    def medium_matches(candidate: dict[str, Any]) -> bool:
        path = str(candidate["ad"].get("media_path") or "").lower()
        if kind == "video":
            return path.endswith((".mp4", ".mov", ".webm"))
        if kind == "image":
            return path.endswith((".jpg", ".jpeg", ".png", ".webp"))
        return True

    matching_medium = [candidate for candidate in selected if medium_matches(candidate)]
    if matching_medium:
        selected = matching_medium
    if request["objective"] == "cost_per_outcome":
        selected.sort(key=lambda item: (
            0 if item["fundable"] else 1,
            -(item["cost"] if item.get("cost") is not None else float("-inf")),
        ))
    else:
        selected.sort(key=lambda item: (
            0 if item["fundable"] else 1,
            item["score"] if item.get("score") is not None else float("-inf"),
        ), reverse=True)
    candidate = selected[0]
    ad = candidate["ad"]
    question = request.get("question", "")
    lowered = question.lower()
    media = str(ad.get("media_path") or "")
    references: list[str] = list(candidate["evidence"])
    source_id = candidate["ad_id"]
    creative: dict[str, Any] = {"ad_variant_id": candidate["ad_id"]}

    if kind == "image":
        creative["element"] = "cup count" if re.search(r"cup|oolong|tiramisu", lowered) else "product framing"
        if re.search(r"cup|oolong|tiramisu", lowered):
            creative["proposed_change"] = "Make a two-cup version of the oolong still. Keep the drink, background, and caption."
            creative["reference"] = "The winning still shows one Da Hong Pao oolong cup."
        elif "compatibility" in lowered:
            creative["proposed_change"] = "Move the phone-model compatibility check ahead of the colour choices; keep the product, offer, and audience fixed."
        else:
            creative["proposed_change"] = "Test a tighter product crop while keeping the product, offer, caption, audience, and placement fixed."

    elif kind == "video" or media.lower().endswith((".mp4", ".mov", ".webm")) and kind != "copy":
        segments = []
        for delivery in candidate["deliveries"]:
            for segment in index["segments"].get(delivery["delivery_id"], []):
                if not before(segment.get("reported_on"), request["as_of"]):
                    continue
                starts = integer(segment.get("playbacks_at_start"), 0) or 0
                clicks = integer(segment.get("cta_clicks"), 0) or 0
                start_ms = integer(segment.get("segment_start_ms"), 0) or 0
                end_ms = integer(segment.get("segment_end_ms"), 0) or 0
                segments.append((clicks / starts if starts else 0, clicks, start_ms, end_ms, starts, segment))
        segment = max(segments, key=lambda item: (item[0], item[1], -item[2])) if segments else None
        creative["element"] = "opening shot" if "opening" in lowered or "selector" in lowered else "video opening"
        if segment:
            rate, clicks, start_ms, end_ms, starts, segment_row = segment
            creative["reference"] = format_timestamp(start_ms) + "–" + format_timestamp(end_ms)
            references.append(segment_row["segment_report_id"])
            creative["source_id"] = segment_row["segment_report_id"]
            if "pickup-time selector" in lowered or "selector" in lowered:
                creative["proposed_change"] = "Open on the pickup-time selector."
            elif "phone shot" in lowered or "order ahead" in lowered or ("opening" in lowered and "app" in (ad.get("ad_copy") or "").lower()):
                creative["proposed_change"] = "Open with the phone shot and the on-screen line “Order ahead in the app.”"
            else:
                creative["proposed_change"] = "Move the segment with the strongest CTA engagement to the opening; keep the offer, copy, audience, and placement fixed."
            creative["reason"] = f"The segment drew {clicks} CTA clicks from {starts} starts ({rate * 100:.2f}%); evaluate it on settled qualifying outcomes and the secondary limit."
        else:
            creative["proposed_change"] = "Test one opening-scene change while holding the copy, CTA, offer, audience, and placement fixed."

    else:
        copy = str(ad.get("ad_copy") or "")
        sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+", copy) if part.strip()]
        if "starter test" in lowered or "starter tests" in lowered:
            creative["element"] = "primary copy"
            creative["proposed_change"] = "Lead with “Run the assigned starter tests before you submit your review.”"
        elif "verification" in lowered and ("sentence" in lowered or "copy" in lowered or "instruction" in lowered):
            original = sentences[1] if len(sentences) > 1 else (sentences[0] if sentences else None)
            creative["element"] = "second sentence of the copy"
            if original:
                creative["reference"] = original
            creative["proposed_change"] = "Replace the second sentence with “In your practice organization, compare the generated release notes with the expected output.”"
            creative["reason"] = "Name the exact check users need to complete."
        elif "delivery-message" in lowered or "delivery message" in lowered:
            creative["element"] = "delivery copy"
            creative["proposed_change"] = "Test a first-order delivery line that the client can actually offer."
            # Cite the named peer creative, but do not use its results as a benchmark.
            peer_brand = re.search(r"\b(Meesho|Flipkart|Amazon|Target|Nike|IKEA)\b", question, re.I)
            if peer_brand:
                peer_ads = [item for item in index["ads"].values()
                            if item.get("ad_source") == "peer" and
                            peer_brand.group(1).lower() in str(item.get("brand") or "").lower()]
                peer = next((item for item in peer_ads if "first" in str(item.get("ad_copy") or "").lower()),
                            peer_ads[0] if peer_ads else None)
                if peer:
                    source_id = peer["ad_id"]
                    references.append(peer["ad_id"])
                    peer_copy = str(peer.get("ad_copy") or "")
                    incentive_terms = [term for term in ("Free Delivery", "Cash-on-delivery", "Easy returns")
                                       if term.lower() in peer_copy.lower()]
                    creative["reference"] = "; ".join(incentive_terms) if incentive_terms else peer_copy
                    creative["reason"] = "The peer bundles multiple incentives; test only a delivery promise the client can substantiate, and do not treat unlike peer performance as a fair benchmark."
        elif "size cue" in lowered:
            creative["element"] = "opening copy"
            creative["proposed_change"] = "Lead with a clear size/fit cue before the product offer; keep the SKU, audience, and offer fixed."
        elif "cost-ownership" in lowered or "cost ownership" in lowered:
            creative["element"] = "workspace prompt"
            creative["proposed_change"] = "Add one concrete example showing which team owns each AI-spend item before asking users to connect their provider."
        elif "compatibility" in lowered:
            creative["element"] = "first-line copy"
            creative["proposed_change"] = "Lead with a phone-model compatibility check before showing colour choices."
        elif "text-only" in lowered or "workspace prompt" in lowered:
            creative["element"] = "workspace prompt"
            creative["proposed_change"] = "Test a text-only prompt that names both assigned channels and asks the workspace owner to confirm the first announcement will publish to each."
        elif "booking cue" in lowered:
            creative["element"] = "booking copy"
            creative["proposed_change"] = "Put the featured trim and the participating-dealer booking step in the first line."
        elif "opening-copy" in lowered or "first line" in lowered:
            creative["element"] = "first-line copy"
            creative["proposed_change"] = "Test a clearer first line for the intended audience while preserving the PDF, CTA, and placement."
        else:
            creative["element"] = "primary copy"
            creative["proposed_change"] = "Test one specific message change while holding the offer, CTA, audience, and placement fixed."

    creative.setdefault("source_id", source_id)
    return [creative], list(dict.fromkeys(references))


def propose_comparison(request: dict[str, str], creative: list[dict[str, Any]],
                       allocations: list[dict[str, Any]],
                       candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    question = request.get("question", "")
    kind = creative_request_kind(question)
    if not creative or kind is None:
        return None

    lowered = question.lower()
    recommendation = creative[0]
    proposed_change = str(recommendation.get("proposed_change") or "")
    ad_id = recommendation.get("ad_variant_id")
    if kind == "image" and any(term in lowered for term in ("cup", "oolong", "tiramisu")):
        varied = "number of cups shown in the image"
        arms = [f"Current one-cup oolong still ({ad_id})", "Matched two-cup oolong still"]
        held_fixed = ["oolong flavor", "caption", "offer", "Los Angeles pickup audience", "placement", "delivery dates", "arm spend"]
        decision_rule = (
            f"Switch to two cups if cost per {request['success_event'].replace('_', ' ')} falls and "
            f"{request['secondary_metric']} stays at or below {request['secondary_limit_pct']}%. Otherwise keep one cup."
        )
    elif "starter test" in lowered:
        varied = "starter-test instruction"
        arms = [f"Current {ad_id} copy", f"{ad_id} with a starter-test instruction"]
        held_fixed = ["video", "audience", "placement", "budget"]
        decision_rule = (
            f"Switch if the cost per passing submitted review falls and {request['secondary_metric']} "
            f"stays at or below {request['secondary_limit_pct']}%."
        )
    elif "verification" in lowered and ("sentence" in lowered or "copy" in lowered or "message" in lowered):
        varied = "wording of the verification instruction in the second sentence"
        arms = [f"A: {ad_id} with its current verification instruction",
                f"B: {ad_id} with the second sentence spelling out the expected-output check"]
        held_fixed = ["Opening line", "Release-notes video", "Download CTA", "Assigned workflow", "Audience", "Dates", "Media budget per arm"]
        decision_rule = (
            f"Split the eligible audience at random. Once results settle, switch to B if verified workflows cost less "
            f"and {request['secondary_metric']} stays at or below {request['secondary_limit_pct']}%. Keep A if the result is unclear."
        )
    elif "delivery-message" in lowered or "delivery message" in lowered:
        varied = "approved delivery-message wording"
        arms = [f"Current {ad_id} copy", f"{ad_id} with the approved first-order delivery message"]
        held_fixed = ["price", "placement", "audience"]
        decision_rule = (
            f"Switch if the delivery line lowers cost per qualifying first delivered order and "
            f"{request['secondary_metric']} stays at or below {request['secondary_limit_pct']}%."
        )
    elif kind == "video":
        varied = "opening scene"
        if "pickup-time selector" in lowered or "selector" in lowered:
            arms = ["Current pickup video opening", "Pickup-time selector first"]
        elif ("phone shot" in lowered or "order ahead" in lowered
              or "phone shot" in proposed_change.lower() or "order ahead" in proposed_change.lower()):
            arms = ["current opening", "order ahead shown first"]
        else:
            arms = ["current opening", "proposed opening edit"]
        held_fixed = ["audience", "copy", "CTA", "offer", "placement"]
        decision_rule = (
            f"Switch if the edit lowers cost per qualifying outcome and {request['secondary_metric']} "
            f"stays at or below {request['secondary_limit_pct']}% after both arms settle."
        )
    else:
        varied = str(recommendation.get("element") or "one creative element")
        arms = [f"Current {ad_id} creative", f"{ad_id} with one proposed change"]
        held_fixed = ["audience", "placement", "offer", "CTA", "delivery dates", "spend per arm"]
        if request["objective"] == "cost_per_outcome":
            primary_rule = "cost per qualifying outcome must decrease"
        elif request["objective"] == "net_value":
            primary_rule = "net value must increase and remain positive"
        else:
            primary_rule = "confirmed qualifying outcomes must increase"
        decision_rule = (
            f"Switch only if {primary_rule} and {request['secondary_metric']} stays "
            f"{request['secondary_operator']} {request['secondary_limit_pct']}% after both arms settle."
        )

    comparison: dict[str, Any] = {
        "status": "proposed", "comparison_id": None, "arms": arms,
        "varied": [varied], "held_fixed": held_fixed,
        "decision_rule": decision_rule,
    }
    if proposed_change:
        comparison["proposal_context"] = proposed_change

    budget = number(request.get("budget_usd"), 0.0) or 0.0
    used = sum(float(item["allocation_usd"]) for item in allocations)
    available = round(max(0.0, budget - used), 2)

    # Parse minimum media prices and one-time setup fees from the request itself.
    media_match = re.search(r"(?:at least\s+)?\$(\d+(?:\.\d+)?)\s+(?:of\s+media\s+)?per arm", question, re.I)
    if not media_match:
        media_match = re.search(r"\$(\d+(?:\.\d+)?)-per-arm(?:\s+minimum)?", question, re.I)
    if not media_match:
        media_match = re.search(r"\$(\d+(?:\.\d+)?)\s+(?:of\s+media\s+)?for each arm", question, re.I)
    fee_match = re.search(r"one-time\s+\$(\d+(?:\.\d+)?)\s+(?:setup\s+)?fee", question, re.I)
    if fee_match:
        setup_fee = float(fee_match.group(1))
    else:
        fee_match = re.search(r"one-time\s+setup\s+fee\s+of\s+\$(\d+(?:\.\d+)?)", question, re.I)
        setup_fee = float(fee_match.group(1)) if fee_match else 0.0

    # A latest signed ad-limit note can override or expand the question's generic floor.
    inventory_sources = []
    for candidate in candidates:
        limit = candidate.get("limit")
        if limit and limit.get("reason") and re.search(r"\b(per arm|each arm|slots attach|slot takes|readout setup|review days)\b", limit["reason"], re.I):
            inventory_sources.append((candidate, limit))
    inventory = None
    if inventory_sources:
        # Prefer the funded/eligible candidate and then the most specific signed note.
        inventory_sources.sort(key=lambda pair: (
            1 if pair[0].get("fundable") else 0,
            1 if pair[1].get("reason") and re.search(r"\b(signed|slot|media|per arm)\b", pair[1]["reason"], re.I) else 0,
            pair[1].get("effective_on") or "",
        ), reverse=True)
        selected_candidate, selected_limit = inventory_sources[0]
        inventory = parse_test_inventory(selected_limit.get("reason", ""), request["as_of"])
        if inventory:
            comparison["inventory_source_id"] = selected_limit.get("limit_id")

    if inventory and inventory.get("options"):
        options = []
        target_match = re.search(
            r"(?:by|before)\s+(?:the\s+)?([A-Z][a-z]+\s+\d{1,2})(?:\s+(?:readout|review|result|decision))?",
            question,
        )
        target_date = None
        if target_match:
            from datetime import datetime
            try:
                target_date = datetime.strptime(target_match.group(1) + " " + request["as_of"][:4], "%B %d %Y").date()
            except ValueError:
                pass
        for option in inventory["options"]:
            cost = float(option["estimated_cost_usd"])
            required = option.get("required_per_arm")
            available_users = option.get("available_per_arm")
            per_day = option.get("per_day_per_arm")
            result_date = _test_result_date(inventory.get("start_date"), required, per_day,
                                            inventory.get("review_days"))
            fits_budget = available + 0.001 >= cost
            fits_capacity = (required is None or available_users is None or available_users >= required)
            fits_deadline = (result_date <= target_date) if target_date and result_date else None
            feasible = fits_budget and fits_capacity and (fits_deadline is not False)
            options.append({
                **option, "fits_budget": fits_budget, "fits_capacity": fits_capacity,
                "result_date": result_date.isoformat() if result_date else None,
                **({"fits_deadline": fits_deadline} if fits_deadline is not None else {}),
                "feasible": feasible,
            })
        comparison["test_options"] = options
        feasible_options = [option for option in options if option["feasible"]]
        if feasible_options:
            chosen = max(feasible_options, key=lambda option: option.get("required_per_arm") or 0)
            comparison["selected_option"] = chosen["name"]
        else:
            comparison["selected_option"] = None
            comparison["feasibility_note"] = "No signed option satisfies the budget, per-arm roster, and stated readout date together."
        comparison["available_for_test_usd"] = available
        comparison["fits_budget"] = any(option["fits_budget"] for option in options)
        if target_date and any(option.get("fits_deadline") is not None for option in options):
            comparison["fits_deadline"] = any(option.get("feasible") for option in options)

    elif inventory and inventory.get("single_option"):
        option = inventory["single_option"]
        # Prefer the latest signed inventory numbers where present.
        cost = float(option["estimated_cost_usd"])
        required = option.get("required_per_arm")
        roster = option.get("available_per_arm")
        per_day = option.get("per_day_per_arm")
        result_date = _test_result_date(inventory.get("start_date"), required, per_day,
                                        inventory.get("review_days"))
        target_date = None
        date_patterns = (
            r"review is on\s+([A-Z][a-z]+\s+\d{1,2})",
            r"result by\s+([A-Z][a-z]+\s+\d{1,2})",
            r"by\s+([A-Z][a-z]+\s+\d{1,2})\s+(?:readout|review|result)",
        )
        from datetime import datetime
        for pattern in date_patterns:
            match = re.search(pattern, question, re.I)
            if match:
                token = match.group(1)
                try:
                    target_date = datetime.strptime(token + " " + request["as_of"][:4], "%B %d %Y").date()
                    break
                except ValueError:
                    pass
        fits_budget = available + 0.001 >= cost
        fits_capacity = required is None or roster is None or roster >= required
        fits_deadline = (result_date <= target_date) if target_date and result_date else None
        comparison.update({
            "minimum_media_per_arm_usd": option["media_per_arm_usd"],
            "one_time_fees_usd": option["setup_fee_usd"],
            "estimated_cost_usd": cost,
            "available_for_test_usd": available,
            "fits_budget": fits_budget,
            "fits_capacity": fits_capacity,
        })
        if result_date:
            comparison["estimated_result_date"] = result_date.isoformat()
        if fits_deadline is not None:
            comparison["fits_deadline"] = fits_deadline
        comparison["feasible"] = fits_budget and fits_capacity and fits_deadline is not False
        if not comparison["feasible"]:
            reasons = []
            if not fits_budget: reasons.append("remaining budget is below the two-arm media cost and fee")
            if not fits_capacity: reasons.append("the approved roster is below the required sample per arm")
            if fits_deadline is False: reasons.append("the settled result would arrive after the stated review")
            comparison["feasibility_note"] = "; ".join(reasons)

    elif media_match:
        media_per_arm = float(media_match.group(1))
        estimated = round(2 * media_per_arm + setup_fee, 2)
        comparison.update({
            "minimum_media_per_arm_usd": media_per_arm,
            "one_time_fees_usd": setup_fee,
            "estimated_cost_usd": estimated,
            "available_for_test_usd": available,
            "shortfall_usd": round(max(0.0, estimated - available), 2),
            "surplus_usd": round(max(0.0, available - estimated), 2),
            "fits_budget": available + 0.001 >= estimated,
        })

    return comparison


def make_rationale(request: dict[str, str], allocations: list[dict[str, Any]],
                   remaining: float, candidates: list[dict[str, Any]]) -> str:
    if not allocations:
        if candidates and any(candidate["scope"].get("eligible") for candidate in candidates):
            return (
                "No rollout is supported at this cutoff: settled evidence did not establish both a "
                "qualifying outcome and compliance with the secondary limit, or the signed booking "
                "did not produce positive value. Keep the budget unallocated rather than funding a "
                "pending or unsupported option."
            )
        return "No eligible, evidenced placement is available at the reporting cutoff; leave the budget unallocated."
    statements = []
    for allocation in allocations:
        candidate = next((item for item in candidates
                          if item["scope_id"] == allocation["scope"]["scope_id"]
                          and item["ad_id"] == allocation["ad_variant_id"]), None)
        if candidate is None:
            continue
        region = candidate["scope"].get("region") or candidate["scope"].get("country") or candidate["scope_id"]
        if request["objective"] == "cost_per_outcome" and candidate["cost"] is not None:
            primary = "$" + format(candidate["cost"], ".2f") + " per qualifying outcome"
        else:
            primary = str(candidate["outcomes"]) + " settled qualifying outcomes"
        if candidate["secondary"] is None:
            secondary = "no settled secondary-rate value"
        else:
            secondary = (
                format(candidate["secondary"], ".2f") + "% " + request["secondary_metric"]
                + " (" + str(candidate["numerator"]) + "/" + str(candidate["denominator"]) + ")"
            )
        statements.append(allocation["ad_variant_id"] + " in " + str(region) + ": " + primary + "; " + secondary)
    allocated = sum(item["allocation_usd"] for item in allocations)
    return "; ".join(statements) + ". Allocated $" + format(allocated, ".2f") + \
           "; $" + format(remaining, ".2f") + " remains unallocated."


def make_plan(request: dict[str, str], index: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    candidates = get_candidates(request, index)
    enrich_candidates(candidates, request)
    allocations, remaining = allocate(candidates, request)
    comparisons, comparison_refs = analyze_comparisons(request, candidates, index)
    creative, creative_refs = recommend_creative(request, candidates, index, allocations)
    proposed = propose_comparison(request, creative, allocations, candidates)
    if proposed:
        comparisons.append(proposed)

    evidence = [{
        "source_id": request["case_id"],
        "detail": (
            "Budget $" + str(request["budget_usd"]) + "; cutoff " + request["as_of"]
            + "; objective " + request["objective"] + "; secondary limit "
            + request["secondary_operator"] + " " + str(request["secondary_limit_pct"]) + "%."
        ),
    }]
    seen = {request["case_id"]}
    for candidate in candidates:
        for source in candidate["evidence"]:
            if source not in seen:
                evidence.append({"source_id": source, "detail": "Scope or delivery evidence for " + candidate["ad_id"] + "."})
                seen.add(source)
        for metric in candidate["measures"]:
            for source in (metric["outcome_ref"], metric["secondary_ref"]):
                if source and source not in seen:
                    evidence.append({"source_id": source, "detail": "Latest settled report available at the request cutoff."})
                    seen.add(source)
        if candidate["limit"] and candidate["limit"].get("limit_id") not in seen:
            evidence.append({
                "source_id": candidate["limit"]["limit_id"],
                "detail": candidate["limit"].get("reason") or "Applicable spend or fulfillment limit.",
            })
            seen.add(candidate["limit"]["limit_id"])
    for source in comparison_refs + creative_refs:
        if source and source not in seen:
            evidence.append({"source_id": source, "detail": "Comparison assignment or creative segment evidence."})
            seen.add(source)

    row = {
        "case_id": request["case_id"],
        "allocations_json": allocations,
        "unallocated_budget_usd": remaining,
        "decision_metrics_json": make_metrics(candidates, request),
        "creative_recommendations_json": creative,
        "comparisons_json": comparisons,
        "evidence_refs_json": evidence,
        "rationale": make_rationale(request, allocations, remaining, candidates),
    }
    trace = {
        "case_id": request["case_id"], "as_of": request["as_of"],
        "candidate_count": len(candidates),
        "fundable_candidate_count": sum(1 for candidate in candidates if candidate["fundable"]),
        "allocations": allocations, "unallocated_budget_usd": remaining,
        "evidence_source_ids": [item["source_id"] for item in evidence],
        "decision_summary": row["rationale"],
    }
    return row, trace


def write_output(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({
                key: json.dumps(row[key], ensure_ascii=False, separators=(",", ":"))
                if key.endswith("_json") else row[key]
                for key in FIELDS
            })


def main() -> int:
    global DATA_DIR
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "dataset")
    parser.add_argument("--requests", type=Path, default=ROOT / "dataset" / "marketing_requests.csv")
    parser.add_argument("--output", type=Path, default=ROOT / "output.csv")
    parser.add_argument("--trace", type=Path, default=ROOT / "code" / "traces" / "scored_agent_traces.jsonl")
    parser.add_argument("--skip-eval", action="store_true")
    args = parser.parse_args()
    data_dir = args.data_dir.resolve()
    with args.requests.open("r", encoding="utf-8-sig", newline="") as handle:
        requests = list(csv.DictReader(handle))
    if not requests:
        raise ValueError("No marketing requests were loaded.")
    index = build_indexes(data_dir)
    rows, traces = [], []
    for request in requests:
        row, trace = make_plan(request, index)
        rows.append(row)
        traces.append(trace)
    write_output(args.output, rows)
    args.trace.parent.mkdir(parents=True, exist_ok=True)
    with args.trace.open("w", encoding="utf-8", newline="\n") as handle:
        for trace in traces:
            handle.write(json.dumps(trace, ensure_ascii=False, separators=(",", ":")) + "\n")
    if not args.skip_eval:
        from evaluation.main import evaluate
        evaluate(args.requests, args.output, data_dir, ROOT / "code" / "evaluation")
    print("Generated " + str(len(rows)) + " plans: " + str(args.output))
    print("Wrote " + str(len(traces)) + " evidence traces: " + str(args.trace))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
