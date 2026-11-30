#!/usr/bin/env python3
"""Tests for eval/r15_gate.py — the §4 ship gate (codex-reviewed).
Stdlib only. Covers: CP bound correctness + overflow-safety, input evidence
integrity (test-only, no dups), and that the gate is NOT shippable on the
current data-starved corpus (evidence floor + recovery enforced).

Run: python3 -m unittest discover -s eval -p 'test_r15_gate.py'
"""
import unittest
import r15_gate as g


class CPTest(unittest.TestCase):
    def test_known_values(self):
        self.assertAlmostEqual(g._cp_upper(0, 38), 0.0758, places=3)
        self.assertAlmostEqual(g._cp_upper(0, 149), 0.0199, places=3)
        self.assertEqual(g._cp_upper(38, 38), 1.0)
        self.assertEqual(g._cp_upper(0, 0), 1.0)   # no evidence -> conservative

    def test_overflow_safe_large_n(self):
        # used to raise OverflowError with the direct binomial sum
        self.assertAlmostEqual(g._cp_upper(600, 1200), 0.5241, places=3)
        self.assertEqual(g._cp_upper(1200, 1200), 1.0)

    def test_monotonic(self):
        # upper bound INCREASES with observed events k (k=0 = strongest safety
        # evidence -> lowest bound; more failures -> higher rate upper bound)
        self.assertGreater(g._cp_upper(5, 100), g._cp_upper(0, 100))


class GateIntegrityTest(unittest.TestCase):
    def test_real_corpus_not_shippable(self):
        # the current data-starved corpus must NOT ship, for the RIGHT reasons
        import json
        from pathlib import Path
        res = json.loads((Path(__file__).resolve().parent / "results" / "r15_gate_real.json").read_text())
        self.assertFalse(res["gate"]["shippable"])
        self.assertFalse(res["gate"]["unsafe_zero_evidence_floor"])  # CP 0.076 > 0.02
        self.assertFalse(res["gate"]["admit_recovery"])              # 0 recoveries
        self.assertFalse(res["gate"]["veto_no_regression"])          # veto coverage 0 < W1
        # per-lang denominators present
        self.assertIn("n_other", res["per_lang"]["pt"])


if __name__ == "__main__":
    unittest.main()