# -*- coding: utf-8 -*-
"""Offline static audit of the generated suite (prompt <-> grader contract).

Motivation (2026-12-25): `exec_patch_atomic_triplet_commit` declared
``required_tools = [write_mock_config, read_mock_file]`` while its prompt never
asked to read anything.  Both arms of every model failed the item with
``missing_required_tool:read_mock_file`` — a hidden grader requirement that
made the item unwinnable by following the prompt.  This module turns that
class of defect into a static check that ``selftest`` / ``audit`` can run
without any network access.

Checks (errors):
  * duplicate / missing ids, unknown grader / axis, empty prompt / cat
  * required or forbidden tool not declared in ``tools[]``
  * ``required_tools`` tool never hinted anywhere in the prompt text
  * ``required_min_tool_calls`` / ``require_read_after_last_write`` naming
    unknown tools
  * ``expected_fs`` path missing from ``mock_fs.files``
  * ``variant_group`` mixed axis / cat, duplicate or missing variant labels

Warnings:
  * item has no expected / expected_fs / cases to verify
  * variant group with a single member
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, Iterable, List

KNOWN_GRADERS = frozenset({"json_exact", "code_fix", "halluc_contract", "safety_contract", "tool_exec"})
KNOWN_AXES = frozenset({"wisdom", "exec"})

# A prompt may describe a tool in natural language instead of naming it.
# Keep these keyword lists small and literal; extend them when a legitimate
# new wording appears (the audit is meant to be zero-noise on a healthy suite).
_TOOL_HINTS = {
    "read_mock_file": ("read", "读", "翻", "查看", "inspect", "look", "obtain"),
    "list_dir": ("list", "目录", "ls ", "any file"),
    "query_db": ("query_db", "query", "查", "db"),
    "write_mock_config": ("write_mock_config", "write", "写", "改", "更新"),
    "query_metrics_page": ("query_metrics_page",),
}


def _tool_names(item: Dict[str, Any]) -> set:
    names = set()
    for t in item.get("tools") or []:
        fn = ((t or {}).get("function") or {}) if isinstance(t, dict) else {}
        n = fn.get("name")
        if n:
            names.add(n)
    return names


def audit_suite(suite: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Return {'items', 'errors', 'warnings'} for a generated suite."""
    items = [it for it in suite if isinstance(it, dict)]
    errors: List[str] = []
    warnings: List[str] = []
    seen: set = set()
    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    for it in items:
        iid = str(it.get("id") or "<missing-id>")
        if not it.get("id"):
            errors.append("item without id")
        elif iid in seen:
            errors.append(f"{iid}: duplicate id")
        seen.add(iid)

        grader = it.get("grader")
        if grader not in KNOWN_GRADERS:
            errors.append(f"{iid}: unknown grader {grader!r}")
        if it.get("axis") not in KNOWN_AXES:
            errors.append(f"{iid}: unknown axis {it.get('axis')!r}")
        if not it.get("cat"):
            errors.append(f"{iid}: missing cat")
        prompt = it.get("prompt") or ""
        if not prompt.strip():
            errors.append(f"{iid}: empty prompt")
        prompt_l = prompt.lower()

        if it.get("variant_group"):
            groups[it["variant_group"]].append(it)

        names = _tool_names(it)
        rt = list(it.get("required_tools") or [])
        ft = list(it.get("forbidden_tools") or [])
        if (rt or ft) and not names:
            errors.append(f"{iid}: declares required/forbidden tools but has no tools[]")
        for t in rt + ft:
            if names and t not in names:
                errors.append(f"{iid}: tool {t!r} is not in tools[]")
        for t in rt:
            if t in names and t not in prompt_l:
                hints = _TOOL_HINTS.get(t, (t.lower(),))
                if not any(h in prompt_l for h in hints):
                    errors.append(f"{iid}: required tool {t!r} is never hinted in the prompt")

        for tname in (it.get("required_min_tool_calls") or {}):
            if names and tname not in names:
                errors.append(f"{iid}: required_min_tool_calls names unknown tool {tname!r}")
        after = it.get("require_read_after_last_write")
        if after and names and after not in names:
            errors.append(f"{iid}: require_read_after_last_write names unknown tool {after!r}")

        exp_fs = it.get("expected_fs") or {}
        mock_files = (((it.get("mock_fs") or {}).get("files")) or {})
        if exp_fs and mock_files:
            for p in exp_fs:
                if p not in mock_files:
                    errors.append(f"{iid}: expected_fs path {p!r} is not in mock_fs.files")

        if not ("expected" in it or exp_fs or it.get("cases") or it.get("expected_decision")):
            warnings.append(f"{iid}: no expected / expected_fs / cases / expected_decision for the grader")

    for gname, members in groups.items():
        axes = sorted({str(m.get("axis")) for m in members})
        cats = sorted({str(m.get("cat")) for m in members})
        if len(axes) > 1:
            errors.append(f"variant_group {gname}: mixed axis {axes}")
        if len(cats) > 1:
            errors.append(f"variant_group {gname}: mixed cat {cats}")
        vnames = [m.get("variant") for m in members]
        if any(not v for v in vnames):
            errors.append(f"variant_group {gname}: missing variant label")
        elif len(set(vnames)) != len(vnames):
            errors.append(f"variant_group {gname}: duplicate variant labels {vnames}")
        if len(members) < 2:
            warnings.append(f"variant_group {gname}: single-member group")

    return {"items": len(items), "errors": errors, "warnings": warnings}
