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
    alternatives = re.split(r"\\s+or\\s+", phrase, flags=re.I)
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
                "evidence": [scope_id] + [delivery["delivery_id"] for delivery in deliveries],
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
            candidate["score"] = outcomes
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
            price = candidate["ad_cap"] if candidate["ad_cap"] is not None else candidate["scope_cap"]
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
            -(candidate["outcomes"] or 0), candidate["cost"] or float("inf")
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
    for comparison_id, rows in sorted(by_test.items()):
        arms: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            arms[row["arm_id"]].append(row)
        findings = []
        for arm_id, arm_rows in sorted(arms.items()):
            outcomes, spend, numerator, denominator = 0, 0.0, 0, 0
            has_outcomes = has_secondary = False
            for row in arm_rows:
                delivery = delivery_lookup.get(row["delivery_id"])
                if not delivery:
                    continue
                metric = metrics_for_delivery(delivery, request, index)
                if metric["outcome"] is not None:
                    outcomes += metric["outcome"]
                    has_outcomes = True
                spend += metric["spend"]
                if metric["numerator"] is not None and metric["denominator"] is not None:
                    numerator += metric["numerator"]
                    denominator += metric["denominator"]
                    has_secondary = True
            cost = spend / outcomes if outcomes and spend else None
            rate = percentage(float(numerator), float(denominator)) if has_secondary else None
            finding = arm_id + ": " + (str(outcomes) if has_outcomes else "pending") + " outcomes"
            if cost is not None:
                finding += ", $" + format(cost, ".2f") + " per outcome"
            if rate is not None:
                finding += ", " + format(rate, ".2f") + "% " + request["secondary_metric"]
            findings.append(finding)
            references.extend(row["delivery_id"] for row in arm_rows)
        first = rows[0]
        assignment = " ".join(str(row.get("assignment_method") or "") for row in rows).lower()
        randomized = "random" in assignment
        result.append({
            "status": "analyzed", "comparison_id": comparison_id,
            "arms": sorted(arms),
            "varied": [first.get("changed_element") or "recorded treatment difference"],
            "held_fixed": [first.get("held_fixed") or "not fully documented"],
            "finding": (
                "Randomized comparison. " if randomized else
                "Assignment was not confirmed as randomized; treat as descriptive, not causal. "
            ) + "; ".join(findings),
        })
        references.append(comparison_id)
    return result, references


def recommend_creative(request: dict[str, str], candidates: list[dict[str, Any]],
                       index: dict[str, Any], allocations: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    if not re.search(r"\b(creative|edit|opening|headline|copy|test|visual|image|video)\b",
                     request.get("question", ""), re.I):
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

    candidate = selected[0]
    media = str(candidate["ad"].get("media_path") or "")
    references: list[str] = []
    if media.lower().endswith((".mp4", ".mov", ".webm")):
        segments = []
        for delivery in candidate["deliveries"]:
            for segment in index["segments"].get(delivery["delivery_id"], []):
                if not before(segment.get("reported_on"), request["as_of"]):
                    continue
                starts = integer(segment.get("playbacks_at_start"), 0) or 0
                clicks = integer(segment.get("cta_clicks"), 0) or 0
                start = integer(segment.get("segment_start_ms"), 0) or 0
                end = integer(segment.get("segment_end_ms"), 0) or 0
                segments.append((clicks / starts if starts else 0, clicks, start, end, segment))
        if segments:
            _, _, start, end, segment = max(segments, key=lambda item: (item[0], item[1], -item[2]))
            reference = format(start / 1000, ".2f") + "s–" + format(end / 1000, ".2f") + "s"
            element = "video segment / opening"
            proposal = (
                "Test moving the observed high-CTA-engagement segment (" + reference +
                ") to the opening. Keep the offer, audience, placement, and remaining edit fixed; "
                "judge the winner on settled qualifying outcomes and the secondary limit."
            )
            references.append(segment["segment_report_id"])
        else:
            reference, element = None, "video opening"
            proposal = (
                "Test one opening-scene change. Keep copy, CTA, offer, audience, and placement fixed; "
                "use settled qualifying outcomes and the secondary limit."
            )
    else:
        requirement = required_creative(request.get("question", ""))
        reference = None
        element = "approved creative / visible message" if requirement else "headline and copy"
        proposal = (
            "Keep the approved " + requirement +
            " wording or asset visible; do not substitute an unapproved market or product reference."
            if requirement else
            "Test one message or visual change at a time. Keep audience, placement, offer, and CTA fixed "
            "so the outcome change can be attributed to the creative."
        )
    references.extend(candidate["evidence"])
    return [{
        "ad_variant_id": candidate["ad_id"], "element": element,
        "proposed_change": proposal, "reference": reference,
    }], references




def propose_comparison(request: dict[str, str], creative: list[dict[str, Any]],
                       allocations: list[dict[str, Any]]) -> dict[str, Any] | None:
    question = request.get("question", "")
    if not re.search(r"\\b(test|testable|follow[- ]?up|controlled experiment|experiment)\\b",
                     question, re.I):
        return None

    lowered = question.lower()
    recommendation = creative[0] if creative else {}
    proposed_change = str(recommendation.get("proposed_change") or "")
    if any(term in lowered for term in ("cup count", "single-cup", "framing")):
        varied = "number of cups shown in the image"
        arms = ["current single-cup framing", "matched two-cup framing"]
    elif "opening" in lowered or "opening-shot" in lowered:
        varied = "opening scene"
        arms = ["current opening", "proposed opening edit"]
    elif "second sentence" in lowered or "verification instruction" in lowered:
        varied = "wording of the verification instruction"
        arms = ["current instruction", "revised verification instruction"]
    elif "delivery" in lowered and any(x in lowered for x in ("message", "callout", "promise", "line")):
        varied = "approved delivery-message wording"
        arms = ["current copy", "copy with the approved delivery message"]
    elif "first session" in lowered or "explainer" in lowered:
        varied = "first-session explanation"
        arms = ["current creative", "creative with a clearer first-session explanation"]
    else:
        varied = str(recommendation.get("element") or "one creative element")
        arms = ["current creative", "creative with one proposed change"]

    held_fixed = ["audience", "placement", "offer", "CTA", "delivery dates", "spend per arm"]
    objective = request["objective"]
    secondary = request["secondary_metric"]
    operator = request["secondary_operator"]
    threshold = request["secondary_limit_pct"]
    if objective == "cost_per_outcome":
        primary_rule = "cost per qualifying outcome must decrease"
    elif objective == "net_value":
        primary_rule = "net value must increase and remain positive"
    else:
        primary_rule = "settled qualifying outcomes must increase"
    decision_rule = (
        "Switch only if " + primary_rule + " and " + secondary
        + " stays " + operator + " " + str(threshold)
        + "% after both arms' measurement windows settle."
    )
    comparison: dict[str, Any] = {
        "status": "proposed",
        "comparison_id": None,
        "arms": arms,
        "varied": [varied],
        "held_fixed": held_fixed,
        "decision_rule": decision_rule,
    }
    cost_match = re.search(
        r"\\$(\\d+(?:\\.\\d+)?)\\s+(?:of\\s+media\\s+)?for\\s+each\\s+arm",
        question, re.I,
    )
    if not cost_match:
        cost_match = re.search(
            r"\\$(\\d+(?:\\.\\d+)?)\\s+per\\s+arm",
            question, re.I,
        )
    if cost_match:
        per_arm = float(cost_match.group(1))
        required = round(2 * per_arm, 2)
        budget = number(request.get("budget_usd"), 0.0) or 0.0
        used = sum(float(item["allocation_usd"]) for item in allocations)
        available = round(max(0.0, budget - used), 2)
        comparison.update({
            "estimated_cost_usd": required,
            "available_for_test_usd": available,
            "fits_budget": available + 0.001 >= required,
        })
    if proposed_change:
        comparison["proposal_context"] = proposed_change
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
    proposed = propose_comparison(request, creative, allocations)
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
