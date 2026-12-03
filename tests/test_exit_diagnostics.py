import sys
from pathlib import Path
import unittest
from copy import deepcopy

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from exit_diagnostics import exit_diagnostics

class ExitDiagnosticsTests(unittest.TestCase):
    def test_reconciliation_and_no_mutation(self):
        broker = [{"deal_id": "A"}, {"deal_id": "B"}]
        local = [{"deal_id": "A", "status": "OPEN", "deal_reference": "JSCAT_A"},
                 {"deal_id": "C", "status": "OPEN", "deal_reference": "JSCAT_C"}]
        before = deepcopy((broker, local))
        result = exit_diagnostics(broker, local, None, 1000)
        self.assertEqual(result["matched_owned_count"], 1)
        self.assertEqual(result["unmatched_broker_count"], 1)
        self.assertEqual(result["missing_owned_count"], 1)
        self.assertEqual((broker, local), before)

    def test_unavailable_is_not_empty(self):
        result = exit_diagnostics(None, [], None, 1000)
        self.assertFalse(result["broker_snapshot_available"])
        self.assertIsNone(result["broker_open_count"])
        self.assertIsNone(result["missing_owned_count"])

    def test_expiry_and_actions(self):
        decision = {"created_at": 700, "position_decisions": [{"action": "HOLD"}, {"action": "CLOSE"}]}
        self.assertTrue(exit_diagnostics([], [], decision, 1000)["decision_fresh"])
        result = exit_diagnostics([], [], decision, 1001)
        self.assertFalse(result["decision_fresh"])
        self.assertEqual(result["decision_actions"], {"HOLD": 1, "CLOSE": 1, "OTHER": 0})
        self.assertFalse(exit_diagnostics([], [], decision, 699)["decision_fresh"])

    def test_invalid_timestamp(self):
        self.assertIsNone(exit_diagnostics([], [], {"created_at": "nan"}, 1000)["decision_age_seconds"])

if __name__ == "__main__":
    unittest.main()
