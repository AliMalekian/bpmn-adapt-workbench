"""
Blind / Context-Free LLM Ablation Baseline (N=984 scenarios across 82 processes).

Evaluates the raw LLM (`um-llm1-gemma4`) with ZERO organizational context:
- NO Resources.txt (personnel, equipment, budgets, SLAs)
- NO Rules.txt (regulatory & compliance policies)
- NO states.txt (runtime token execution state)
- NO Neo4j Knowledge Graph
- NO Vector RAG exemplars
- NO Experimenter simulation / formal Petri net / XSD feedback loop

The model sees ONLY the BPMN 2.0 XML model and the user's adaptation request.
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

project_root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(project_root / "src"))

from bpmn_adapt.evaluation.benchmark_runner import BenchmarkRunner
from bpmn_adapt.ingestion.discovery import ingest_folder
from bpmn_adapt.providers.manager import ProviderManager

SYSTEM_PROMPT = (
    "You are a BPMN 2.0 process modeling assistant. "
    "Given a BPMN 2.0 process model (XML) and a requested process modification (ADD or REMOVE), "
    "evaluate whether the modification is logically and structurally reasonable for this business process.\n"
    "You must respond with ONLY a valid JSON object (no markdown fences) containing:\n"
    '  "decision": "APPROVE" or "REJECT",\n'
    '  "reason": "brief justification"\n'
)


def compute_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(records)
    tp = fp = tn = fn = correct = 0
    latencies: list[float] = []
    for r in records:
        gt = (r.get("ground_truth_decision") or "").strip().upper()
        pred = (r.get("decision") or "").strip().upper()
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
        if isinstance(r.get("latency_s"), (int, float)):
            latencies.append(float(r["latency_s"]))

    acc = (correct / total * 100.0) if total else 0.0
    prec = (tp / (tp + fp) * 100.0) if (tp + fp) else 0.0
    rec = (tp / (tp + fn) * 100.0) if (tp + fn) else 0.0
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
    avg_lat = (sum(latencies) / len(latencies)) if latencies else 0.0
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
        "avg_latency_s": round(avg_lat, 2),
    }


def extract_decision(resp: dict[str, Any]) -> tuple[str, str]:
    decision = str(resp.get("decision", "")).strip().upper()
    reason = str(resp.get("reason", "")).strip()
    if decision not in ("APPROVE", "REJECT"):
        raw = json.dumps(resp).upper()
        if "REJECT" in raw and "APPROVE" not in raw:
            decision = "REJECT"
        else:
            decision = "APPROVE"
    return decision, reason


def main() -> None:
    out_dir = project_root / "experiments" / "ablation_blind_llm_984"
    out_dir.mkdir(parents=True, exist_ok=True)
    tests_file = out_dir / "tests.jsonl"
    progress_file = out_dir / "live_progress.json"

    mgr = ProviderManager(project_root / "providers.json")
    um_test = mgr.test("um-llm1-gemma4")
    if um_test.get("status") != "OK":
        raise RuntimeError(f"UM LLM1 offline: {um_test.get('error')}")
    client = mgr.build_client("um-llm1-gemma4")
    print(f"Connected to UM LLM1 ({client.model}) | Test Latency: {um_test.get('latency')}s", flush=True)

    dataset_root = project_root / "dataset"
    runner = BenchmarkRunner(
        dataset_root=dataset_root,
        request_types=["REMOVE", "ADD"],
        output_dir=out_dir,
    )
    ds_folders = runner.discover_datasets()

    all_cases: list[tuple[dict[str, Any], str]] = []
    for ds_folder in ds_folders:
        bundle = ingest_folder(ds_folder)
        bpmn_xml = (ds_folder / "process.bpmn").read_text(encoding="utf-8", errors="ignore") if (ds_folder / "process.bpmn").is_file() else getattr(bundle, "bpmn_xml", "")
        if len(bpmn_xml) > 35000:
            bpmn_xml = bpmn_xml[:35000] + "\n<!-- truncated -->"
        cases = runner.extract_test_cases(bundle, ds_folder.name, ds_folder)
        for c in cases:
            all_cases.append((c, bpmn_xml))

    total_cases = len(all_cases)
    print(f"Loaded {len(ds_folders)} datasets | Total scenarios: {total_cases}", flush=True)

    existing_records: dict[str, dict[str, Any]] = {}
    if tests_file.is_file():
        for line in tests_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                if rec.get("status") == "SUCCESS" and rec.get("test_id"):
                    existing_records[rec["test_id"]] = rec
            except Exception:
                continue

    if existing_records:
        print(f"Resuming: {len(existing_records)} / {total_cases} already completed.", flush=True)

    run_start = time.time()
    session_completed = 0
    session_latencies: list[float] = []

    for idx, (case, bpmn_xml) in enumerate(all_cases, 1):
        tid = case["test_id"]
        if tid in existing_records:
            continue

        user_payload = (
            f"Process Name: {case['dataset']}\n"
            f"Operation: {case['operation']}\n"
            f"Target Element: {case['target']}\n\n"
            f"Adaptation Request:\n{case['request_text']}\n\n"
            f"Current BPMN 2.0 Model (XML):\n```xml\n{bpmn_xml}\n```"
        )

        t0 = time.time()
        try:
            resp = client.complete(SYSTEM_PROMPT, user_payload, schema_name="blind_ablation")
            lat = time.time() - t0
            decision, reason = extract_decision(resp)
            gt = case["ground_truth_decision"]
            record = {
                "test_id": tid,
                "dataset": case["dataset"],
                "operation": case["operation"],
                "target": case["target"],
                "decision": decision,
                "reason": reason,
                "ground_truth_decision": gt,
                "matched_ground_truth": (decision == gt),
                "latency_s": round(lat, 3),
                "provider": "um-llm1-gemma4",
                "model": client.model,
                "prompt_tokens": resp.get("_prompt_tokens", 0),
                "completion_tokens": resp.get("_completion_tokens", 0),
                "total_tokens": resp.get("_total_tokens", 0),
                "status": "SUCCESS",
            }
        except Exception as exc:
            lat = time.time() - t0
            record = {
                "test_id": tid,
                "dataset": case["dataset"],
                "operation": case["operation"],
                "target": case["target"],
                "decision": "ERROR",
                "reason": str(exc),
                "ground_truth_decision": case["ground_truth_decision"],
                "matched_ground_truth": False,
                "latency_s": round(lat, 3),
                "provider": "um-llm1-gemma4",
                "model": client.model,
                "status": "ERROR",
            }

        existing_records[tid] = record
        with tests_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

        session_completed += 1
        session_latencies.append(lat)
        completed_total = len(existing_records)

        if completed_total % 50 == 0 or completed_total == total_cases:
            ordered_recs = [existing_records[c["test_id"]] for c, _ in all_cases if c["test_id"] in existing_records]
            m = compute_metrics(ordered_recs)
            elapsed_s = time.time() - run_start
            avg_s = sum(session_latencies) / len(session_latencies) if session_latencies else m["avg_latency_s"]
            remaining_n = total_cases - completed_total
            eta_s = remaining_n * avg_s
            eta_dt = datetime.now() + timedelta(seconds=eta_s)
            m["completed"] = completed_total
            m["target_total"] = total_cases
            m["progress_pct"] = round(completed_total / total_cases * 100.0, 1)
            m["elapsed_min"] = round(elapsed_s / 60.0, 1)
            m["eta_min"] = round(eta_s / 60.0, 1)
            m["eta_clock"] = eta_dt.strftime("%Y-%m-%d %H:%M:%S")
            progress_file.write_text(json.dumps(m, indent=2, ensure_ascii=False), encoding="utf-8")

            print("\n" + "=" * 78, flush=True)
            print(f"[BLIND LLM ABLATION: {completed_total} / {total_cases} ({m['progress_pct']}%)]", flush=True)
            print(
                f"Accuracy: {m['acc']:.2f}% ({m['correct']}/{m['total']}) | "
                f"Precision: {m['prec']:.2f}% | Recall: {m['rec']:.2f}% | F1: {m['f1']:.2f}%",
                flush=True,
            )
            print(f"Confusion Matrix: TP={m['tp']} | TN={m['tn']} | FP={m['fp']} | FN={m['fn']}", flush=True)
            print(
                f"Avg Latency: {avg_s:.2f}s/test | Elapsed: {m['elapsed_min']}m | "
                f"ETA: {m['eta_min']}m (~{m['eta_clock']})",
                flush=True,
            )
            print("=" * 78 + "\n", flush=True)

    ordered_recs = [existing_records[c["test_id"]] for c, _ in all_cases if c["test_id"] in existing_records]
    final_m = compute_metrics(ordered_recs)
    (out_dir / "phase_summary.json").write_text(json.dumps(final_m, indent=2, ensure_ascii=False), encoding="utf-8")
    print("BLIND LLM ABLATION COMPLETED!", flush=True)


if __name__ == "__main__":
    main()
