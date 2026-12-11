from unittest import TestCase

from app.domain.contracts import POLICY, RECORDS
from app.domain.engine import evaluate
from app.domain.workflow import apply

CONTEXT = {"actor": "demo-viewer", "role": "viewer", "generation": 1, "revision": 1}


class DomainTests(TestCase):
    def result(self, query, records=RECORDS, policy=POLICY):
        return evaluate(query, records, policy, CONTEXT)

    def test_published_change_affects_lookup(self):
        query = {'reel': 'REEL-A9', 'day': 10, 'seconds': 60, 'limit': 2}
        outcome = apply('confirm_inspection', {'segment': 'FR-100', 'revision': 1, 'day': 10, 'finding': 'stable', 'note': 'SPLICE-A9 grease pencil mark'}, RECORDS, POLICY, CONTEXT)
        updated = {row["id"]: row for row in RECORDS}
        for row in outcome.get("changes", []):
            if row.get("withdrawn"):
                updated.pop(row["id"], None)
            else:
                updated[row["id"]] = row
        before = self.result(query)["items"]
        after = self.result(query, list(updated.values()), outcome.get("policy", POLICY))["items"]
        first = lambda rows: rows[0]["id"] if rows else None
        self.assertEqual(first(after), 'FR-101')
        self.assertNotEqual(first(before), first(after))

    def test_diversity_prefers_distinct_mechanism(self):
        query = {'reel': 'REEL-A9', 'day': 10, 'seconds': 60, 'limit': 2}
        result = self.result(query)
        self.assertEqual(result["items"][1]["id"], 'FR-102')

    def test_bounded_seconds(self):
        query = {'reel': 'REEL-A9', 'day': 10, 'seconds': 60, 'limit': 2}
        result = self.result(query)
        self.assertEqual(result["used_seconds"], 60)

    def test_single_segment_budget(self):
        query = {'reel': 'REEL-A9', 'day': 10, 'seconds': 30, 'limit': 2}
        result = self.result(query)
        self.assertEqual(len(result["items"]), 1)

    def test_no_fitting_segment(self):
        query = {'reel': 'REEL-A9', 'day': 10, 'seconds': 29, 'limit': 2}
        result = self.result(query)
        self.assertEqual(result["items"], [])

    def test_count_budget(self):
        query = {'reel': 'REEL-A9', 'day': 10, 'seconds': 60, 'limit': 1}
        result = self.result(query)
        self.assertEqual(len(result["items"]), 1)

    def test_does_not_return_completed(self):
        query = {'reel': 'REEL-A9', 'day': 10, 'seconds': 180, 'limit': 2}
        result = self.result(query)
        self.assertEqual(len(result["items"]), 2)

    def test_bool_budget_invalid(self):
        query = {'reel': 'REEL-A9', 'day': 10, 'seconds': True, 'limit': 2}
        with self.assertRaises(ValueError):
            self.result(query)

    def test_negative_day_invalid(self):
        query = {'reel': 'REEL-A9', 'day': -1, 'seconds': 60, 'limit': 2}
        with self.assertRaises(ValueError):
            self.result(query)

    def test_inspection_requires_current_revision(self):
        with self.assertRaisesRegex(ValueError, '变化'):
            apply('confirm_inspection', {'segment': 'FR-100', 'revision': 2, 'day': 10, 'finding': 'stable', 'note': 'SPLICE-A9 grease pencil mark'}, RECORDS, POLICY, CONTEXT)

    def test_inspection_requires_evidence(self):
        with self.assertRaisesRegex(ValueError, '现场记录'):
            apply('confirm_inspection', {'segment': 'FR-100', 'revision': 1, 'day': 10, 'finding': 'stable', 'note': ''}, RECORDS, POLICY, CONTEXT)

    def test_urgent_adjustment_can_change_first_inspection(self):
        query = {'reel': 'REEL-A9', 'day': 10, 'seconds': 60, 'limit': 2}
        outcome = apply('reprioritize_segment', {'segment': 'FR-102', 'revision': 1, 'splice_risk': 99, 'deadline': 9}, RECORDS, POLICY, CONTEXT)
        changed = outcome['changes'][0]
        records = [changed if row['id'] == changed['id'] else row for row in RECORDS]
        self.assertEqual(self.result(query, records)['items'][0]['id'], 'FR-102')

    def test_bad_damage_code_is_quarantined(self):
        query = {'reel': 'REEL-A9', 'day': 10, 'seconds': 60, 'limit': 2}
        malformed = {**RECORDS[0], 'id': 'UNVERIFIED', 'mechanism': 'unknown'}
        result = self.result(query, [*RECORDS, malformed])
        self.assertEqual(result['malformed_segments'], 1)
        self.assertEqual(result['items'][0]['id'], 'FR-100')
