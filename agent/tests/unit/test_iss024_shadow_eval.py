"""Unit tests for ISS-024: ShadowEvalWorker tool_observations & action_history, FactChecker deterministic key fix, and Langfuse score emit."""
import asyncio
import importlib.util
import logging
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock


AGENT_ROOT = Path(__file__).resolve().parents[2]


def _load_module_with_stubs(module_path: Path, module_name: str, stubs: dict):
    saved = {}
    for k, v in stubs.items():
        saved[k] = sys.modules.get(k)
        sys.modules[k] = v
    try:
        spec = importlib.util.spec_from_file_location(module_name, module_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        for k, old in saved.items():
            if old is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = old


def _build_evaluator_stubs():
    lc_msgs = types.ModuleType("langchain_core.messages")

    class _BaseMsg:
        type = "base"

        def __init__(self, content="", **kwargs):
            self.content = content
            for k, v in kwargs.items():
                setattr(self, k, v)

    class HumanMessage(_BaseMsg):
        type = "human"

    class ToolMessage(_BaseMsg):
        type = "tool"

    lc_msgs.HumanMessage = HumanMessage
    lc_msgs.ToolMessage = ToolMessage

    lc_run = types.ModuleType("langchain_core.runnables")
    lc_run.RunnableConfig = dict

    state_mod = types.ModuleType("app.graph.state")
    state_mod.AgentState = dict

    config_mod = types.ModuleType("app.graph.config")
    config_mod.get_structured_llm = lambda *a, **k: object()
    config_mod.invoke_llm_with_limit = AsyncMock()

    schemas_mod = types.ModuleType("app.graph.schemas")
    schemas_mod.EvaluatorOutput = SimpleNamespace
    schemas_mod.FactCheckResult = SimpleNamespace

    utils_mod = types.ModuleType("app.graph.utils")
    utils_mod.update_token_usage = lambda *a, **k: {}

    settings_mod = types.ModuleType("app.core.settings")
    settings_mod.settings = SimpleNamespace(
        node_limits=SimpleNamespace(fact_checker=1000, evaluator_agent=400),
        max_rework_cycles=2,
        rabbitmq=SimpleNamespace(url="amqp://localhost/"),
        langfuse=SimpleNamespace(host="", public_key="", secret_key=""),
    )

    logger_mod = types.ModuleType("app.core.logger")
    logger_mod.setup_app_logger = lambda name: logging.getLogger(name)

    return {
        "langchain_core": types.ModuleType("langchain_core"),
        "langchain_core.messages": lc_msgs,
        "langchain_core.runnables": lc_run,
        "app.graph.state": state_mod,
        "app.graph.config": config_mod,
        "app.graph.schemas": schemas_mod,
        "app.graph.utils": utils_mod,
        "app.core.settings": settings_mod,
        "app.core.logger": logger_mod,
    }


def test_deterministic_checks_reads_statement_and_evidence_without_range_false_positive():
    stubs = _build_evaluator_stubs()
    evaluator = _load_module_with_stubs(
        AGENT_ROOT / "app" / "graph" / "nodes" / "evaluator.py",
        "_test_evaluator_det",
        stubs,
    )

    # Bad finding using real Finding schema keys ('statement', 'evidence')
    bad_findings = [
        {
            "statement": "Giá vé xe Long Vân là -500,000 VND khởi hành ngày 01/01/2020",
            "evidence": "Giá ưu đãi 0 VND",
            "confidence": 0.9,
        }
    ]
    violations = evaluator._run_deterministic_checks(bad_findings)
    assert any("-500,000" in v for v in violations)
    assert any("'0'" in v for v in violations)
    assert any("01/01/2020" in v for v in violations)

    # Valid range must NOT trigger false positive on the dash between numbers
    good_findings = [
        {
            "statement": "Giá vé Long Vân Limousine từ 350.000 - 450.000 VND/lượt, tổng 1.400.000 - 1.800.000 VND.",
            "evidence": "https://vexere.com/vi-VN/xe-long-van-limousine",
            "confidence": 0.95,
        }
    ]
    assert evaluator._run_deterministic_checks(good_findings) == []


def test_fact_checker_uses_tool_observations_from_state():
    stubs = _build_evaluator_stubs()

    class _FakeFCResult:
        is_consistent = False
        consistency_score = 0.2
        contradictions = ["Claimed 4,000,000 VND but tool states 400,000 VND/ticket"]
        ungrounded_claims = []
        verification_status = "verified"

        def model_dump(self):
            return {
                "is_consistent": self.is_consistent,
                "consistency_score": self.consistency_score,
                "contradictions": self.contradictions,
                "ungrounded_claims": self.ungrounded_claims,
                "verification_status": self.verification_status,
            }

    stubs["app.graph.config"].invoke_llm_with_limit = AsyncMock(return_value=(_FakeFCResult(), SimpleNamespace()))
    evaluator = _load_module_with_stubs(
        AGENT_ROOT / "app" / "graph" / "nodes" / "evaluator.py",
        "_test_evaluator_fc",
        stubs,
    )

    state = {
        "messages": [],  # Even with empty messages, state['tool_observations'] must be honored
        "tool_observations": ["Long Vân Limousine TP.HCM - Đà Lạt: 400,000 VND/vé/chiều"],
        "extracted_findings": [{"statement": "Giá xe giường nằm Long Vân 4 triệu VND", "confidence": 0.8}],
    }
    res = asyncio.run(evaluator.node_fact_checker(state))
    assert res["fact_check_result"]["verification_status"] == "verified"
    assert res["fact_check_result"]["consistency_score"] == 0.2
    stubs["app.graph.config"].invoke_llm_with_limit.assert_awaited_once()


def test_shadow_eval_worker_passes_observations_action_history_and_emits_langfuse():
    stubs = _build_evaluator_stubs()
    captured = {}

    async def fake_fact_checker(state):
        captured["fc_messages_len"] = len(state["messages"])
        captured["fc_tool_obs"] = state["tool_observations"]
        return {
            "fact_check_result": {
                "is_consistent": True,
                "consistency_score": 0.92,
                "contradictions": [],
                "verification_status": "verified",
            }
        }

    async def fake_evaluator(state):
        captured["eval_action_history"] = state["action_history"]
        captured["eval_scope"] = state["eval_scope"]
        return {
            "tool_quality_score": 9,
            "evidence_quality_score": 9,
            "citation_quality_score": 8,
            "freshness_score": 9,
        }

    emit_mock = AsyncMock()
    eval_nodes_mod = types.ModuleType("app.graph.nodes.evaluator")
    eval_nodes_mod.node_fact_checker = fake_fact_checker
    eval_nodes_mod.node_evaluator_agent = fake_evaluator

    langfuse_scores_mod = types.ModuleType("app.core.langfuse_scores")
    langfuse_scores_mod.emit_quality_scores_to_langfuse = emit_mock

    aio_pika_mod = types.ModuleType("aio_pika")

    worker_stubs = {
        **stubs,
        "aio_pika": aio_pika_mod,
        "app.graph.nodes.evaluator": eval_nodes_mod,
        "app.core.langfuse_scores": langfuse_scores_mod,
    }
    worker = _load_module_with_stubs(
        AGENT_ROOT / "app" / "services" / "background_tasks" / "shadow_eval_worker.py",
        "_test_shadow_eval_worker",
        worker_stubs,
    )

    payload = {
        "session_id": "sess-dalat-01",
        "trace_id": "trace-xyz-123",
        "objective": "Lên lịch trình Đà Lạt 2 người đi xe Long Vân",
        "executor_output": "Lịch trình 3N2Đ Đà Lạt...",
        "findings": [{"statement": "Giá vé Long Vân 400k/lượt", "confidence": 0.9}],
        "tool_observations": ["[1] Source: VeXeRe\nLink: https://vexere.com\nFact: 400k/lượt"],
        "action_history": ["search_web(query='giá vé Long Vân Limousine TP.HCM Đà Lạt')"],
        "eval_scope": "final_response",
    }

    asyncio.run(worker.process_eval_event(payload))

    assert captured["fc_messages_len"] == 1
    assert len(captured["fc_tool_obs"]) == 1
    assert captured["eval_action_history"] == payload["action_history"]
    assert captured["eval_scope"] == "final_response"
    emit_mock.assert_awaited_once()
    emitted_trace_id, emitted_state = emit_mock.await_args.args
    assert emitted_trace_id == "trace-xyz-123"
    assert emitted_state["tool_quality_score"] == 9
    assert emitted_state["fact_check_result"]["consistency_score"] == 0.92


def test_shadow_eval_moved_from_extractor_to_final_synthesizer():
    extractor_src = (AGENT_ROOT / "app" / "graph" / "nodes" / "extractor.py").read_text(encoding="utf-8")
    synthesizer_src = (AGENT_ROOT / "app" / "graph" / "nodes" / "synthesizer.py").read_text(encoding="utf-8")
    assert "publish_shadow_eval(" not in extractor_src
    assert "publish_shadow_eval(" in synthesizer_src
    assert 'eval_scope="final_response"' in synthesizer_src
