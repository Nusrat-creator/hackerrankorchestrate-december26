from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main


class CutoffTests(unittest.TestCase):
    def test_report_published_after_cutoff_is_ignored(self):
        rows = [
            {"report_id": "old", "reported_on": "2026-12-10", "settles_on": None, "count": 7},
            {"report_id": "new", "reported_on": "2026-12-13", "settles_on": None, "count": 99},
        ]
        selected, pending = main.settled_report(rows, "2026-12-12")
        self.assertEqual(selected["report_id"], "old")
        self.assertFalse(pending)
        self.assertEqual(selected["count"], 7)
        self.assertEqual(selected["count"], 7)

    def test_unsettled_new_report_does_not_replace_previous_settled_report(self):
        rows = [
            {"report_id": "settled", "reported_on": "2026-12-09", "settles_on": None, "count": 11},
            {"report_id": "pending", "reported_on": "2026-12-11", "settles_on": "2026-12-14", "count": 15},
        ]
        selected, pending = main.settled_report(rows, "2026-12-12")
        self.assertEqual(selected["report_id"], "settled")
        self.assertTrue(pending)

    def test_latest_settled_amendment_wins(self):
        rows = [
            {"report_id": "first", "reported_on": "2026-12-10", "settles_on": None, "count": 10},
            {"report_id": "amended", "reported_on": "2026-12-12", "settles_on": None, "count": 8},
        ]
        selected, _ = main.settled_report(rows, "2026-12-12")
        self.assertEqual(selected["report_id"], "amended")
        self.assertEqual(selected["count"], 8)

    def test_latest_limit_uses_latest_effective_published_record(self):
        rows = [
            {"limit_id": "old", "effective_on": "2026-12-01", "reported_on": "2026-12-01", "max_spend_usd": 50},
            {"limit_id": "future", "effective_on": "2026-12-14", "reported_on": "2026-12-13", "max_spend_usd": 10},
            {"limit_id": "current", "effective_on": "2026-12-09", "reported_on": "2026-12-10", "max_spend_usd": 30},
        ]
        selected = main.latest_limit(rows, "2026-12-12")
        self.assertEqual(selected["limit_id"], "current")
        self.assertEqual(selected["max_spend_usd"], 30)


class DecisionRuleTests(unittest.TestCase):
    def test_secondary_limit_inclusive_and_strict_operators(self):
        self.assertTrue(main.check_limit(8.0, "<=", 8.0))
        self.assertFalse(main.check_limit(8.01, "<=", 8.0))
        self.assertFalse(main.check_limit(8.0, "<", 8.0))
        self.assertTrue(main.check_limit(8.01, ">", 8.0))
        self.assertIsNone(main.check_limit(None, "<=", 8.0))

    def test_signed_contribution_terms_are_mapped_to_each_ad(self):
        text = (
            "The signed contribution terms published and effective on 2026-12-15 are "
            "$22 per qualifying unit for ad_09 and $25 for ad_11. These amounts reflect returns."
        )
        self.assertEqual(main.signed_contributions(text), {"ad_09": 22.0, "ad_11": 25.0})

    def test_minimum_confirmed_outcomes_is_extracted(self):
        self.assertEqual(
            main.minimum_outcomes("Require at least 11 confirmed outcomes before funding an unproven option."),
            11,
        )
        self.assertIsNone(main.minimum_outcomes("Use only settled results."))

    def test_signed_booking_requires_question_and_signed_limit(self):
        question = "The reservations are full-budget alternatives. Use at most one."
        candidates = [{"limit": {"reason": "Signed indivisible booking for this placement."}}]
        self.assertTrue(main.has_signed_booking(question, candidates))
        self.assertFalse(main.has_signed_booking(question, [{"limit": {"reason": "Provisional quote."}}]))

    def test_creative_requirement_filters_unrelated_ad_copy(self):
        requirement = "QuietComfort Coastal Collection headphones creative"
        approved = {"ad_copy": "QuietComfort Coastal Collection headphones are here", "cta": "Shop Now",
                    "media_path": "media/bose/coastal-headphones.jpg"}
        unrelated = {"ad_copy": "Portable Bluetooth speaker", "cta": "Shop Now",
                     "media_path": "media/bose/speaker.jpg"}
        self.assertTrue(main.creative_matches(requirement, approved))
        self.assertFalse(main.creative_matches(requirement, unrelated))

    def test_descriptive_mention_of_creative_or_stress_test_does_not_trigger_edit(self):
        self.assertIsNone(main.creative_request_kind("The creative performed well in the stress-test cohort."))
        self.assertIsNone(main.creative_request_kind("Review the test-mode report and book the slot."))

    def test_explicit_copy_request_stays_copy_for_video_ad(self):
        self.assertEqual(
            main.creative_request_kind("Write a testable sentence that tells developers when to run the starter tests."),
            "copy",
        )

    def test_explicit_timestamped_opening_and_image_followups_are_classified(self):
        self.assertEqual(
            main.creative_request_kind("Propose a single opening-shot test with a timestamp."), "video"
        )
        self.assertEqual(
            main.creative_request_kind("Specify a follow-up that can isolate the single-cup framing claim."),
            "image",
        )

    def test_signed_single_slot_includes_setup_fee_capacity_and_timing(self):
        note = (
            "Start January 28. The agreed media floor is $22 for each arm and "
            "the experiment readout setup is $6 once. Each arm must book 15 distinct eligible recipients, "
            "with 34 available per arm in total and 18 assigned per arm per day. "
            "Allow two days after delivery for fulfillment reports."
        )
        parsed = main.parse_test_inventory(note, "2026-01-27")
        option = parsed["single_option"]
        self.assertEqual(option["media_per_arm_usd"], 22.0)
        self.assertEqual(option["setup_fee_usd"], 6.0)
        self.assertEqual(option["estimated_cost_usd"], 50.0)
        self.assertEqual(option["required_per_arm"], 15)
        self.assertEqual(option["available_per_arm"], 34)
        self.assertEqual(option["per_day_per_arm"], 18)
        self.assertEqual(option["review_days"], 2)
        self.assertEqual(parsed["start_date"].isoformat(), "2026-01-28")

    def test_signed_options_parse_both_orders_and_compute_result_date(self):
        note = (
            "Start February 22 and allow two more days after delivery for reports. "
            "Standard costs $28 total, needs 24 assigned users per arm, has 30 available per arm in total, "
            "and delivers 12 per arm per day. Accelerated costs $22 total, needs 16 per arm, "
            "can deliver 16 per arm per day, and has 17 approved unique users per arm in total."
        )
        parsed = main.parse_test_inventory(note, "2026-02-22")
        standard, accelerated = parsed["options"]
        self.assertEqual((standard["required_per_arm"], standard["available_per_arm"], standard["per_day_per_arm"]), (24, 30, 12))
        self.assertEqual((accelerated["required_per_arm"], accelerated["available_per_arm"], accelerated["per_day_per_arm"]), (16, 17, 16))
        self.assertEqual(main._test_result_date(parsed["start_date"], 24, 12, 2).isoformat(), "2026-02-26")
        self.assertEqual(main._test_result_date(parsed["start_date"], 16, 16, 2).isoformat(), "2026-02-25")

    def test_max_confirmed_outcomes_is_normalized_by_spend(self):
        candidate = {
            "outcomes": 20, "spend": 100.0, "contribution": None, "cap": 100.0,
            "scope": {"eligible": True}, "scope_id": "scope-a", "ad_id": "ad-a",
            "meets_limit": True, "outcome_status": "confirmed", "secondary_status": "confirmed",
            "secondary": 5.0,
        }
        main.enrich_candidates([candidate], {"objective": "max_confirmed_outcomes", "question": ""})
        self.assertAlmostEqual(candidate["score"], 0.2)

    def test_proposed_test_cost_reports_surplus_and_shortfall(self):
        request = {
            "question": "Sketch the two-arm verification-message test and calculate the shortfall against the $25-per-arm minimum.",
            "objective": "cost_per_outcome", "success_event": "first_verified_workflow",
            "secondary_metric": "verification_failure_rate", "secondary_operator": "<=",
            "secondary_limit_pct": "6", "budget_usd": "150", "as_of": "2026-11-22",
        }
        creative = [{"ad_variant_id": "ad_139", "element": "copy", "proposed_change": "Rewrite the second sentence."}]
        fits = main.propose_comparison(request, creative, [{"allocation_usd": 90}], [])
        short = main.propose_comparison(request, creative, [{"allocation_usd": 120}], [])
        self.assertEqual(fits["estimated_cost_usd"], 50.0)
        self.assertEqual(fits["available_for_test_usd"], 60.0)
        self.assertEqual(fits["surplus_usd"], 10.0)
        self.assertTrue(fits["fits_budget"])
        self.assertEqual(short["available_for_test_usd"], 30.0)
        self.assertEqual(short["shortfall_usd"], 20.0)
        self.assertFalse(short["fits_budget"])


if __name__ == "__main__":
    unittest.main()
