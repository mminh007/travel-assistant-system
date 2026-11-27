# app/mcp/tool_registry.py
from typing import List
from langchain_core.tools import BaseTool
from app.core.logger import setup_app_logger
from app.mcp.mcp_client import get_mcp_tools
# Import local tools and combine them
from app.mcp.local_tools import LOCAL_TOOLS

logger = setup_app_logger("ToolRegistry")

# Define tool boundaries for each agent domain.
# When the system grows to 100+ tools, only this registry needs to be updated.
AGENT_TOOL_REGISTRY = {
    "travel": [
        "search_web",
        "search_hotel_database"
    ],
    "support": [
        "search_hotel_database"
    ]
}

def get_tools_by_domain(domain: str) -> List[BaseTool]:
    """
    Optimized O(1) tool lookup path. Resolves registered tools for a given 
    domain against the master list of cached MCP tools + LOCAL_TOOLS.
    
    This fulfills the exact import signature required by app/graph/config.py.
    """
    # Fetch the master pre-loaded tools list from the active client manager cache
    all_mcp_tools = get_mcp_tools() or []

    # Deduplicate by tool name so MCP + LOCAL_TOOLS never produce duplicate bindings
    combined_by_name = {
        tool.name: tool for tool in (list(all_mcp_tools) + list(LOCAL_TOOLS))
    }

    allowed_tool_names = AGENT_TOOL_REGISTRY.get(domain, [])
    resolved_tools = [
        combined_by_name[name] for name in allowed_tool_names
        if name in combined_by_name
    ]
    missing_tools = [
        name for name in allowed_tool_names
        if name not in combined_by_name
    ]
    if missing_tools:
        logger.warning(
            f"[ToolRegistry] Domain '{domain}' missing registered tools: {missing_tools} "
            f"(available={list(combined_by_name.keys())})"
        )

    return resolved_tools

