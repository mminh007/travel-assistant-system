"""Unit tests for ISS-023: Tool binding sync, ToolNode LOCAL_TOOLS merge, DevGraph lock, and source preservation."""
import asyncio
import importlib.util
import logging
import re
import sys
import types
import weakref
from pathlib import Path
from types import SimpleNamespace


AGENT_ROOT = Path(__file__).resolve().parents[2]


def _load_module_with_stubs(module_path: Path, module_name: str, stubs: dict):
    """Loads a Python module file in isolation with temporary sys.modules stubs if needed."""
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


def test_mcp_override_and_tool_registry_resolution():
    fake_search_web = SimpleNamespace(name="search_web")
    fake_calc = SimpleNamespace(name="calculate_execution_time")
    fake_hotel = SimpleNamespace(name="search_hotel_database")

    # Minimal stubs so test executes cleanly on both Docker and bare host Python
    logger_mod = types.ModuleType("app.core.logger")
    logger_mod.setup_app_logger = lambda name: logging.getLogger(name)
    jwt_mod = types.ModuleType("app.core.helpers.jwt_helper")
    jwt_mod.sign_jwt = lambda *a, **k: "tok"
    settings_mod = types.ModuleType("app.core.settings")
    settings_mod.settings = SimpleNamespace(mcp=SimpleNamespace(jwt_secret="s"))
    mcp_mod = types.ModuleType("mcp")
    mcp_mod.ClientSession = object
    mcp_mod.StdioServerParameters = object
    mcp_stdio = types.ModuleType("mcp.client.stdio")
    mcp_stdio.stdio_client = lambda *a, **k: None
    adapters_tools = types.ModuleType("langchain_mcp_adapters.tools")
    adapters_tools.load_mcp_tools = lambda *a, **k: None
    lc_tools = types.ModuleType("langchain_core.tools")
    lc_tools.BaseTool = object
    local_tools_mod = types.ModuleType("app.mcp.local_tools")
    local_tools_mod.LOCAL_TOOLS = [fake_hotel]

    base_stubs = {
        "app.core.logger": logger_mod,
        "app.core.helpers.jwt_helper": jwt_mod,
        "app.core.settings": settings_mod,
        "mcp": mcp_mod,
        "mcp.client": types.ModuleType("mcp.client"),
        "mcp.client.stdio": mcp_stdio,
        "langchain_mcp_adapters": types.ModuleType("langchain_mcp_adapters"),
        "langchain_mcp_adapters.tools": adapters_tools,
        "langchain_core": types.ModuleType("langchain_core"),
        "langchain_core.tools": lc_tools,
        "app.mcp.local_tools": local_tools_mod,
    }

    mcp_client = _load_module_with_stubs(
        AGENT_ROOT / "app" / "mcp" / "mcp_client.py",
        "_test_mcp_client",
        base_stubs,
    )
    registry_stubs = {**base_stubs, "app.mcp.mcp_client": mcp_client}
    tool_registry = _load_module_with_stubs(
        AGENT_ROOT / "app" / "mcp" / "tool_registry.py",
        "_test_tool_registry",
        registry_stubs,
    )

    # Before override (simulates LangGraph Studio where global mcp_manager is empty)
    assert mcp_client.get_mcp_tools() == []
    before_names = [t.name for t in tool_registry.get_tools_by_domain("travel")]
    assert before_names == ["search_hotel_database"]

    # After set_active_mcp_tools (simulates DevGraph syncing _dev_mcp_manager)
    mcp_client.set_active_mcp_tools([fake_search_web, fake_calc])
    after_names = [t.name for t in tool_registry.get_tools_by_domain("travel")]
    assert after_names == ["search_web", "search_hotel_database"]
    assert "calculate_execution_time" not in after_names

    # Reset override cleanly
    mcp_client.set_active_mcp_tools(None)
    assert mcp_client.get_mcp_tools() == []


def test_extract_sources_from_tool_messages():
    src = AGENT_ROOT / "app" / "graph" / "nodes" / "synthesizer.py"
    code = src.read_text(encoding="utf-8")
    ns = {"re": re}
    start = code.index("_URL_PATTERN")
    end = code.index("async def node_final_synthesizer")
    exec(code[start:end], ns)
    _extract_sources_from_tool_messages = ns["_extract_sources_from_tool_messages"]

    tavily_msg = SimpleNamespace(
        type="tool",
        content=(
            "[1] Source: VeXeRe - Long Vân Limousine TP.HCM đi Đà Lạt\n"
            "   Link: https://vexere.com/vi-VN/xe-long-van-limousine\n"
            "   Fact: Giá vé từ 350.000đ - 450.000đ/lượt.\n\n"
        ),
    )
    hotel_msg = SimpleNamespace(
        type="tool",
        content="🏨 **Dalat Palace Heritage Hotel** (5★) — Đà Lạt\n   Giá từ: 2,500,000 VND/đêm\n",
    )
    ai_msg = SimpleNamespace(type="ai", content="https://should-be-ignored.example.com")

    sources = _extract_sources_from_tool_messages([tavily_msg, hotel_msg, ai_msg])
    assert any("vexere.com/vi-VN/xe-long-van-limousine" in s for s in sources)
    assert any("Dalat Palace Heritage Hotel" in s for s in sources)
    assert all("should-be-ignored" not in s for s in sources)


def test_dev_lock_returns_same_instance_on_same_loop():
    """Verifies _get_dev_lock() returns a stable Lock per running event loop in Python 3.10+."""
    src = AGENT_ROOT / "app" / "graph" / "workflow.py"
    code = src.read_text(encoding="utf-8")
    start = code.index("_dev_mcp_locks:")
    end = code.index("async def _get_dev_tools")
    ns = {"asyncio": asyncio, "weakref": weakref}
    exec(code[start:end], ns)
    _get_dev_lock = ns["_get_dev_lock"]

    async def _check():
        lock1 = _get_dev_lock()
        lock2 = _get_dev_lock()
        assert lock1 is lock2

    asyncio.run(_check())


def test_build_workflow_merges_local_tools_into_tool_node():
    """Verifies build_workflow() always includes LOCAL_TOOLS alongside MCP tools in ToolNode."""
    src = AGENT_ROOT / "app" / "graph" / "workflow.py"
    code = src.read_text(encoding="utf-8")
    assert "list(mcp_tools or []) + list(LOCAL_TOOLS)" in code
    assert "set_active_mcp_tools(mcp_tools)" in code
    assert "clear_bound_llm_cache()" in code
