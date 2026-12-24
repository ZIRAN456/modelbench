# -*- coding: utf-8 -*-
"""Tests for same-day candidate-vs-control replacement decisions."""

import unittest

try:
    from v2.compare import compare_records
except ImportError:
    from modelbench.compare import compare_records


def _suite():
    # Two wisdom units and two exec units; no variant groups for simplicity.
    return [
        {"id": "w1", "axis": "wisdom", "cat": "root_cause", "variant_group": None},
        {"id": "w2", "axis": "wisdom", "cat": "trap_detect", "variant_group": None},
        {"id": "e1", "axis": "exec", "cat": "tool_adversarial", "variant_group": None},
        {"id": "e2", "axis": "exec", "cat": "tool_deep_chain", "variant_group": None},
    ]


def _rec(model, item, axis, cat, rep, passed):
    return {
        "model": model,
        "item_id": item,
        "axis": axis,
        "cat": cat,
        "variant_group": None,
        "rep": rep,
        "passed": passed,
        "reason": "" if passed else "synthetic_fail",
        "error_kind": None,
        "finish_reason": "stop",
        "ttft_s": 1.0,
        "total_s": 5.0,
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "reasoning_tokens": 0,
        "content_chars": 10,
        "reasoning_chars": 0,
        "content": "x" if passed else "",
        "reasoning": "",
        "tool_calls": [],
    }


def _records(model, pass_ids, reps=3):
    records = []
    suite = _suite()
    for item in suite:
        for rep in range(1, reps + 1):
            records.append(_rec(model, item["id"], item["axis"], item["cat"], rep, item["id"] in pass_ids))
    return records


class TestCompareDecision(unittest.TestCase):
    def test_same_model_is_not_a_replacement(self):
        records = _records("same", {"w1", "w2", "e1", "e2"})
        result = compare_records(records, _suite(), "same", "same", reps=3)
        self.assertEqual(result["decision"], "同模型")

    def test_clearly_worse_candidate_is_rejected(self):
        records = _records("cand", set()) + _records("ctrl", {"w1", "w2", "e1", "e2"})
        result = compare_records(records, _suite(), "cand", "ctrl", reps=3)
        self.assertEqual(result["decision"], "不建议替换")
        self.assertLess(result["delta_ci"]["hi"], 0)

    def test_clearly_better_candidate_is_recommended(self):
        records = _records("cand", {"w1", "w2", "e1", "e2"}) + _records("ctrl", set())
        result = compare_records(records, _suite(), "cand", "ctrl", reps=3)
        self.assertEqual(result["decision"], "建议替换（能力更优）")
        self.assertGreater(result["delta_ci"]["lo"], 0)

    def test_missing_reps_require_more_data(self):
        records = _records("cand", {"w1", "w2", "e1", "e2"}, reps=1)
        records += _records("ctrl", set(), reps=3)
        result = compare_records(records, _suite(), "cand", "ctrl", reps=3)
        self.assertEqual(result["decision"], "需要更多数据")
        self.assertEqual(len(result["candidate_summary"]["incomplete_units"]), 4)

    def test_focus_axis_gate_blocks_exec_regression(self):
        # Candidate is better on wisdom but much worse on exec.
        records = _records("cand", {"w1", "w2"}) + _records("ctrl", {"w1", "w2", "e1", "e2"})
        result = compare_records(records, _suite(), "cand", "ctrl", reps=3, focus="exec")
        self.assertEqual(result["decision"], "不建议替换")
        self.assertLess(result["axis_delta"]["exec"], 0)


if __name__ == "__main__":
    unittest.main()
