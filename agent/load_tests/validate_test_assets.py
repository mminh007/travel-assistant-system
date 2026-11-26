# agent/load_tests/validate_test_assets.py
"""
Offline QA self-validation suite for agent/load_tests/.
Verifies:
  1. questions_db.json schema, ID uniqueness, intent_category alignment with app/graph/schemas.py,
     and absence of stale pre-Sprint-A hot-path node names.
  2. chat.proto parity between agent/load_tests/chat.proto and agent/protos/chat.proto.
  3. Grafana k6_load_test_dashboard.json PromQL metric compatibility with travel_perf_test.js.
  4. Strict ESM JavaScript syntax check via Node.js (`--experimental-vm-modules`) on all .js files.
  5. export_system_metrics.py PromQL syntax rendering & QA gate unit tests.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

LOAD_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
AGENT_DIR = os.path.dirname(LOAD_TESTS_DIR)

ALLOWED_INTENTS = {
    "hotel_booking",
    "travel_faq",
    "itinerary_planning",
    "system_navigation_faq",
    "out_of_domain",
    "ambiguous",
}
STALE_HOTPATH_TERMS = ("fact_checker", "evaluator", "rework")


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def validate_questions_db() -> None:
    path = os.path.join(LOAD_TESTS_DIR, "questions_db.json")
    with open(path, "r", encoding="utf-8") as f:
        db = json.load(f)

    _assert("_meta" in db and "questions" in db, "Missing _meta or questions")
    questions = db["questions"]
    qa_questions = db.get("qa_questions", [])
    multi_turn = db.get("multi_turn_flows", [])

    _assert(len(questions) == 60, f"Expected 60 core load questions, got {len(questions)}")
    _assert(len(qa_questions) == 18, f"Expected 18 qa_questions, got {len(qa_questions)}")
    _assert(len(multi_turn) >= 2, f"Expected >=2 multi_turn_flows, got {len(multi_turn)}")

    seen_ids: set[str] = set()
    canonical_counts = {"low": 0, "medium": 0, "high": 0}
    tier_counts = {"low": 0, "medium": 0, "high": 0}

    for item in questions:
        qid = item["id"]
        _assert(qid not in seen_ids, f"Duplicate question id: {qid}")
        seen_ids.add(qid)
        for req_field in ("suite", "complexity", "intent_category", "expected_route", "expected_language", "prompt"):
            _assert(req_field in item and item[req_field], f"Missing {req_field} on {qid}")
        _assert(item["complexity"] in tier_counts, f"Invalid complexity on {qid}: {item['complexity']}")
        _assert(item["intent_category"] in ALLOWED_INTENTS, f"Invalid intent_category on {qid}: {item['intent_category']}")
        route_lower = item["expected_route"].lower()
        for stale in STALE_HOTPATH_TERMS:
            _assert(stale not in route_lower, f"Stale hot-path term '{stale}' in expected_route of {qid}")
        tier_counts[item["complexity"]] += 1
        if item.get("cache_canonical") is True:
            canonical_counts[item["complexity"]] += 1

    _assert(tier_counts == {"low": 20, "medium": 25, "high": 15}, f"Unexpected tier distribution: {tier_counts}")
    for tier, min_req in (("low", 5), ("medium", 5), ("high", 3)):
        _assert(canonical_counts[tier] >= min_req, f"Expected >={min_req} canonical prompts for {tier}, got {canonical_counts[tier]}")

    for item in qa_questions:
        qid = item["id"]
        _assert(qid not in seen_ids, f"Duplicate QA question id: {qid}")
        seen_ids.add(qid)
        _assert(item["intent_category"] in ALLOWED_INTENTS, f"Invalid intent_category on {qid}")
        route_lower = item["expected_route"].lower()
        for stale in STALE_HOTPATH_TERMS:
            _assert(stale not in route_lower, f"Stale hot-path term '{stale}' in expected_route of {qid}")

    for flow in multi_turn:
        fid = flow["id"]
        _assert(fid not in seen_ids, f"Duplicate flow id: {fid}")
        seen_ids.add(fid)
        _assert(len(flow.get("turns", [])) >= 3, f"Flow {fid} must have >=3 turns")
        for turn in flow["turns"]:
            _assert(turn.get("intent_category") in ALLOWED_INTENTS, f"Invalid turn intent in {fid}")

    print(f"  ✅ questions_db.json valid ({len(questions)} load + {len(qa_questions)} QA + {len(multi_turn)} multi-turn)")


def validate_proto_sync() -> None:
    lt_proto = os.path.join(LOAD_TESTS_DIR, "chat.proto")
    app_proto = os.path.join(AGENT_DIR, "protos", "chat.proto")
    with open(lt_proto, "r", encoding="utf-8") as f:
        lt_txt = f.read()
    with open(app_proto, "r", encoding="utf-8") as f:
        app_txt = f.read()

    rpc_re = re.compile(r"rpc\s+(\w+)\s*\(([^)]+)\)\s*returns\s*\(([^)]+)\)")
    msg_re = re.compile(r"message\s+(\w+)\s*\{")

    lt_rpcs = rpc_re.findall(lt_txt)
    app_rpcs = rpc_re.findall(app_txt)
    lt_msgs = set(msg_re.findall(lt_txt))
    app_msgs = set(msg_re.findall(app_txt))

    _assert(lt_rpcs == app_rpcs, f"RPC mismatch: load_tests={lt_rpcs} vs protos={app_rpcs}")
    _assert(lt_msgs == app_msgs, f"Message mismatch: load_tests={lt_msgs} vs protos={app_msgs}")
    print(f"  ✅ chat.proto synced ({len(lt_rpcs)} RPCs, {len(lt_msgs)} messages)")


def validate_grafana_compatibility() -> None:
    dash_path = os.path.join(AGENT_DIR, "grafana", "dashboards", "k6_load_test_dashboard.json")
    perf_path = os.path.join(LOAD_TESTS_DIR, "travel_perf_test.js")

    with open(dash_path, "r", encoding="utf-8") as f:
        dash_txt = f.read()
    with open(perf_path, "r", encoding="utf-8") as f:
        perf_txt = f.read()

    # Extract travel_* metric bases referenced in PromQL (strip _bucket / _total suffixes added by Prometheus RW)
    raw_refs = set(re.findall(r"\b(travel_[a-z0-9_]+)\b", dash_txt))
    expected_k6_metrics = set()
    for name in raw_refs:
        if name.endswith("_bucket"):
            expected_k6_metrics.add(name[:-7])
        elif name.endswith("_total") and name not in ("travel_sse_chunks_total", "travel_requests_low_total", "travel_requests_medium_total", "travel_requests_high_total"):
            expected_k6_metrics.add(name[:-6])
        else:
            expected_k6_metrics.add(name)

    missing = [m for m in sorted(expected_k6_metrics) if m not in perf_txt]
    _assert(not missing, f"Grafana metrics missing from travel_perf_test.js: {missing}")
    print(f"  ✅ Grafana k6_load_test_dashboard.json compatible ({len(expected_k6_metrics)} travel_* metrics verified)")


def validate_js_syntax() -> None:
    js_files = []
    for root, _, files in os.walk(LOAD_TESTS_DIR):
        for fn in files:
            if fn.endswith(".js"):
                js_files.append(os.path.join(root, fn))
    js_files.sort()

    node_script = (
        "import vm from 'vm'; import fs from 'fs';"
        "for (const p of process.argv.slice(1)) {"
        "  const code = fs.readFileSync(p, 'utf8');"
        "  new vm.SourceTextModule(code, { identifier: p });"
        "}"
    )
    proc = subprocess.run(
        ["node", "--experimental-vm-modules", "-e", node_script, *js_files],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    _assert(proc.returncode == 0, f"Node ESM syntax check failed:\n{proc.stderr}\n{proc.stdout}")
    print(f"  ✅ Strict ESM syntax check passed on {len(js_files)} JS files")


def validate_exporter_and_gates() -> None:
    sys.path.insert(0, LOAD_TESTS_DIR)
    import export_system_metrics as esm  # noqa: E402

    # Check all PromQL query templates render cleanly
    for key, spec in esm.METRIC_QUERIES.items():
        queries = spec if isinstance(spec, list) else [spec]
        for q in queries:
            rendered = q.replace("{duration}", "20m").replace("{source}", "grpc")
            _assert("{duration}" not in rendered and "{source}" not in rendered, f"Unrendered placeholder in {key}")

    # Test 1: Clean Vòng 3 pass scenario
    clean_metrics = {
        "current_active_grpc_streams": 0.0,
        "tool_call_all_p95_s": 1.85,
        "langgraph_safeguard_duplicate_action": 0.0,
        "agent_requests_completed": 250.0,
        "agent_input_tokens_total": 120000.0,
        "agent_output_tokens_total": 45000.0,
        "vllm_llm_gpu_kv_cache_peak_percent": 52.4,
        "vllm_num_preemptions_total": 0.0,
    }
    clean_k6 = {
        "metrics": {
            "travel_grpc_error_rate": {"values": {"rate": 0.01}},
            "travel_grpc_receipt_integrity_rate": {"values": {"rate": 1.0}},
        }
    }
    res_pass = esm.evaluate_qa_gates(clean_metrics, clean_k6, protocol="grpc", profile="stepup_heavy")
    _assert(res_pass["overall_status"] == "PASS", f"Expected PASS on clean Vòng 3 payload, got {res_pass}")

    # Test 2: Zombie streams + slow tools + duplicate actions + missing tokens -> FAIL
    bad_metrics = {
        "current_active_grpc_streams": 994.0,
        "tool_call_all_p95_s": 60.0,
        "langgraph_safeguard_duplicate_action": 54.0,
        "agent_requests_completed": 16.0,
        "agent_input_tokens_total": 0.0,
        "agent_output_tokens_total": 0.0,
        "vllm_llm_gpu_kv_cache_peak_percent": 48.0,
        "vllm_num_preemptions_total": 0.0,
    }
    bad_k6 = {
        "metrics": {
            "travel_grpc_error_rate": {"values": {"rate": 0.25}},
            "travel_grpc_receipt_integrity_rate": {"values": {"rate": 0.90}},
        }
    }
    res_fail = esm.evaluate_qa_gates(bad_metrics, bad_k6, protocol="grpc", profile="stepup_heavy")
    _assert(res_fail["overall_status"] == "FAIL", f"Expected FAIL on Vòng 2 failure payload, got {res_fail}")
    _assert(res_fail["summary"]["fail"] == 6, f"Expected 6 failing gates on Vòng 2 regression payload, got {res_fail['summary']}")

    print("  ✅ export_system_metrics.py PromQL & evaluate_qa_gates() unit tests passed")


def main() -> None:
    print("🔍 Validating agent/load_tests assets...")
    validate_questions_db()
    validate_proto_sync()
    validate_grafana_compatibility()
    validate_js_syntax()
    validate_exporter_and_gates()
    print("🎉 ALL LOAD TEST & QA ASSETS VALIDATED SUCCESSFULLY.")


if __name__ == "__main__":
    main()
