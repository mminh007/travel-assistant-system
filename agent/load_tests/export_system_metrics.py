# agent/load_tests/export_system_metrics.py
"""
Script thu thập 360° metrics từ Prometheus (vLLM, LangGraph Sprint A Nodes, Tools,
Safeguards, Token Governance) kết hợp dữ liệu client-side k6 và tự động chấm điểm
các QA Release Gates (bao gồm kiểm chứng ISS-013..017).

Cách dùng:
    python agent/load_tests/export_system_metrics.py --protocol grpc --profile stepup_heavy --minutes 20
    python agent/load_tests/export_system_metrics.py --protocol http --profile stepup --minutes 20
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any

# Đảm bảo in UTF-8 không lỗi trên Windows
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

DEFAULT_PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://localhost:9090")
REPORTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reports")

# Mỗi entry có thể là 1 query string hoặc list fallback queries (thử lần lượt nếu không có data)
METRIC_QUERIES: dict[str, str | list[str]] = {
    # ── 1. vLLM Engine & GPU Metrics ──
    "vllm_llm_gpu_kv_cache_peak_percent": [
        'max_over_time(vllm:kv_cache_usage_perc{service="vllm-llm"}[{duration}]) * 100',
        'max_over_time(vllm:gpu_cache_usage_perc{service="vllm-llm"}[{duration}]) * 100',
    ],
    "vllm_llm_gpu_kv_cache_avg_percent": [
        'avg_over_time(vllm:kv_cache_usage_perc{service="vllm-llm"}[{duration}]) * 100',
        'avg_over_time(vllm:gpu_cache_usage_perc{service="vllm-llm"}[{duration}]) * 100',
    ],
    "vllm_embed_gpu_kv_cache_peak_percent": [
        'max_over_time(vllm:kv_cache_usage_perc{service="vllm-embedding"}[{duration}]) * 100',
        'max_over_time(vllm:gpu_cache_usage_perc{service="vllm-embedding"}[{duration}]) * 100',
    ],
    "vllm_prefix_cache_hit_rate_percent": (
        'sum(increase(vllm:prefix_cache_hits_total{service="vllm-llm"}[{duration}])) / '
        '(sum(increase(vllm:prefix_cache_queries_total{service="vllm-llm"}[{duration}])) > 0) * 100'
    ),
    "vllm_max_waiting_queue": 'max_over_time(vllm:num_requests_waiting{service="vllm-llm"}[{duration}])',
    "vllm_max_concurrent_running": 'max_over_time(vllm:num_requests_running{service="vllm-llm"}[{duration}])',
    "vllm_prompt_tokens_per_sec": 'sum(rate(vllm:prompt_tokens_total{service="vllm-llm"}[{duration}]))',
    "vllm_generation_tokens_per_sec": 'sum(rate(vllm:generation_tokens_total{service="vllm-llm"}[{duration}]))',
    "vllm_num_preemptions_total": 'sum(increase(vllm:num_preemptions_total{service="vllm-llm"}[{duration}]))',
    "vllm_native_ttft_p95_s": (
        'histogram_quantile(0.95, sum by (le) (rate(vllm:time_to_first_token_seconds_bucket{service="vllm-llm"}[{duration}])))'
    ),
    "vllm_native_itl_p95_ms": [
        'histogram_quantile(0.95, sum by (le) (rate(vllm:inter_token_latency_seconds_bucket{service="vllm-llm"}[{duration}]))) * 1000',
        'histogram_quantile(0.95, sum by (le) (rate(vllm:time_per_output_token_seconds_bucket{service="vllm-llm"}[{duration}]))) * 1000',
    ],
    "vllm_native_e2e_p95_s": (
        'histogram_quantile(0.95, sum by (le) (rate(vllm:e2e_request_latency_seconds_bucket{service="vllm-llm"}[{duration}])))'
    ),

    # ── 2. Agent Traffic, Goodput & Active Streams (ISS-014) ──
    "agent_requests_completed": 'sum(increase(agent_requests_total{source="{source}",status="completed"}[{duration}]))',
    "agent_requests_cache_hit": 'sum(increase(agent_requests_total{source="{source}",status="cache_hit"}[{duration}]))',
    "agent_requests_error": 'sum(increase(agent_requests_total{source="{source}",status="error"}[{duration}]))',
    "agent_requests_cancelled": 'sum(increase(agent_requests_total{source="{source}",status="cancelled"}[{duration}]))',
    "agent_e2e_p50_s": (
        'histogram_quantile(0.50, sum by (le) (rate(agent_request_duration_seconds_bucket{source="{source}"}[{duration}])))'
    ),
    "agent_e2e_p95_s": (
        'histogram_quantile(0.95, sum by (le) (rate(agent_request_duration_seconds_bucket{source="{source}"}[{duration}])))'
    ),
    "agent_e2e_p99_s": (
        'histogram_quantile(0.99, sum by (le) (rate(agent_request_duration_seconds_bucket{source="{source}"}[{duration}])))'
    ),
    "agent_ttft_miss_p95_s": (
        'histogram_quantile(0.95, sum by (le) (rate(agent_time_to_first_token_seconds_bucket{source="{source}",cache_status="miss"}[{duration}])))'
    ),
    "agent_ttft_hit_p95_s": (
        'histogram_quantile(0.95, sum by (le) (rate(agent_time_to_first_token_seconds_bucket{source="{source}",cache_status="hit"}[{duration}])))'
    ),
    "peak_active_sse_streams": 'max_over_time(sse_active_streams[{duration}])',
    "current_active_sse_streams": 'sum(sse_active_streams)',
    "peak_active_grpc_streams": 'max_over_time(grpc_active_streams[{duration}])',
    "current_active_grpc_streams": 'sum(grpc_active_streams)',
    "grpc_errors_total_window": 'sum(increase(grpc_errors_total[{duration}]))',

    # ── 3. Sprint A Hot-Path LangGraph Nodes & Tools (ISS-015) ──
    "node_latency_input_guardrail_p95_s": (
        'histogram_quantile(0.95, sum by (le) (rate(agent_node_duration_seconds_bucket{node_name="input_guardrail"}[{duration}])))'
    ),
    "node_latency_direct_executor_init_p95_s": (
        'histogram_quantile(0.95, sum by (le) (rate(agent_node_duration_seconds_bucket{node_name="direct_executor_init"}[{duration}])))'
    ),
    "node_latency_planner_p95_s": (
        'histogram_quantile(0.95, sum by (le) (rate(agent_node_duration_seconds_bucket{node_name="planner"}[{duration}])))'
    ),
    "node_latency_travel_react_p95_s": (
        'histogram_quantile(0.95, sum by (le) (rate(agent_node_duration_seconds_bucket{node_name="travel_react_agent"}[{duration}])))'
    ),
    "node_latency_tools_p95_s": (
        'histogram_quantile(0.95, sum by (le) (rate(agent_node_duration_seconds_bucket{node_name="tools"}[{duration}])))'
    ),
    "tool_call_all_p95_s": (
        'histogram_quantile(0.95, sum by (le) (rate(agent_tool_call_duration_seconds_bucket[{duration}])))'
    ),
    "tool_call_search_web_p95_s": (
        'histogram_quantile(0.95, sum by (le) (rate(agent_tool_call_duration_seconds_bucket{tool_name="search_web"}[{duration}])))'
    ),
    "tool_call_search_hotel_p95_s": (
        'histogram_quantile(0.95, sum by (le) (rate(agent_tool_call_duration_seconds_bucket{tool_name="search_hotel_database"}[{duration}])))'
    ),
    "node_latency_finding_extractor_p95_s": (
        'histogram_quantile(0.95, sum by (le) (rate(agent_node_duration_seconds_bucket{node_name="finding_extractor"}[{duration}])))'
    ),
    "node_latency_task_manager_p95_s": (
        'histogram_quantile(0.95, sum by (le) (rate(agent_node_duration_seconds_bucket{node_name="task_manager"}[{duration}])))'
    ),
    "node_latency_final_synthesizer_p95_s": (
        'histogram_quantile(0.95, sum by (le) (rate(agent_node_duration_seconds_bucket{node_name="final_synthesizer"}[{duration}])))'
    ),
    "node_latency_support_agent_p95_s": (
        'histogram_quantile(0.95, sum by (le) (rate(agent_node_duration_seconds_bucket{node_name="support_agent"}[{duration}])))'
    ),

    # ── 4. Safeguards, Truncation, Token Governance & RAG (ISS-016, ISS-017) ──
    "langgraph_safeguard_forced_terminations": 'sum(increase(langgraph_forced_termination_total[{duration}]))',
    "langgraph_safeguard_duplicate_action": 'sum(increase(langgraph_forced_termination_total{reason="duplicate_action"}[{duration}]))',
    "langgraph_duplicate_tool_calls_blocked": 'sum(increase(langgraph_duplicate_tool_call_total[{duration}]))',
    "node_output_truncated_total": 'sum(increase(agent_node_output_truncated_total[{duration}]))',
    "agent_input_tokens_total": 'sum(increase(agent_token_usage_total{token_type="input"}[{duration}]))',
    "agent_output_tokens_total": 'sum(increase(agent_token_usage_total{token_type="output"}[{duration}]))',
    "semantic_cache_hit_rate_percent": (
        'sum(increase(semantic_cache_requests_total{status="hit"}[{duration}])) / '
        '(sum(increase(semantic_cache_requests_total[{duration}])) > 0) * 100'
    ),
    "rag_retrieval_p95_ms": (
        'histogram_quantile(0.95, sum by (le) (rate(agent_rag_retrieval_duration_seconds_bucket[{duration}]))) * 1000'
    ),
    "embedding_p95_ms": (
        'histogram_quantile(0.95, sum by (le) (rate(agent_embedding_duration_seconds_bucket[{duration}]))) * 1000'
    ),
}

STRESS_PROFILES = {
    "stepup_heavy", "stepup_1k", "stepup_1000",
    "stress_300", "stress_500", "stress_700", "stress_1000",
    "300", "500", "700", "1000",
    "vu300", "vu500", "vu700", "vu1000",
    "vu_300", "vu_500", "vu_700", "vu_1000",
}
TIGHT_PROFILES = {"smoke", "baseline", "cache_warm"}


def _safe_float(raw: Any) -> float | None:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return round(val, 3)


def query_prometheus(query: str, prometheus_url: str = DEFAULT_PROMETHEUS_URL) -> float | None:
    try:
        url = f"{prometheus_url.rstrip('/')}/api/v1/query?query={urllib.parse.quote(query)}"
        req = urllib.request.Request(url, headers={"User-Agent": "MetricsExporter/2.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("status") == "success":
                results = data.get("data", {}).get("result", [])
                if results and "value" in results[0]:
                    return _safe_float(results[0]["value"][1])
    except Exception:
        return None
    return None


def query_metric_with_fallback(
    query_spec: str | list[str],
    duration: str,
    source: str,
    prometheus_url: str,
) -> float | None:
    queries = query_spec if isinstance(query_spec, list) else [query_spec]
    for template in queries:
        rendered = template.replace("{duration}", duration).replace("{source}", source)
        val = query_prometheus(rendered, prometheus_url=prometheus_url)
        if val is not None:
            return val
    return None


def _get_k6_metric_value(k6_data: dict[str, Any], metric_name: str, field: str) -> float | None:
    metrics = k6_data.get("metrics") or {}
    metric = metrics.get(metric_name)
    if not isinstance(metric, dict):
        return None
    values = metric.get("values") or {}
    if field not in values:
        return None
    return _safe_float(values[field])


def evaluate_qa_gates(
    system_metrics: dict[str, float | None],
    k6_data: dict[str, Any],
    protocol: str,
    profile: str = "stepup",
) -> dict[str, Any]:
    """
    Chấm điểm tự động các QA Release Gates theo PLAN-003 §4 & Production Readiness.
    Trả về dict gồm `overall_status` ("PASS" | "WARN" | "FAIL" | "NO_DATA") và danh sách `gates`.
    """
    gates: list[dict[str, Any]] = []

    def add_gate(gate_id: str, title: str, status: str, actual: str, target: str, note: str = "") -> None:
        gates.append({
            "gate_id": gate_id,
            "title": title,
            "status": status,
            "actual": actual,
            "target": target,
            "note": note,
        })

    # 1. GATE-ISS014-ZOMBIE: Active streams must drain to 0 after test completes
    active_key = "current_active_grpc_streams" if protocol == "grpc" else "current_active_sse_streams"
    active_val = system_metrics.get(active_key)
    if active_val is None:
        add_gate("GATE-ISS014-ZOMBIE", "Zombie Stream Cleanup (ISS-014)", "NO_DATA", "N/A", "== 0")
    elif active_val <= 0:
        add_gate("GATE-ISS014-ZOMBIE", "Zombie Stream Cleanup (ISS-014)", "PASS", f"{active_val}", "== 0")
    else:
        add_gate(
            "GATE-ISS014-ZOMBIE",
            "Zombie Stream Cleanup (ISS-014)",
            "FAIL",
            f"{active_val}",
            "== 0",
            "Active streams did not drain to 0 after test completion.",
        )

    # 2. GATE-ISS015-TOOLS: MCP + local tool p95 latency (<3s pass, 3-5s warn, >5s fail)
    tools_p95 = system_metrics.get("tool_call_all_p95_s")
    if tools_p95 is None:
        tools_p95 = system_metrics.get("node_latency_tools_p95_s")
    if tools_p95 is None:
        add_gate("GATE-ISS015-TOOLS", "Tool Execution Latency p95 (ISS-015)", "NO_DATA", "N/A", "< 3.0s")
    elif tools_p95 < 3.0:
        add_gate("GATE-ISS015-TOOLS", "Tool Execution Latency p95 (ISS-015)", "PASS", f"{tools_p95}s", "< 3.0s")
    elif tools_p95 <= 5.0:
        add_gate("GATE-ISS015-TOOLS", "Tool Execution Latency p95 (ISS-015)", "WARN", f"{tools_p95}s", "< 3.0s")
    else:
        add_gate("GATE-ISS015-TOOLS", "Tool Execution Latency p95 (ISS-015)", "FAIL", f"{tools_p95}s", "< 3.0s")

    # 3. GATE-ISS016-DUPES: Duplicate action forced terminations across sub-tasks
    dupes = system_metrics.get("langgraph_safeguard_duplicate_action")
    if dupes is None:
        add_gate("GATE-ISS016-DUPES", "Duplicate Action Safeguards (ISS-016)", "NO_DATA", "N/A", "== 0")
    elif dupes == 0:
        add_gate("GATE-ISS016-DUPES", "Duplicate Action Safeguards (ISS-016)", "PASS", f"{dupes}", "== 0")
    elif dupes <= 5:
        add_gate("GATE-ISS016-DUPES", "Duplicate Action Safeguards (ISS-016)", "WARN", f"{dupes}", "== 0")
    else:
        add_gate("GATE-ISS016-DUPES", "Duplicate Action Safeguards (ISS-016)", "FAIL", f"{dupes}", "== 0")

    # 4. GATE-ISS017-TOKENS: Token telemetry live (stream_usage=True)
    completed = system_metrics.get("agent_requests_completed")
    in_tok = system_metrics.get("agent_input_tokens_total")
    out_tok = system_metrics.get("agent_output_tokens_total")
    if in_tok is None or out_tok is None:
        add_gate("GATE-ISS017-TOKENS", "Streaming Token Telemetry (ISS-017)", "NO_DATA", "N/A", "in > 0 & out > 0")
    elif in_tok > 0 and out_tok > 0:
        add_gate("GATE-ISS017-TOKENS", "Streaming Token Telemetry (ISS-017)", "PASS", f"in={in_tok}, out={out_tok}", "in > 0 & out > 0")
    elif (completed or 0) > 0:
        add_gate(
            "GATE-ISS017-TOKENS",
            "Streaming Token Telemetry (ISS-017)",
            "FAIL",
            f"in={in_tok}, out={out_tok} (completed={completed})",
            "in > 0 & out > 0",
            "Token counters remained 0 despite completed requests.",
        )
    else:
        add_gate("GATE-ISS017-TOKENS", "Streaming Token Telemetry (ISS-017)", "NO_DATA", f"in={in_tok}, out={out_tok}", "in > 0 & out > 0")

    # 5. GATE-GPU-KVCACHE: vLLM KV Cache saturation & zero preemptions
    kv_peak = system_metrics.get("vllm_llm_gpu_kv_cache_peak_percent")
    preemptions = system_metrics.get("vllm_num_preemptions_total")
    if kv_peak is None and preemptions is None:
        add_gate("GATE-GPU-KVCACHE", "vLLM KV Cache & Preemptions", "NO_DATA", "N/A", "KV < 85% & Preemptions == 0")
    else:
        p_val = preemptions if preemptions is not None else 0.0
        kv_str = f"{kv_peak}%" if kv_peak is not None else "N/A"
        if p_val > 0 or (kv_peak is not None and kv_peak >= 90.0):
            add_gate("GATE-GPU-KVCACHE", "vLLM KV Cache & Preemptions", "FAIL", f"KV={kv_str}, Preempt={p_val}", "KV < 85% & Preemptions == 0")
        elif kv_peak is not None and kv_peak >= 85.0:
            add_gate("GATE-GPU-KVCACHE", "vLLM KV Cache & Preemptions", "WARN", f"KV={kv_str}, Preempt={p_val}", "KV < 85% & Preemptions == 0")
        else:
            add_gate("GATE-GPU-KVCACHE", "vLLM KV Cache & Preemptions", "PASS", f"KV={kv_str}, Preempt={p_val}", "KV < 85% & Preemptions == 0")

    # 6. GATE-SLA-ERROR: k6 client error rate under profile threshold
    err_metric = "travel_grpc_error_rate" if protocol == "grpc" else "travel_error_rate"
    err_rate = _get_k6_metric_value(k6_data, err_metric, "rate")
    if profile in STRESS_PROFILES:
        err_limit = 0.15
    elif profile in TIGHT_PROFILES:
        err_limit = 0.02
    else:
        err_limit = 0.05

    if err_rate is None:
        add_gate("GATE-SLA-ERROR", f"k6 Error Rate ({profile})", "NO_DATA", "N/A", f"< {err_limit * 100:.0f}%")
    elif err_rate < err_limit:
        add_gate("GATE-SLA-ERROR", f"k6 Error Rate ({profile})", "PASS", f"{err_rate * 100:.2f}%", f"< {err_limit * 100:.0f}%")
    else:
        add_gate("GATE-SLA-ERROR", f"k6 Error Rate ({profile})", "FAIL", f"{err_rate * 100:.2f}%", f"< {err_limit * 100:.0f}%")

    # 7. GATE-RECEIPT-INTEGRITY: gRPC SHA-256 + ECDSA receipt validation
    if protocol == "grpc":
        integrity_rate = _get_k6_metric_value(k6_data, "travel_grpc_receipt_integrity_rate", "rate")
        if integrity_rate is None:
            add_gate("GATE-RECEIPT-INTEGRITY", "gRPC Receipt SHA-256 Integrity", "NO_DATA", "N/A", ">= 99%")
        elif integrity_rate >= 0.99:
            add_gate("GATE-RECEIPT-INTEGRITY", "gRPC Receipt SHA-256 Integrity", "PASS", f"{integrity_rate * 100:.2f}%", ">= 99%")
        else:
            add_gate("GATE-RECEIPT-INTEGRITY", "gRPC Receipt SHA-256 Integrity", "FAIL", f"{integrity_rate * 100:.2f}%", ">= 99%")

    statuses = {g["status"] for g in gates}
    if "FAIL" in statuses:
        overall = "FAIL"
    elif "WARN" in statuses:
        overall = "WARN"
    elif "PASS" in statuses:
        overall = "PASS"
    else:
        overall = "NO_DATA"

    return {
        "overall_status": overall,
        "summary": {
            "pass": sum(1 for g in gates if g["status"] == "PASS"),
            "warn": sum(1 for g in gates if g["status"] == "WARN"),
            "fail": sum(1 for g in gates if g["status"] == "FAIL"),
            "no_data": sum(1 for g in gates if g["status"] == "NO_DATA"),
        },
        "gates": gates,
    }


def render_qa_markdown(report: dict[str, Any]) -> str:
    meta = report["metadata"]
    sys_m = report["vllm_and_system_metrics"]
    gates_info = report["qa_gates"]

    lines = [
        f"# Báo Cáo Tổng Hợp 360° QA & Hiệu Năng ({meta['protocol'].upper()} — {meta['profile']})",
        "",
        f"> **Thời gian xuất:** {meta['export_time']}  ",
        f"> **Giao thức:** `{meta['protocol']}` | **Profile:** `{meta['profile']}` | **Cửa sổ:** `{meta['time_window_minutes']}m`  ",
        f"> **Kết luận QA Tổng Thể:** **{gates_info['overall_status']}** "
        f"(PASS: {gates_info['summary']['pass']}, WARN: {gates_info['summary']['warn']}, "
        f"FAIL: {gates_info['summary']['fail']}, NO_DATA: {gates_info['summary']['no_data']})",
        "",
        "## 1. Kết Quả QA Release Gates (Vòng 3 Verification)",
        "",
        "| Gate ID | Hạng Mục Kiểm Định | Giá Trị Thực Tế | Ngưỡng Cam Kết | Trạng Thái | Ghi Chú |",
        "|:---|:---|:---|:---|:---:|:---|",
    ]

    icon_map = {"PASS": "✅ PASS", "WARN": "⚠️ WARN", "FAIL": "❌ FAIL", "NO_DATA": "⬜ NO_DATA"}
    for g in gates_info["gates"]:
        lines.append(
            f"| `{g['gate_id']}` | {g['title']} | `{g['actual']}` | `{g['target']}` | "
            f"{icon_map.get(g['status'], g['status'])} | {g['note']} |"
        )

    lines.extend([
        "",
        "## 2. Server-Side Prometheus Metrics (vLLM + LangGraph + Safeguards)",
        "",
        "| Nhóm / Metric Key | Giá Trị |",
        "|:---|---:|",
    ])
    for k, v in sys_m.items():
        lines.append(f"| `{k}` | `{v if v is not None else 'N/A'}` |")

    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Export combined k6 + vLLM + System metrics & QA Gates")
    parser.add_argument("--protocol", choices=["http", "grpc"], default="http", help="Protocol tested (http hoặc grpc)")
    parser.add_argument("--minutes", type=int, default=20, help="Thời gian nhìn lại trong Prometheus (phút)")
    parser.add_argument("--profile", default="stepup", help="Stage profile đã chạy (smoke, baseline, stepup, stepup_heavy, ...)")
    parser.add_argument("--prometheus-url", default=DEFAULT_PROMETHEUS_URL, help="URL của Prometheus server")
    args = parser.parse_args()

    duration = f"{args.minutes}m"
    os.makedirs(REPORTS_DIR, exist_ok=True)

    print(f"📊 Đang thu thập chỉ số vLLM & Hệ thống từ Prometheus ({args.prometheus_url}) trong {duration} qua...")
    system_metrics: dict[str, float | None] = {}
    for metric_name, query_spec in METRIC_QUERIES.items():
        val = query_metric_with_fallback(
            query_spec=query_spec,
            duration=duration,
            source=args.protocol,
            prometheus_url=args.prometheus_url,
        )
        system_metrics[metric_name] = val
        print(f"  ✓ {metric_name:<42}: {val}")

    k6_file = os.path.join(REPORTS_DIR, f"latest_{args.protocol}_test.json")
    k6_data: dict[str, Any] = {}
    if os.path.exists(k6_file):
        try:
            with open(k6_file, "r", encoding="utf-8") as f:
                k6_data = json.load(f)
            print(f"  ✓ Đã nạp dữ liệu client từ: {k6_file}")
        except Exception as e:
            print(f"  ⚠️ Không đọc được file k6: {e}")
    else:
        print(f"  ℹ️ Không tìm thấy file k6 tại {k6_file} — chỉ đánh giá server-side Prometheus gates.")

    qa_gates = evaluate_qa_gates(system_metrics, k6_data, protocol=args.protocol, profile=args.profile)

    now_str = datetime.now().strftime("%Y%m%d_%H%M%S")
    full_report = {
        "metadata": {
            "protocol": args.protocol,
            "profile": args.profile,
            "export_time": datetime.now().isoformat(),
            "time_window_minutes": args.minutes,
            "prometheus_url": args.prometheus_url,
        },
        "qa_gates": qa_gates,
        "vllm_and_system_metrics": system_metrics,
        "k6_client_metrics": k6_data,
    }

    out_file = os.path.join(REPORTS_DIR, f"{args.protocol}_full_metrics_{now_str}.json")
    latest_out_file = os.path.join(REPORTS_DIR, f"latest_{args.protocol}_full_metrics.json")
    latest_md_file = os.path.join(REPORTS_DIR, f"latest_{args.protocol}_qa_summary.md")

    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(full_report, f, indent=2, ensure_ascii=False)
    with open(latest_out_file, "w", encoding="utf-8") as f:
        json.dump(full_report, f, indent=2, ensure_ascii=False)
    with open(latest_md_file, "w", encoding="utf-8") as f:
        f.write(render_qa_markdown(full_report))

    print(f"\n🎯 QA Verdict: {qa_gates['overall_status']} (PASS={qa_gates['summary']['pass']}, WARN={qa_gates['summary']['warn']}, FAIL={qa_gates['summary']['fail']}, NO_DATA={qa_gates['summary']['no_data']})")
    for g in qa_gates["gates"]:
        print(f"  [{g['status']:<7}] {g['gate_id']:<24} actual={g['actual']:<20} target={g['target']}")

    print("\n🎉 Đã xuất thành công báo cáo toàn diện 360 độ:")
    print(f"   📁 {out_file}")
    print(f"   📁 {latest_out_file}")
    print(f"   📝 {latest_md_file}")


if __name__ == "__main__":
    main()
