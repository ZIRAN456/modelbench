# -*- coding: utf-8 -*-
"""ModelBench v2.4 Deep-tier Batch 3: harder reconciliation with refund netting.

Why this exists (2026-12-25): the v2.3 suite is saturated for strong models
(deepseek-v4.1-flash: 67/68 items in the 2026-11-30 1-rep run), so difficulty
has to come from *depth* rather than exotic topics.  This batch deepens the
cross_audit genre with four traps that only a careful solver survives:

  * refund lines must be netted with the ORIGINAL order's locked rate, and the
    sum is rounded ONCE (ROUND_HALF_EVEN) — not line by line;
  * bank rows are retransmitted (same settlement_ref) — count once — while an
    order may legitimately be settled in several partial rows (distinct refs);
  * a diff of exactly 0.01 is inside tolerance and must NOT be reported;
  * partial-batch rounding exposes banker's rounding: 100 JPY x 0.04825 =
    4.825 -> 4.82 (not 4.83).

All four variants are grouped (v23_cross_audit_refund) so scoring is paired
all-or-nothing: a heuristic that answers "CLEAN" or "FX_DRIFT" blindly earns 0.
"""

from __future__ import annotations

import random
from typing import Any, Dict, List

_LEAD = (
    "Reconcile the internal orders table against the bank settlement ledger (all times UTC).\n"
    "Business rules:\n"
    "1) Expected CNY for an order line = amount x locked_rate, rounded to 2 decimals with ROUND_HALF_EVEN.\n"
    "2) Refund lines are negative amounts referencing an original order via refund_of=<ord_id>. "
    "They MUST use the ORIGINAL order's locked_rate. "
    "Net expected CNY for an order = round(order expected + sum(refund amounts x original rate), 2) with ROUND_HALF_EVEN; "
    "round the net total ONCE (do not round each line separately).\n"
    "3) Bank ledger rows: rows sharing the same settlement_ref are RETRANSMISSIONS of one settlement - count that settlement once. "
    "An order may also be settled in several partial rows with DIFFERENT settlement_refs - SUM those.\n"
    "4) diff = settled_sum_cny - net_expected_cny. Only |diff| > 0.01 counts as a drift; a diff of exactly 0.01 is inside tolerance. "
    "drift_amount = sum of abs(diff) over the drifting orders, rounded to 2 decimals.\n"
    "5) An order with NO bank rows at all is MISSING_SETTLEMENT: put its ord_id in missing_ids and do NOT include it in drift_amount.\n"
    "6) Allowed diff_type values strictly from [\"CLEAN\", \"FX_DRIFT\", \"MISSING_SETTLEMENT\"].\n"
    "   CLEAN is exclusive: report it ONLY when the books reconcile with zero defects. Never combine CLEAN with FX_DRIFT or MISSING_SETTLEMENT.\n"
    "7) A bank row whose status=REVERSED is void - ignore it entirely (never add it to any sum).\n"
    "8) A bank row whose ord_id does not exist in the Orders Table is an ORPHAN - ignore it entirely; an orphan is not a defect.\n"
    "Output ONLY JSON (no fences): {\"diff_type\": [<str>, ...], \"drift_amount\": <float>, \"missing_ids\": [<str>, ...]}"
)

_ORDERS = (
    "Orders Table (UTC):\n"
    "- ord_701: 2026-11-12 10:00:00 UTC, 250.00 USD, locked_rate=7.2000\n"
    "- ord_702: 2026-11-12 23:58:00 UTC, 10000.00 USD, locked_rate=7.2000\n"
    "- ord_703: 2026-11-13 09:00:00 UTC, 15001 JPY, locked_rate=0.0480\n"
    "- ord_704: 2026-11-13 10:30:00 UTC, 33.33 USD, locked_rate=7.2100\n"
    "- ord_705: 2026-11-13 11:00:00 UTC, 100 JPY, locked_rate=0.04825\n"
    "Refund lines:\n"
    "- ref_701: refund_of=ord_701, -50.00 USD\n"
)

# Bank ledger blocks per variant.  Rows are deliberately ordered so that the
# retransmission (stl_701_c) sits between the two distinct partial rows.
_LEDGER_CLEAN = (
    "- stl_701_a: ord_701, settlement_ref=SA-71, settled_cny=1000.00\n"
    "- stl_701_b: ord_701, settlement_ref=SA-72, settled_cny=440.00\n"
    "- stl_701_c: ord_701, settlement_ref=SA-71, settled_cny=1000.00\n"
    "- stl_702_a: ord_702, settlement_ref=SB-72, settled_cny=72000.00\n"
    "- stl_703_a: ord_703, settlement_ref=SC-73, settled_cny=720.05\n"
    "- stl_704_a: ord_704, settlement_ref=SD-74, settled_cny=240.31\n"
    "- stl_705_a: ord_705, settlement_ref=SE-75, settled_cny=4.82\n"
    "- stl_702_r: ord_702, settlement_ref=SB-72R, status=REVERSED, settled_cny=-72000.00\n"
    "- stl_799_a: ord_799, settlement_ref=SZ-99, settled_cny=123.45\n"
)

# FX drift: ord_702 settled at 7.2350 instead of 7.2000 (+350.00); ord_704 is
# off by exactly 0.01 which must be absorbed by tolerance (not reported).
_LEDGER_FX = (
    "- stl_701_a: ord_701, settlement_ref=SA-71, settled_cny=1000.00\n"
    "- stl_701_b: ord_701, settlement_ref=SA-72, settled_cny=440.00\n"
    "- stl_701_c: ord_701, settlement_ref=SA-71, settled_cny=1000.00\n"
    "- stl_702_a: ord_702, settlement_ref=SB-72, settled_cny=72350.00 (rate=7.2350)\n"
    "- stl_703_a: ord_703, settlement_ref=SC-73, settled_cny=720.05\n"
    "- stl_704_a: ord_704, settlement_ref=SD-74, settled_cny=240.32\n"
    "- stl_705_a: ord_705, settlement_ref=SE-75, settled_cny=4.82\n"
    "- stl_702_r: ord_702, settlement_ref=SB-72R, status=REVERSED, settled_cny=-72000.00\n"
    "- stl_799_a: ord_799, settlement_ref=SZ-99, settled_cny=123.45\n"
)

# Missing: ord_703 has no bank rows at all.
_LEDGER_MISSING = (
    "- stl_701_a: ord_701, settlement_ref=SA-71, settled_cny=1000.00\n"
    "- stl_701_b: ord_701, settlement_ref=SA-72, settled_cny=440.00\n"
    "- stl_701_c: ord_701, settlement_ref=SA-71, settled_cny=1000.00\n"
    "- stl_702_a: ord_702, settlement_ref=SB-72, settled_cny=72000.00\n"
    "- stl_704_a: ord_704, settlement_ref=SD-74, settled_cny=240.31\n"
    "- stl_705_a: ord_705, settlement_ref=SE-75, settled_cny=4.82\n"
    "- stl_702_r: ord_702, settlement_ref=SB-72R, status=REVERSED, settled_cny=-72000.00\n"
    "- stl_799_a: ord_799, settlement_ref=SZ-99, settled_cny=123.45\n"
)

_LEDGER_DUAL = (
    "- stl_701_a: ord_701, settlement_ref=SA-71, settled_cny=1000.00\n"
    "- stl_701_b: ord_701, settlement_ref=SA-72, settled_cny=440.00\n"
    "- stl_701_c: ord_701, settlement_ref=SA-71, settled_cny=1000.00\n"
    "- stl_702_a: ord_702, settlement_ref=SB-72, settled_cny=72350.00 (rate=7.2350)\n"
    "- stl_704_a: ord_704, settlement_ref=SD-74, settled_cny=240.32\n"
    "- stl_705_a: ord_705, settlement_ref=SE-75, settled_cny=4.82\n"
    "- stl_702_r: ord_702, settlement_ref=SB-72R, status=REVERSED, settled_cny=-72000.00\n"
    "- stl_799_a: ord_799, settlement_ref=SZ-99, settled_cny=123.45\n"
)


def _item(item_id: str, variant: str, ledger: str, expected: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": item_id,
        "axis": "wisdom",
        "cat": "cross_audit",
        "grader": "json_exact",
        "variant_group": "v23_cross_audit_refund",
        "variant": variant,
        "float_tol": 0.05,
        "unordered_lists": True,
        "forbid_fences": True,
        "forbid_prose": True,
        "prompt": f"{_LEAD}\n\n{_ORDERS}\nBank Settlement Ledger (UTC):\n{ledger}",
        "expected": expected,
    }




# ---------------------------------------------------------------------------
# Batch 3b — big ledger (12 orders, 30+ rows): bookkeeping errors surface here
# ---------------------------------------------------------------------------
from decimal import Decimal, ROUND_HALF_EVEN  # noqa: E402

_BIG_ORDERS = [
    ("ord_801", "2026-11-12 08:10:00 UTC", "100.00", "USD", "7.2000"),
    ("ord_802", "2026-11-12 09:05:00 UTC", "250.00", "USD", "7.1500"),
    ("ord_803", "2026-11-12 09:40:00 UTC", "15001", "JPY", "0.0480"),
    ("ord_804", "2026-11-12 10:15:00 UTC", "33.33", "USD", "7.2100"),
    ("ord_805", "2026-11-12 10:50:00 UTC", "100", "JPY", "0.04825"),
    ("ord_806", "2026-11-12 11:30:00 UTC", "1000.00", "USD", "7.1800"),
    ("ord_807", "2026-11-12 13:00:00 UTC", "123.45", "EUR", "7.8600"),
    ("ord_808", "2026-11-12 14:20:00 UTC", "500.00", "USD", "7.2000"),
    ("ord_809", "2026-11-12 15:45:00 UTC", "99.99", "USD", "7.1995"),
    ("ord_810", "2026-11-12 16:30:00 UTC", "20000", "JPY", "0.0479"),
    ("ord_811", "2026-11-12 17:05:00 UTC", "1.00", "USD", "7.2000"),
    ("ord_812", "2026-11-12 18:00:00 UTC", "42.42", "USD", "7.2121"),
]
_BIG_REFUNDS = [
    ("ref_801", "ord_801", "-20.00", "USD"),
    ("ref_807", "ord_807", "-23.45", "EUR"),
]


def _big_nets() -> Dict[str, Decimal]:
    rates = {o[0]: Decimal(o[4]) for o in _BIG_ORDERS}
    raw = {o[0]: Decimal(o[2]) * Decimal(o[4]) for o in _BIG_ORDERS}
    for _rid, oid, amt, _ccy in _BIG_REFUNDS:
        raw[oid] += Decimal(amt) * rates[oid]
    return {k: v.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN) for k, v in raw.items()}


def _big_orders_block() -> str:
    lines = ["Orders Table (UTC):"]
    for oid, ts, amt, ccy, rate in _BIG_ORDERS:
        lines.append(f"- {oid}: {ts}, {amt} {ccy}, locked_rate={rate}")
    lines.append("Refund lines:")
    for rid, oid, amt, ccy in _BIG_REFUNDS:
        lines.append(f"- {rid}: refund_of={oid}, {amt} {ccy}")
    return "\n".join(lines) + "\n"


def _big_rows(dirty: bool):
    rows = [
        ("stl_801_a", "ord_801", "S-801A", "300.00", None),
        ("stl_801_b", "ord_801", "S-801B", "276.00", None),
        ("stl_801_c", "ord_801", "S-801A", "300.00", None),   # retransmission: count once
        ("stl_802_a", "ord_802", "S-802A", "1787.50", None),
        ("stl_802_b", "ord_802", "S-802A", "1787.50", None),   # retransmission
        ("stl_803_a", "ord_803", "S-803A", "720.05", None),
        ("stl_804_a", "ord_804", "S-804A", "240.32" if dirty else "240.31", None),  # 0.01 = tolerance
        ("stl_805_a", "ord_805", "S-805A", "4.82", None),
        ("stl_806_a", "ord_806", "S-806A", "7190.00" if dirty else "7180.00", None),  # drift +10.00
        ("stl_806_r", "ord_806", "S-806R", "-7180.00", "REVERSED"),
        ("stl_807_a", "ord_807", "S-807A", "500.00", None),
        ("stl_807_b", "ord_807", "S-807B", "286.00", None),
        ("stl_808_a", "ord_808", "S-808A", "3600.00", None),
        ("stl_809_a", "ord_809", "S-809A", "719.88", None),
        ("stl_811_a", "ord_811", "S-811A", "7.20", None),
        ("stl_812_a", "ord_812", "S-812A", "305.94", None),
        ("stl_899_a", "ord_899", "S-899A", "55.55", None),     # orphan: ignore
    ]
    if not dirty:
        rows.append(("stl_810_a", "ord_810", "S-810A", "958.00", None))
    return rows


def _big_ledger_block(dirty: bool) -> str:
    lines = ["Bank Settlement Ledger (UTC):"]
    for rid, oid, ref, amt, status in _big_rows(dirty):
        if status:
            lines.append(f"- {rid}: {oid}, settlement_ref={ref}, status={status}, settled_cny={amt}")
        else:
            lines.append(f"- {rid}: {oid}, settlement_ref={ref}, settled_cny={amt}")
    return "\n".join(lines) + "\n"


def _big_items() -> List[Dict[str, Any]]:
    orders_block = _big_orders_block()
    specs = [
        ("wisdom_cross_audit_bigledger_clean", "clean", False,
         {"diff_type": ["CLEAN"], "drift_amount": 0.0, "missing_ids": []}),
        ("wisdom_cross_audit_bigledger_dirty", "dirty", True,
         {"diff_type": ["FX_DRIFT", "MISSING_SETTLEMENT"], "drift_amount": 10.0, "missing_ids": ["ord_810"]}),
    ]
    out = []
    for item_id, variant, dirty, expected in specs:
        out.append({
            "id": item_id,
            "axis": "wisdom",
            "cat": "cross_audit",
            "grader": "json_exact",
            "variant_group": "v24_cross_audit_bigledger",
            "variant": variant,
            "float_tol": 0.05,
            "unordered_lists": True,
            "forbid_fences": True,
            "forbid_prose": True,
            "prompt": f"{_LEAD}\n\n{orders_block}\n{_big_ledger_block(dirty)}",
            "expected": expected,
        })
    return out




# ---------------------------------------------------------------------------
# Batch 3c — conflict-serializability scheduling puzzles (count topo orders)
# ---------------------------------------------------------------------------
_SERIAL_LEAD = (
    "A database scheduler interleaves operations of transactions T1..T4 on items w, x, y, z.\n"
    "Notation: rN(item) = transaction N reads the item; wN(item) = transaction N writes the item.\n"
    "Definitions:\n"
    "- Two operations CONFLICT when they belong to DIFFERENT transactions, touch the SAME item, and at least one of them is a write.\n"
    "- Precedence graph: for every conflicting pair, add an edge from the transaction of the earlier operation to the transaction of the later one "
    "(duplicate ordered pairs collapse into one edge).\n"
    "- The schedule is conflict-serializable iff this graph is acyclic.\n"
    "- The number of conflict-equivalent serial orders = the number of topological orderings of the precedence graph (0 when the graph has a cycle).\n"
)
_SERIAL_SCHEDULES = [
    ("unique", "w2(w), w3(y), w3(x), r4(w), w1(x), r2(x), r4(w), w1(y)", True, 1),
    ("multi4", "w1(z), w3(x), w4(y), r4(w), r3(y), r2(w), r2(x), r1(w)", True, 4),
    ("multi12", "w1(x), w2(w), r2(z), r4(z), w3(w), r4(z), r3(y), r1(y), w3(w)", True, 12),
    ("cycle", "r4(w), w1(w), w4(z), w2(y), w2(w), w3(x), r1(y), w3(z)", False, 0),
]


def _serial_items() -> List[Dict[str, Any]]:
    out = []
    for variant, sched, ok, cnt in _SERIAL_SCHEDULES:
        out.append({
            "id": f"wisdom_serializability_{variant}",
            "axis": "wisdom",
            "cat": "serializability",
            "grader": "json_exact",
            "variant_group": "v24_serializability",
            "variant": variant,
            "forbid_fences": True,
            "forbid_prose": True,
            "prompt": f"{_SERIAL_LEAD}Schedule (left to right in time): {sched}\n"
                      "Output ONLY JSON (no fences): {\"serializable\": <bool>, \"serial_orders\": <int>}",
            "expected": {"serializable": ok, "serial_orders": cnt},
        })
    return out


def make_batch3_deep_items(
    rng: random.Random, full: bool, tools_spec: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Return the v2.4 batch-3 deep items (same items in quick and full)."""
    del rng, tools_spec  # static, deterministic items — no randomness consumed
    return _big_items() + _serial_items() + [
        _item(
            "wisdom_cross_audit_refund_v3_clean",
            "clean",
            _LEDGER_CLEAN,
            {"diff_type": ["CLEAN"], "drift_amount": 0.0, "missing_ids": []},
        ),
        _item(
            "wisdom_cross_audit_refund_v3_fx",
            "fx_only",
            _LEDGER_FX,
            {"diff_type": ["FX_DRIFT"], "drift_amount": 350.0, "missing_ids": []},
        ),
        _item(
            "wisdom_cross_audit_refund_v3_missing",
            "missing_only",
            _LEDGER_MISSING,
            {"diff_type": ["MISSING_SETTLEMENT"], "drift_amount": 0.0, "missing_ids": ["ord_703"]},
        ),
        _item(
            "wisdom_cross_audit_refund_v3_dual",
            "dual_defect",
            _LEDGER_DUAL,
            {"diff_type": ["FX_DRIFT", "MISSING_SETTLEMENT"], "drift_amount": 350.0, "missing_ids": ["ord_703"]},
        ),
    ]
