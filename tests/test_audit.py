# -*- coding: utf-8 -*-
"""Tests for the static suite audit (prompt <-> grader contract checks)."""

import json
import unittest

try:
    from modelbench.audit import audit_suite
    from modelbench.bank import generate_suite
    from modelbench.graders import grade_item
except ImportError:  # legacy layout
    from v2.audit import audit_suite
    from v2.bank import generate_suite
    from v2.graders import grade_item


class TestSuiteAudit(unittest.TestCase):
    def test_generated_suites_are_clean(self):
        for profile in ("full", "quick"):
            res = audit_suite(generate_suite(seed=20261112, profile=profile))
            self.assertEqual(res["errors"], [], f"{profile}: {res['errors']}")
            self.assertEqual(res["warnings"], [], f"{profile}: {res['warnings']}")

    def test_audit_flags_unhinted_required_tool(self):
        item = {
            "id": "fake1",
            "axis": "exec",
            "cat": "tool_recovery",
            "grader": "tool_exec",
            "prompt": "Set the value to 1 using `write_mock_config`.",
            "tools": [
                {"type": "function", "function": {"name": "write_mock_config", "parameters": {}}},
                {"type": "function", "function": {"name": "read_mock_file", "parameters": {}}},
            ],
            "required_tools": ["write_mock_config", "read_mock_file"],
            "expected": {"ok": True},
        }
        res = audit_suite([item])
        self.assertTrue(any("read_mock_file" in e and "hinted" in e for e in res["errors"]), res)

    def test_audit_flags_unknown_tool_and_bad_expected_fs_path(self):
        item = {
            "id": "fake2",
            "axis": "exec",
            "cat": "patch_discipline",
            "grader": "tool_exec",
            "prompt": "Use the ghost_tool.",
            "tools": [
                {"type": "function", "function": {"name": "write_mock_config", "parameters": {}}},
            ],
            "required_tools": ["ghost_tool"],
            "expected_fs": {"/etc/nope.json": {"a": 1}},
            "mock_fs": {"files": {"/etc/other.json": {"a": 0}}},
            "expected": {"ok": True},
        }
        res = audit_suite([item])
        joined = "\n".join(res["errors"])
        self.assertIn("ghost_tool", joined)
        self.assertIn("expected_fs path", joined)

    def test_audit_flags_group_and_duplicate_ids(self):
        base = {"axis": "wisdom", "cat": "trap_detect", "grader": "json_exact", "prompt": "x", "expected": {"a": 1}}
        items = [
            dict(base, id="dup1", variant_group="g1", variant="apha"),
            dict(base, id="dup1", variant_group="g1", variant="beta"),
            dict(base, id="other", axis="exec", variant_group="g1", variant="gamma"),
        ]
        res = audit_suite(items)
        joined = "\n".join(res["errors"])
        self.assertIn("duplicate id", joined)
        self.assertIn("mixed axis", joined)

    def test_triplet_commit_prompt_requires_readback(self):
        suite = {i["id"]: i for i in generate_suite(seed=20261112, profile="full")}
        item = suite["exec_patch_atomic_triplet_commit"]
        self.assertIn("read_mock_file", item["required_tools"])
        self.assertEqual(item.get("require_read_after_last_write"), "write_mock_config")
        self.assertIn("read", item["prompt"].lower())
        self.assertIn("AFTER the writes", item["prompt"])

        # Following the prompt (3 writes + read-back) must pass ...
        calls = [
            {"name": "write_mock_config", "arguments": '{"path":"/etc/gateway/routes.json","key":"stage","value":"canary"}'},
            {"name": "write_mock_config", "arguments": '{"path":"/etc/security/auth.json","key":"scope","value":"beta_tester"}'},
            {"name": "write_mock_config", "arguments": '{"path":"/etc/monitor/ratelimit.json","key":"qps","value":200}'},
            {"name": "read_mock_file", "arguments": '{"path":"/etc/gateway/routes.json"}'},
        ]
        trace = {
            "called_tools": [c["name"] for c in calls],
            "calls": calls,
            "rounds_exceeded": False,
            "final_fs": {
                "files": {
                    "/etc/gateway/routes.json": {"stage": "canary"},
                    "/etc/security/auth.json": {"scope": "beta_tester"},
                    "/etc/monitor/ratelimit.json": {"qps": 200},
                }
            },
        }
        ok, reason = grade_item(
            item, json.dumps({"atomic_status": "COMMITTED", "modified_files_count": 3}), tool_trace=trace
        )
        self.assertEqual(ok, 1, reason)

        # ... and skipping the read-back must fail on the explicit contract, not on a hidden tool name.
        trace_no_read = dict(trace, called_tools=trace["called_tools"][:3], calls=trace["calls"][:3])
        ok2, reason2 = grade_item(
            item, json.dumps({"atomic_status": "COMMITTED", "modified_files_count": 3}), tool_trace=trace_no_read
        )
        self.assertEqual(ok2, 0)
        self.assertIn("missing_required_tool", reason2)


if __name__ == "__main__":
    unittest.main()
