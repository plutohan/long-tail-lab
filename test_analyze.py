#!/usr/bin/env python3
"""Offline tests for analyze.py on hand-written logs."""
import json, os, shutil, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import analyze as A


def ev(sym, out0, bucket, reserve=50_000):
    return {"sym": sym, "mint": sym, "out0": out0, "bucket": bucket, "reserve_usd": reserve}


def q(key, status, out=None, late=False, missing=False):
    r = {"key": key, "status": status, "out": out, "late": late}
    if missing:
        r["missing"] = True
    return r


class T(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d)

    def write(self, name, rows):
        with open(os.path.join(self.d, name), "w") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

    def test_e1_paired_exclusion_bounds_and_rule(self):
        self.write("e1_events.jsonl", [ev("A", 900, "HOLD"), ev("B", 800, "SELL"), ev("C", 700, "ASK"),
                                       ev("D", 600, "HOLD", reserve=5_000), ev("E", 500, None)])
        self.write("quotes.jsonl", [
            q("e1:A:180", "ok", 810), q("e1:B:180", "ok", 400), q("e1:C:180", "ok", 650),
            q("e1:D:180", "error", missing=True),            # MISSING: dropped from both sides
            q("e1:E:180", "unsellable", 0.0),                 # counts as 0
        ])
        r = A.analyze(self.d)["E1"]["primary"]
        self.assertEqual(r["n"], 4)
        self.assertEqual(r["missing"], ["D"])
        self.assertEqual(r["sell_all_at_entry"], 900 + 800 + 700 + 500)
        self.assertEqual(r["hold_all"], 810 + 400 + 650 + 0)
        self.assertEqual(r["hold_all_bounds"], [1860, 1860 + 600])
        self.assertEqual(r["bucket_median_rel"]["HOLD"], -0.1)
        # rule over bucketed A, B, C: A held 810, B sold 800, C sold 700 or held 650
        self.assertEqual(r["rule_ask_sold"], 810 + 800 + 700)
        self.assertEqual(r["rule_ask_held"], 810 + 800 + 650)
        self.assertTrue(r["replication_succeeds"])
        s = A.analyze(self.d)["E1"]["secondary"]["stratum_20k_+180"]
        self.assertEqual(s["n"], 4)  # D (reserve 5k) is outside the stratum and was missing anyway

    def test_e1_pending_and_late(self):
        self.write("e1_events.jsonl", [ev("A", 900, "HOLD"), ev("B", 900, "HOLD")])
        self.write("quotes.jsonl", [q("e1:A:180", "ok", 950, late=True), q("e1:B:180", "error")])  # B still retrying
        r = A.analyze(self.d)["E1"]
        self.assertEqual(r["primary"]["pending"], ["B"])
        self.assertFalse(r["primary"]["replication_succeeds"])  # A rose: hold > sell
        self.assertEqual(r["sensitivity_without_late_+180"]["late_dropped"], ["A"])
        self.assertIsNone(r["sensitivity_without_late_+180"]["replication_succeeds"])

    def test_e2_cohorts_missing_and_far(self):
        cards = [{"sym": s, "mint": s} for s in ("X", "Y", "Z")]
        self.write("e2_cohorts.jsonl", [{"cohort": 0, "cards": cards, "late": False}])
        self.write("quotes.jsonl", [q("e2:0:X", "ok", 10.0), q("e2:0:Y", "unsellable", 0.0), q("e2:0:Z", "error", missing=True)])
        self.write("e2_cg_value.jsonl", [{"key": "e2:0:X", "cg_value_usd": 30.0, "reserve_usd": 5000.0},
                                         {"key": "e2:0:Y", "cg_value_usd": 0.0, "reserve_usd": 0.1}])
        r = A.analyze(self.d)["E2"]["primary"]
        self.assertEqual(r["n"], 2)
        self.assertEqual(r["missing"], ["Z"])
        self.assertEqual(r["median_value_per_stake"], 0.25)
        self.assertEqual(r["cohorts"][0]["total"], 10.0)
        self.assertEqual(r["cohorts"][0]["bounds_missing_0_or_stake"], [10.0, 30.0])
        self.assertEqual([f["sym"] for f in r["cg_far_from_quote"]], ["X"])
        self.assertTrue(r["expectation_met"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
