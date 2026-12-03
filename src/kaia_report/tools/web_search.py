"""The `web_search` server tool definition.

Lives here rather than in `research/web_researcher.py` so the dependency
graph stays acyclic once the reviewer tool registry exists:
`claude_client -> tools.budget/trace`, `tools.registry -> tools.web_search`,
`panel -> tools.registry`. Leaving the definition in `web_researcher` would
close the loop `claude_client -> registry -> web_researcher -> claude_client`.

Kept as a server-executed tool (Anthropic runs the search loop inside one
API call) rather than reimplemented as a client tool: a client-side version
would add a search API contract of our own plus one network round trip per
turn, for no gain.
"""

WEB_SEARCH_TOOL_TYPE = "web_search_20260318"
DEFAULT_MAX_SEARCHES = 6


def web_search_tool(
    max_uses: int = DEFAULT_MAX_SEARCHES,
    allowed_domains: list[str] | None = None,
    blocked_domains: list[str] | None = None,
) -> dict:
    tool: dict = {
        "type": WEB_SEARCH_TOOL_TYPE,
        "name": "web_search",
        "max_uses": max_uses,
    }
    if allowed_domains:
        tool["allowed_domains"] = allowed_domains
    elif blocked_domains:
        tool["blocked_domains"] = blocked_domains
    return tool
