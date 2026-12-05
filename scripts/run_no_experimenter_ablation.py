"""
No-Experimenter Multi-Agent Ablation (MAO Proxy, N=984 or subset).

Runs the full Multi-Agent + Two-Axis KG + Hybrid RAG pipeline (`Analyst` + `Modeler`),
but DISABLES the `Experimenter` feedback & self-correction loop:
- `max_agent_retries = 0` (single-pass Modeler output, no retry on XSD/simulation error)
- `ExperimenterAgent.experiment` runs passively ONLY to log `xsd_valid`, `simulation_success`,
  and `token_preservation_rate`, then forces `passed=True, failures=()` so zero feedback
  is sent to `Modeler` or `Analyst.re_evaluate_after_simulation`.

This isolates the exact value of the formal Experimenter verification loop (XSD + Petri Net).
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

project_root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(project_root / "src"))

from bpmn_adapt.agents.experimenter import ExperimenterAgent
from bpmn_adapt.evaluation.benchmark_runner import BenchmarkRunner
from bpmn_adapt.providers.manager import ProviderManager
from bpmn_adapt.retrieval.knowledge_graph import BPMNKnowledgeGraphService


def compute_live_metrics(tests_file: Path) -> dict[str, float | int]:
    if not tests_file.is_file():
        return {"total": 0, "correct": 0, "acc": 0.0, "prec": 0.0, "rec": 0.0, "f1": 0.0, "tp": 0, "fp": 0, "tn": 0, "fn": 0, "xsd_valid_rate": 0.0, "sim_success_rate": 0.0}
    lines = [line.strip() for line in tests_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    total = len(lines)
    correct = tp = fp = tn = fn = 0
    xsd_checked = xsd_ok = sim_checked = sim_ok = 0
    lats: list[float] = []
    for l in lines:
        try:
            r = json.loads(l)
        except Exception:
            continue
        gt = (r.get("ground_truth_decision") or r.get("ground_truth") or "").strip().upper()
        pred = (r.get("decision") or r.get("prediction") or "").strip().upper()
        if pred == gt:
            correct += 1
        if pred == "APPROVE" and gt == "APPROVE":
            tp += 1
        elif pred == "APPROVE" and gt == "REJECT":
            fp += 1
        elif pred == "REJECT" and gt == "REJECT":
            tn += 1
        elif pred == "REJECT" and gt == "APPROVE":
            fn += 1
        if r.get("xsd_valid") is not None:
            xsd_checked += 1
            if r.get("xsd_valid") is True:
                xsd_ok += 1
        if r.get("simulation_success") is not None:
            sim_checked += 1
            if r.get("simulation_success") is True:
                sim_ok += 1
        if isinstance(r.get("latency_s"), (int, float)):
            lats.append(float(r["latency_s"]))

    acc = (correct / total * 100) if total else 0.0
    prec = (tp / (tp + fp) * 100) if (tp + fp) else 0.0
    rec = (tp / (tp + fn) * 100) if (tp + fn) else 0.0
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
    avg_lat = (sum(lats) / len(lats)) if lats else 0.0
    return {
        "total": total,
        "correct": correct,
        "acc": round(acc, 2),
        "prec": round(prec, 2),
        "rec": round(rec, 2),
        "f1": round(f1, 2),
        "tp": tp,
        "tn": tn,
        "fp": fp,
        "fn": fn,
        "xsd_valid_rate": round((xsd_ok / xsd_checked * 100) if xsd_checked else 0.0, 2),
        "sim_success_rate": round((sim_ok / sim_checked * 100) if sim_checked else 0.0, 2),
        "avg_latency_s": round(avg_lat, 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="No-Experimenter Multi-Agent Ablation (MAO Proxy)")
    parser.add_argument("--limit-datasets", type=int, default=0, help="0 = all 82 datasets (984 scenarios); e.g. 10 = 120 scenarios")
    args = parser.parse_args()

    # Monkey-patch ExperimenterAgent.experiment to passive-audit mode (no feedback, no rejection)
    orig_experiment = ExperimenterAgent.experiment

    def passive_experiment(self, *exp_args, **exp_kwargs):
        report = orig_experiment(self, *exp_args, **exp_kwargs)
        return dataclasses.replace(report, passed=True, failures=())

    ExperimenterAgent.experiment = passive_experiment  # type: ignore[method-assign]

    kg = BPMNKnowledgeGraphService()
    if not kg.connect():
        raise RuntimeError("Could not connect to Neo4j. Is the container running?")
    kg.close()
    print("Neo4j Knowledge Graph connected.", flush=True)

    mgr = ProviderManager(project_root / "providers.json")
    um_test = mgr.test("um-llm1-gemma4")
    if um_test.get("status") != "OK":
        raise RuntimeError(f"UM LLM1 offline: {um_test.get('error')}")
    print(f"UM LLM1 Status: OK | Latency: {um_test.get('latency')}s", flush=True)

    dataset_root = project_root / "dataset"
    ds_filter = None
    if args.limit_datasets > 0:
        all_ds = sorted([d.name for d in dataset_root.iterdir() if d.is_dir() and not d.name.startswith(".")])
        step = max(1, len(all_ds) // args.limit_datasets)
        ds_filter = [all_ds[i * step] for i in range(args.limit_datasets)]
        out_dir = project_root / "experiments" / f"ablation_no_experimenter_{args.limit_datasets}proc"
    else:
        out_dir = project_root / "experiments" / "ablation_no_experimenter_984"

    out_dir.mkdir(parents=True, exist_ok=True)
    tests_file = out_dir / "tests.jsonl"
    progress_file = out_dir / "live_progress.json"
    last_reported = 0
    t_start = time.time()

    def on_progress(completed: int, total: int, msg: str, **kwargs):
        nonlocal last_reported
        if (completed % 50 == 0 or completed == total) and completed > last_reported:
            last_reported = completed
            m = compute_live_metrics(tests_file)
            elapsed_s = time.time() - t_start
            avg_s = m["avg_latency_s"] or (elapsed_s / max(1, completed))
            rem_s = max(0, total - completed) * avg_s
            eta_clock = (datetime.now() + timedelta(seconds=rem_s)).strftime("%Y-%m-%d %H:%M:%S")
            m.update({
                "completed": completed,
                "target_total": total,
                "progress_pct": round(completed / total * 100, 1) if total else 0.0,
                "elapsed_min": round(elapsed_s / 60, 1),
                "eta_min": round(rem_s / 60, 1),
                "eta_clock": eta_clock,
            })
            progress_file.write_text(json.dumps(m, indent=2, ensure_ascii=False), encoding="utf-8")
            print("\n" + "=" * 78, flush=True)
            print(f"[NO-EXPERIMENTER ABLATION: {completed} / {total} ({m['progress_pct']}%)]", flush=True)
            print(f"Acc: {m['acc']:.2f}% | Prec: {m['prec']:.2f}% | Rec: {m['rec']:.2f}% | F1: {m['f1']:.2f}%", flush=True)
            print(f"TP={m['tp']} | TN={m['tn']} | FP={m['fp']} | FN={m['fn']} | XSD={m['xsd_valid_rate']}% | Sim={m['sim_success_rate']}%", flush=True)
            print(f"Avg: {avg_s:.2f}s/test | ETA: {m['eta_min']}m (~{eta_clock})", flush=True)
            print("=" * 78 + "\n", flush=True)

    runner = BenchmarkRunner(
        dataset_root=dataset_root,
        provider="um-llm1-gemma4",
        request_types=["REMOVE", "ADD"],
        repetitions=1,
        output_dir=out_dir,
        screenshot_strategy="NONE",
        enable_kg=True,
        enable_rag=True,
        datasets=ds_filter,
        resume=True,
        manager=mgr,
        on_progress=on_progress,
    )
    runner.run()

    final_m = compute_live_metrics(tests_file)
    (out_dir / "phase_summary.json").write_text(json.dumps(final_m, indent=2, ensure_ascii=False), encoding="utf-8")
    print("NO-EXPERIMENTER ABLATION COMPLETED!", flush=True)


if __name__ == "__main__":
    main()
