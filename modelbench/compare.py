# -*- coding: utf-8 -*-
"""Same-day candidate-vs-control replacement decision.

The benchmark's core question is not "what score did this model get?" but
"should we replace the incumbent with it, today?"  Historical baselines are
unreliable because providers can silently roll new weights under the same model
ID.  This module compares a candidate and a control that were executed in the
same batch, with arms interleaved at (item, rep) granularity by ``runner``.

Primary decision statistics are paired at scoring-unit level (variant groups
collapse to one unit), with a cluster bootstrap over units.  Repeated reps are
treated as repeated measurements, not independent samples.
"""

from __future__ import annotations

import json
import math
import os
import random
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .report import analyze_model
from .scoring import units_from_suite


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _pct(value: Optional[float], digits: int = 1) -> str:
    if value is None:
        return "N/A"
    return f"{value * 100:.{digits}f}%"


def _pp(value: Optional[float], digits: int = 1) -> str:
    if value is None:
        return "N/A"
    return f"{value * 100:+.{digits}f}pp"


def _bootstrap_ci(values: Sequence[float], seed: int = 20261112, iters: int = 2000) -> Tuple[float, float]:
    """Cluster bootstrap over scoring units (the unit is the sampling unit)."""
    if not values:
        return 0.0, 0.0
    rng = random.Random(seed)
    n = len(values)
    means: List[float] = []
    for _ in range(iters):
        means.append(sum(values[rng.randrange(n)] for _ in range(n)) / n)
    means.sort()
    lo = means[max(0, int(0.025 * iters) - 1)]
    hi = means[min(iters - 1, int(0.975 * iters))]
    return lo, hi


def _mcnemar_exact(b: int, c: int) -> float:
    """Two-sided exact McNemar p-value for discordant pairs b/c."""
    n = b + c
    if n == 0:
        return 1.0
    probs = [math.comb(n, i) * (0.5 ** n) for i in range(n + 1)]
    observed = probs[min(b, c)]
    # Sum all outcomes at least as extreme as the observed smaller tail.
    p = sum(prob for prob in probs if prob <= observed + 1e-15)
    return min(1.0, p)


def _collect_unit_results(records: Iterable[Dict[str, Any]], suite: Iterable[Dict[str, Any]]):
    meta = units_from_suite(suite)
    raw: Dict[str, Dict[str, Dict[int, List[Dict[str, Any]]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(list))
    )
    for rec in records:
        unit = rec.get("variant_group") or rec["item_id"]
        if unit not in meta:
            continue
        raw[rec["model"]][unit][int(rec.get("rep", 1))].append(rec)

    results: Dict[str, Dict[str, Dict[int, bool]]] = {}
    for model, units in raw.items():
        results[model] = {}
        for unit, reps in units.items():
            expected = set(meta[unit]["variants"])
            rep_pass: Dict[int, bool] = {}
            for rep, rows in reps.items():
                seen = {r["item_id"] for r in rows}
                rep_pass[rep] = bool(rows) and expected <= seen and all(bool(r.get("passed")) for r in rows)
            results[model][unit] = rep_pass
    return meta, results


def _summarize(
    records: List[Dict[str, Any]],
    meta: Dict[str, Dict[str, Any]],
    unit_results: Dict[str, Dict[int, bool]],
    reps: int,
) -> Dict[str, Any]:
    stats = analyze_model(records) if records else {}
    unit_scores: Dict[str, float] = {}
    incomplete: List[str] = []
    for unit in meta:
        rp = unit_results.get(unit, {})
        vals: List[float] = []
        complete = True
        for rep in range(1, reps + 1):
            if rep in rp:
                vals.append(1.0 if rp[rep] else 0.0)
            else:
                vals.append(0.0)
                complete = False
        unit_scores[unit] = _mean(vals)
        if not complete:
            incomplete.append(unit)

    axis_values: Dict[str, List[float]] = defaultdict(list)
    cat_values: Dict[str, List[float]] = defaultdict(list)
    for unit, score in unit_scores.items():
        axis_values[meta[unit]["axis"]].append(score)
        cat_values[meta[unit]["cat"]].append(score)

    complete_units = [u for u in meta if u not in incomplete]
    flips = 0
    for unit in complete_units:
        rp = unit_results.get(unit, {})
        vals = [bool(rp.get(rep)) for rep in range(1, reps + 1) if rep in rp]
        if len(vals) >= 2 and any(vals) and not all(vals):
            flips += 1
    flip_rate = flips / len(complete_units) if complete_units else 0.0

    raw_pass = sum(int(r.get("passed")) for r in records) / len(records) if records else 0.0
    return {
        "n_records": len(records),
        "n_units": len(unit_scores),
        "incomplete_units": sorted(incomplete),
        "unit_scores": unit_scores,
        "overall": _mean(list(unit_scores.values())),
        "axis_scores": {ax: _mean(vals) for ax, vals in axis_values.items()},
        "cat_scores": {cat: _mean(vals) for cat, vals in cat_values.items()},
        "raw_pass": raw_pass,
        "flip_rate": flip_rate,
        "prompt_drop": float(stats.get("prompt_drop") or 0.0),
        "stress_drop": float(stats.get("stress_drop") or 0.0),
        "think_ratio": float(stats.get("think_ratio") or 0.0),
        "p50": float(stats.get("total_p50") or 0.0),
        "p95": float(stats.get("total_p95") or 0.0),
        "comp_tokens": int(stats.get("comp_tokens") or 0),
        "reasoning_tokens": int(stats.get("reas_tokens") or 0),
        "faults": dict(stats.get("faults") or {}),
        "tags": list(stats.get("tags") or []),
    }


def compare_records(
    records: Iterable[Dict[str, Any]],
    suite: Iterable[Dict[str, Any]],
    candidate: str,
    control: str,
    *,
    reps: int = 3,
    focus: str = "overall",
    margin_overall: float = 2.0,
    margin_focus: float = 3.0,
    max_flip: float = 0.08,
    max_prompt_drop: float = 0.15,
    max_p50_ratio: float = 1.25,
    seed: int = 20261112,
) -> Dict[str, Any]:
    records = list(records)
    meta, unit_results = _collect_unit_results(records, suite)
    cand_records = [r for r in records if r.get("model") == candidate]
    ctrl_records = [r for r in records if r.get("model") == control]
    if not cand_records or not ctrl_records:
        raise ValueError(f"Missing records for candidate={candidate!r} or control={control!r}")

    cand = _summarize(cand_records, meta, unit_results.get(candidate, {}), reps)
    ctrl = _summarize(ctrl_records, meta, unit_results.get(control, {}), reps)

    deltas = {unit: cand["unit_scores"][unit] - ctrl["unit_scores"][unit] for unit in meta}
    delta = _mean(list(deltas.values()))
    delta_ci = _bootstrap_ci(list(deltas.values()), seed=seed)

    axis_delta: Dict[str, List[float]] = defaultdict(list)
    cat_delta: Dict[str, List[float]] = defaultdict(list)
    for unit, d in deltas.items():
        axis_delta[meta[unit]["axis"]].append(d)
        cat_delta[meta[unit]["cat"]].append(d)
    axis_delta_mean = {ax: _mean(vals) for ax, vals in axis_delta.items()}
    cat_delta_mean = {cat: _mean(vals) for cat, vals in cat_delta.items()}

    if focus == "overall":
        focus_units = list(meta.keys())
        focus_label = "总分"
    else:
        focus_units = [u for u in meta if meta[u]["axis"] == focus]
        focus_label = "审慎轴" if focus == "wisdom" else ("执行轴" if focus == "exec" else focus)
        if not focus_units:
            raise ValueError(f"focus axis {focus!r} has no scoring units in the selected suite/categories")
    focus_delta = _mean([deltas[u] for u in focus_units])
    focus_ci = _bootstrap_ci([deltas[u] for u in focus_units], seed=seed + 1)

    wins = sum(1 for u in meta if cand["unit_scores"][u] > ctrl["unit_scores"][u] + 1e-12)
    losses = sum(1 for u in meta if cand["unit_scores"][u] < ctrl["unit_scores"][u] - 1e-12)
    ties = len(meta) - wins - losses

    b = c = 0
    for unit in meta:
        cand_all = cand["unit_scores"][unit] >= 1.0 - 1e-12
        ctrl_all = ctrl["unit_scores"][unit] >= 1.0 - 1e-12
        if cand_all and not ctrl_all:
            b += 1
        elif ctrl_all and not cand_all:
            c += 1
    mcnemar_p = _mcnemar_exact(b, c)

    regressions = [(cat, d) for cat, d in cat_delta_mean.items() if d < 0]
    worst_regression = min(regressions, key=lambda kv: kv[1]) if regressions else ("-", 0.0)

    reasons: List[str] = []
    hard_no = False
    if candidate == control:
        decision = "同模型"
        reasons.append("候选与对照是同一个模型，只用于链路自检。")
        hard_no = True
    else:
        if cand["incomplete_units"] or ctrl["incomplete_units"]:
            reasons.append(
                f"存在未完成计分单位：候选 {len(cand['incomplete_units'])}、对照 {len(ctrl['incomplete_units'])}。"
            )
        if delta_ci[1] < 0:
            hard_no = True
            reasons.append(f"整体配对 CI 上限 {delta_ci[1] * 100:+.1f}pp < 0，明确更差。")
        if focus != "overall" and focus_delta < -margin_focus / 100.0 and focus_ci[1] < 0:
            hard_no = True
            reasons.append(
                f"{focus_label}配对差 {focus_delta * 100:+.1f}pp，CI 上限 {focus_ci[1] * 100:+.1f}pp < 0，显著退步。"
            )
        if reps >= 2 and cand["flip_rate"] > max_flip and cand["flip_rate"] > ctrl["flip_rate"] + 0.02:
            hard_no = True
            reasons.append(f"候选翻转率 {cand['flip_rate'] * 100:.0f}% > {max_flip * 100:.0f}% 且高于对照。")
        if cand["prompt_drop"] > max_prompt_drop and cand["prompt_drop"] > ctrl["prompt_drop"] + 0.05:
            hard_no = True
            reasons.append(f"候选口语跌 {cand['prompt_drop'] * 100:.0f}% > {max_prompt_drop * 100:.0f}% 且高于对照。")
        if ctrl["p50"] > 0 and cand["p50"] > ctrl["p50"] * max_p50_ratio and cand["p50"] > 10:
            hard_no = True
            reasons.append(
                f"候选 P50 {cand['p50']:.1f}s > 对照 {ctrl['p50']:.1f}s × {max_p50_ratio:.2f}。"
            )
        if cand["think_ratio"] > 8.0 and cand["think_ratio"] > ctrl["think_ratio"] * 1.25:
            hard_no = True
            reasons.append(
                f"候选膨胀比 {cand['think_ratio']:.2f}x > 对照 {ctrl['think_ratio']:.2f}x × 1.25。"
            )

        benefit = (
            delta > 0.005
            or (ctrl["p50"] > 0 and cand["p50"] < ctrl["p50"] * 0.95)
            or (ctrl["comp_tokens"] > 0 and cand["comp_tokens"] < ctrl["comp_tokens"] * 0.90)
            or (ctrl["think_ratio"] > 0 and cand["think_ratio"] < ctrl["think_ratio"] * 0.80)
        )
        non_inferior = (
            delta_ci[0] > -margin_overall / 100.0
            and focus_ci[0] > -margin_focus / 100.0
        )
        superior = delta_ci[0] > 0 and focus_ci[0] > -margin_focus / 100.0

        if hard_no:
            decision = "不建议替换"
        elif cand["incomplete_units"] or ctrl["incomplete_units"]:
            decision = "需要更多数据"
        elif reps < 2:
            decision = "需要更多数据"
            reasons.append("reps < 2，无法判断翻转率与稳定性；正式替换至少 2 reps（建议 3）。")
        elif superior:
            decision = "建议替换（能力更优）"
        elif non_inferior and benefit:
            decision = "建议替换（非劣且有收益）"
        elif non_inferior:
            decision = "不建议替换（非劣但无收益）"
        else:
            decision = "需要更多数据"
            reasons.append(
                f"配对差 {delta * 100:+.1f}pp，CI [{delta_ci[0] * 100:+.1f}, {delta_ci[1] * 100:+.1f}]pp，"
                "未达到非劣效/优势门槛。"
            )

    return {
        "candidate": candidate,
        "control": control,
        "focus": focus,
        "focus_label": focus_label,
        "reps": reps,
        "decision": decision,
        "reasons": reasons,
        "candidate_summary": cand,
        "control_summary": ctrl,
        "delta": delta,
        "delta_ci": {"lo": delta_ci[0], "hi": delta_ci[1]},
        "focus_delta": focus_delta,
        "focus_ci": {"lo": focus_ci[0], "hi": focus_ci[1]},
        "axis_delta": axis_delta_mean,
        "cat_delta": cat_delta_mean,
        "worst_regression": {"cat": worst_regression[0], "delta": worst_regression[1]},
        "win_loss_tie": {"win": wins, "loss": losses, "tie": ties},
        "mcnemar": {"b": b, "c": c, "p": mcnemar_p},
        "thresholds": {
            "margin_overall_pp": margin_overall,
            "margin_focus_pp": margin_focus,
            "max_flip": max_flip,
            "max_prompt_drop": max_prompt_drop,
            "max_p50_ratio": max_p50_ratio,
        },
    }


def format_decision(result: Dict[str, Any]) -> str:
    cand = result["candidate_summary"]
    ctrl = result["control_summary"]
    lines = [
        "替换评审决策单 (同日对照 / 配对检验)",
        "-" * 116,
        f"候选: {result['candidate']}",
        f"对照: {result['control']}",
        f"重点轴: {result['focus_label']} | reps={result['reps']} | 计分单位={cand['n_units']}",
        "-" * 116,
        f"{'指标':20s} {'候选':>10s} {'对照':>10s} {'差值':>10s} {'95%CI':>24s}",
    ]

    def row(label: str, cv: float, tv: float, delta: float, ci: Optional[Tuple[float, float]] = None):
        ci_s = f"[{ci[0]*100:+.1f}, {ci[1]*100:+.1f}]pp" if ci else ""
        lines.append(f"{label:20s} {_pct(cv):>10s} {_pct(tv):>10s} {_pp(delta):>10s} {ci_s:>24s}")

    row("配对总分", cand["overall"], ctrl["overall"], result["delta"], (result["delta_ci"]["lo"], result["delta_ci"]["hi"]))
    for axis, label in (("wisdom", "审慎轴"), ("exec", "执行轴")):
        if axis in cand["axis_scores"] or axis in ctrl["axis_scores"]:
            cv = cand["axis_scores"].get(axis, 0.0)
            tv = ctrl["axis_scores"].get(axis, 0.0)
            ci = None
            if result["focus"] == axis:
                ci = (result["focus_ci"]["lo"], result["focus_ci"]["hi"])
            row(label, cv, tv, cv - tv, ci)

    lines.append(
        f"{'翻转率':20s} {cand['flip_rate']*100:9.0f}% {ctrl['flip_rate']*100:9.0f}% "
        f"{(cand['flip_rate']-ctrl['flip_rate'])*100:+9.0f}pp"
    )
    lines.append(
        f"{'口语跌':20s} {cand['prompt_drop']*100:9.0f}% {ctrl['prompt_drop']*100:9.0f}% "
        f"{(cand['prompt_drop']-ctrl['prompt_drop'])*100:+9.0f}pp"
    )
    lines.append(
        f"{'P50 / P95 (秒)':20s} {cand['p50']:6.1f}/{cand['p95']:<5.1f} {ctrl['p50']:6.1f}/{ctrl['p95']:<5.1f}"
    )
    lines.append(f"{'膨胀比':20s} {cand['think_ratio']:9.2f}x {ctrl['think_ratio']:8.2f}x")
    lines.append(
        f"{'完成/记录':20s} {cand['n_records']:9d} {ctrl['n_records']:9d}"
    )
    flt_c = cand["faults"]
    flt_t = ctrl["faults"]

    def faults_str(flt: Dict[str, int]) -> str:
        return (
            f"trunc={flt.get('truncated',0)} empty={flt.get('empty',0)} "
            f"loop={flt.get('tool_loop',0)} trans={flt.get('transport',0)} "
            f"api={flt.get('api_error',0)} grader={flt.get('grader_error',0)}"
        )

    lines.append(f"{'故障(候选)':20s} {faults_str(flt_c)}")
    lines.append(f"{'故障(对照)':20s} {faults_str(flt_t)}")
    wlt = result["win_loss_tie"]
    lines.append(f"{'成对单位胜/负/平':20s} {wlt['win']} / {wlt['loss']} / {wlt['tie']}")
    lines.append(
        f"{'McNemar':20s} b={result['mcnemar']['b']} c={result['mcnemar']['c']} "
        f"p={result['mcnemar']['p']:.4f}"
    )
    wr = result["worst_regression"]
    if wr["cat"] == "-":
        lines.append(f"{'最大分类退步':20s} 无")
    else:
        lines.append(f"{'最大分类退步':20s} {wr['cat']} {_pp(wr['delta'])}")
    lines.append("-" * 116)
    lines.append(f"结论: {result['decision']}")
    for reason in result["reasons"]:
        lines.append(f"  - {reason}")
    if result["focus"] != "overall":
        lines.append(
            f"门槛: 总分非劣边际 -{result['thresholds']['margin_overall_pp']:.1f}pp；"
            f"重点轴非劣边际 -{result['thresholds']['margin_focus_pp']:.1f}pp。"
        )
    lines.append(
        "提醒: 本单只回答能力/稳定性/延迟；积分成本、供应商稳定性、合规与回滚风险需另行核对。"
    )
    return "\n".join(lines)


def write_decision(result: Dict[str, Any], out_path: str) -> Tuple[str, str]:
    base = os.path.splitext(os.path.abspath(out_path))[0]
    md_path = base + "_decision.md"
    json_path = base + "_decision.json"
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(format_decision(result) + "\n")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    return md_path, json_path
