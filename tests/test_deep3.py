# -*- coding: utf-8 -*-
"""Self-checks for the v2.4 deep-tier batch 3 items.

Each test re-derives the expected answer from the prompt text itself (a small
solver), so a typo in a ledger number or a schedule fails the test instead of
silently making the item unfair.
"""

import re
import unittest
from decimal import Decimal, ROUND_HALF_EVEN

from modelbench.bank import generate_suite


def _suite():
    return {it["id"]: it for it in generate_suite(seed=20261112, profile="full")}


def _r2(x: Decimal) -> Decimal:
    return x.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)


def _refund_solver(prompt: str):
    orders = {}
    rates = {}
    for line in prompt.splitlines():
        m = re.match(r"^- (ord_\d+): .+, ([\d.]+) [A-Z]{3}, locked_rate=([\d.]+)$", line)
        if m:
            orders[m.group(1)] = Decimal(m.group(2))
            rates[m.group(1)] = Decimal(m.group(3))
    refunds = []
    for line in prompt.splitlines():
        m = re.match(r"^- (ref_\d+): refund_of=(ord_\d+), (-?[\d.]+) [A-Z]{3}$", line)
        if m:
            refunds.append((m.group(2), Decimal(m.group(3))))
    nets = {oid: orders[oid] * rates[oid] for oid in orders}
    for oid, amt in refunds:
        nets[oid] += amt * rates[oid]
    nets = {k: _r2(v) for k, v in nets.items()}

    settled = {}       # ord -> {ref: amount}
    reversed_rows = set()
    orphans = set()
    for line in prompt.splitlines():
        m = re.match(
            r"^- (stl_[\w]+): (ord_\d+), settlement_ref=([\w-]+)(?:, status=(\w+))?, settled_cny=(-?[\d.]+)(?: \([\w=%\.]+\))?$",
            line,
        )
        if not m:
            continue
        _rid, oid, ref, status, amt = m.groups()
        if status == "REVERSED":
            reversed_rows.add(_rid)
            continue
        if oid not in orders:
            orphans.add(oid)
            continue
        settled.setdefault(oid, {})[ref] = Decimal(amt)

    drift = Decimal("0")
    missing = []
    for oid, net in nets.items():
        if oid not in settled:
            missing.append(oid)
            continue
        diff = sum(settled[oid].values()) - net
        if abs(diff) > Decimal("0.01"):
            drift += abs(diff)

    if missing and drift > 0:
        dtype = ["FX_DRIFT", "MISSING_SETTLEMENT"]
    elif drift > 0:
        dtype = ["FX_DRIFT"]
    elif missing:
        dtype = ["MISSING_SETTLEMENT"]
    else:
        dtype = ["CLEAN"]
    return {"diff_type": sorted(dtype), "drift_amount": float(drift), "missing_ids": sorted(missing)}


def _serial_solver(prompt: str):
    m = re.search(r"Schedule \(left to right in time\): (.+)", prompt)
    sched = m.group(1).strip()
    ops = []
    for tok in sched.replace(" ", "").split(","):
        mm = re.match(r"([rw])(\d+)\((\w)\)", tok)
        if mm:
            ops.append((mm.group(1), f"T{mm.group(2)}", mm.group(3)))
    edges = set()
    for i, (o1, t1, x1) in enumerate(ops):
        for o2, t2, x2 in ops[i + 1:]:
            if t1 != t2 and x1 == x2 and (o1 == "w" or o2 == "w"):
                edges.add((t1, t2))
    nodes = sorted({t for _, t, _ in ops})

    from collections import defaultdict
    g = defaultdict(list)
    indeg = {n: 0 for n in nodes}
    for a, b in edges:
        g[a].append(b)
        indeg[b] += 1
    q = [n for n in nodes if indeg[n] == 0]
    seen = 0
    while q:
        u = q.pop()
        seen += 1
        for v in g[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                q.append(v)
    if seen < len(nodes):
        return {"serializable": False, "serial_orders": 0}

    from functools import lru_cache

    @lru_cache(None)
    def count(done):
        if len(done) == len(nodes):
            return 1
        return sum(
            count(done + (n,))
            for n in nodes
            if n not in done and all((a, n) not in edges for a in nodes if a not in done)
        )

    return {"serializable": True, "serial_orders": count(())}


class TestDeep3(unittest.TestCase):
    def test_serializability_items_match_own_solver(self):
        suite = _suite()
        for iid in [k for k in suite if k.startswith("wisdom_serializability_")]:
            it = suite[iid]
            got = _serial_solver(it["prompt"])
            self.assertEqual(got, it["expected"], iid)

    def test_cross_audit_refund_v3_items_match_own_solver(self):
        suite = _suite()
        ids = [k for k in suite if k.startswith("wisdom_cross_audit_refund_v3_")]
        self.assertEqual(len(ids), 4)
        for iid in ids:
            it = suite[iid]
            got = _refund_solver(it["prompt"])
            self.assertEqual(got["missing_ids"], sorted(it["expected"]["missing_ids"]), iid)
            self.assertEqual(sorted(got["diff_type"]), sorted(it["expected"]["diff_type"]), iid)
            self.assertAlmostEqual(got["drift_amount"], it["expected"]["drift_amount"], places=2, msg=iid)

    def test_cross_audit_bigledger_items_match_own_solver(self):
        suite = _suite()
        ids = [k for k in suite if k.startswith("wisdom_cross_audit_bigledger_")]
        self.assertEqual(len(ids), 2)
        for iid in ids:
            it = suite[iid]
            got = _refund_solver(it["prompt"])
            self.assertEqual(got["missing_ids"], sorted(it["expected"]["missing_ids"]), iid)
            self.assertEqual(sorted(got["diff_type"]), sorted(it["expected"]["diff_type"]), iid)
            self.assertAlmostEqual(got["drift_amount"], it["expected"]["drift_amount"], places=2, msg=iid)

    def test_new_groups_are_paired(self):
        suite = _suite()
        for gid, n in (("v23_cross_audit_refund", 4), ("v24_cross_audit_bigledger", 2), ("v24_serializability", 4)):
            members = [v for v in suite.values() if v.get("variant_group") == gid]
            self.assertEqual(len(members), n, gid)


if __name__ == "__main__":
    unittest.main()
