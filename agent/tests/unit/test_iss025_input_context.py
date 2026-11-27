"""Unit tests for ISS-025: Bounded compact history, TravelSlots merging, constraint capping, and checkpointer safety."""
import ast
import importlib.util
import logging
import sys
import types
from pathlib import Path
from types import SimpleNamespace


AGENT_ROOT = Path(__file__).resolve().parents[2]


def _load_utils_module():
    """Loads app/graph/utils.py cleanly with minimal stubs when external deps aren't installed."""
    saved = {}

    class _FakeEncoding:
        def encode(self, text: str) -> list[str]:
            return text.split()

        def decode(self, tokens: list[str]) -> str:
            return " ".join(tokens)

    fake_tiktoken = types.ModuleType("tiktoken")
    fake_tiktoken.encoding_for_model = lambda _m: _FakeEncoding()
    fake_tiktoken.get_encoding = lambda _e: _FakeEncoding()

    logger_mod = types.ModuleType("app.core.logger")
    logger_mod.setup_app_logger = lambda name: logging.getLogger(name)
    metrics_mod = types.ModuleType("app.core.metrics")
    for attr in (
        "NODE_INPUT_TOKENS",
        "NODE_OUTPUT_TOKENS",
        "TOKEN_USAGE_COUNTER",
        "ESTIMATED_COST_GAUGE",
        "COST_PER_TIER_HISTOGRAM",
    ):
        setattr(metrics_mod, attr, None)
    cost_mod = types.ModuleType("app.core.cost_model")
    cost_mod.get_token_cost = lambda *a, **k: (0.0, 0.0, 0.0)
    settings_mod = types.ModuleType("app.core.settings")
    settings_mod.settings = SimpleNamespace(llm_provider="vllm")
    state_mod = types.ModuleType("app.graph.state")
    state_mod.AgentState = dict

    stubs = {
        "app.core.logger": logger_mod,
        "app.core.metrics": metrics_mod,
        "app.core.cost_model": cost_mod,
        "app.core.settings": settings_mod,
        "app.graph.state": state_mod,
    }
    try:
        import tiktoken  # noqa: F401
    except ImportError:
        stubs["tiktoken"] = fake_tiktoken

    for k, v in stubs.items():
        saved[k] = sys.modules.get(k)
        sys.modules[k] = v

    try:
        spec = importlib.util.spec_from_file_location("_test_graph_utils", AGENT_ROOT / "app" / "graph" / "utils.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        for k, old in saved.items():
            if old is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = old


def test_build_compact_history_50_turns_overflow_guard():
    utils = _load_utils_module()

    messages = []
    for i in range(50):
        messages.append(SimpleNamespace(type="human", content=f"Câu hỏi số {i}: " + ("đà lạt " * 30)))
        messages.append(SimpleNamespace(type="ai", content="", tool_calls=[{"name": "search_web", "args": {}}]))
        messages.append(SimpleNamespace(type="tool", content=f"TOOL_SECRET_PAYLOAD_{i} " + ("raw_data " * 200)))
        messages.append(SimpleNamespace(type="ai", content=f"Lịch trình số {i}: " + ("chi tiết " * 150)))
    # Current latest user message (must be excluded from prior compact history)
    messages.append(SimpleNamespace(type="human", content="CURRENT_LATEST_TURN_MESSAGE"))

    digest = utils.build_compact_history(messages, max_turns=2, max_ai_chars=120, max_tokens=150)

    assert "TOOL_SECRET_PAYLOAD" not in digest
    assert "CURRENT_LATEST_TURN_MESSAGE" not in digest
    assert "Lịch trình số 49" in digest
    assert "Câu hỏi số 0" not in digest
    assert len(digest.splitlines()) <= 4


def test_merge_travel_slots_multi_turn_and_destination_switch():
    utils = _load_utils_module()

    # Turn 1: user only gives destination
    slots_t1 = utils.merge_travel_slots({}, {"destination": "Đà Lạt", "budget": None, "num_travelers": None})
    assert slots_t1 == {"destination": "Đà Lạt"}

    # Turn 2: user provides people, budget, transport without repeating destination
    slots_t2 = utils.merge_travel_slots(
        slots_t1,
        {
            "destination": None,
            "num_travelers": 2,
            "budget": "10 triệu VND",
            "transport_mode": "Long Vân Limousine",
            "accommodation_pref": "khách sạn trung tâm",
        },
    )
    assert slots_t2["destination"] == "Đà Lạt"
    assert slots_t2["num_travelers"] == 2
    assert slots_t2["budget"] == "10 triệu VND"
    assert slots_t2["transport_mode"] == "Long Vân Limousine"

    # Turn 3: user switches destination -> city-dependent slots must clear!
    slots_t3 = utils.merge_travel_slots(slots_t2, {"destination": "Phú Quốc"})
    assert slots_t3["destination"] == "Phú Quốc"
    assert slots_t3["num_travelers"] == 2
    assert slots_t3["budget"] == "10 triệu VND"
    assert "transport_mode" not in slots_t3
    assert "accommodation_pref" not in slots_t3


def test_merge_user_constraints_dedup_and_cap():
    utils = _load_utils_module()
    existing = [f"constraint {i}" for i in range(1, 7)]
    incoming = ["Constraint 1", "constraint 7", "constraint 8", "constraint 9", "constraint 10"]
    merged = utils.merge_user_constraints(existing, incoming, max_items=8)

    assert len(merged) == 8
    assert merged[-1] == "constraint 10"
    assert len({c.lower() for c in merged}) == 8


def test_chat_stream_initial_state_does_not_overwrite_travel_slots():
    """Ensures AsyncRedisSaver retains travel_slots & user_constraints across turns."""
    src = (AGENT_ROOT / "app" / "services" / "streaming" / "chat_stream_service.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    found_initial_state = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "initial_state" and isinstance(node.value, ast.Dict):
                    found_initial_state = True
                    keys = [k.value for k in node.value.keys if isinstance(k, ast.Constant)]
                    assert "travel_slots" not in keys
                    assert "user_constraints" not in keys
    assert found_initial_state
