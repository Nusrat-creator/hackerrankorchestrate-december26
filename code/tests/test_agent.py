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


if __name__ == "__main__":
    unittest.main()
