"""The rules every Yoraito MCP server hands to the AI client.

They restate the products' AI boundary in terms of tools: the model chooses
tools and explains results; code computes every number; anything that changes
data is proposed and a person approves it.
"""

from __future__ import annotations

AI_BOUNDARY = """\
Rules for using these tools:
- Every number you report must come from a tool result. Do not calculate, estimate or round figures yourself; \
if a total or ratio is needed, get it from a tool (for example a SQL query) and quote it as returned.
- Say where numbers came from: the company, the as-of date or period, and the snapshot id when the tool returned one. \
If a tool returns no snapshot id, do not mention one.
- If a tool returns no data or an error, say so plainly. Do not fill gaps with assumptions.
- Tools that change something (start a sync, change a schedule, write a file) are marked as such. \
Describe what will happen and let the user confirm before calling them.
- Never ask for, display or store passwords, API keys or tokens."""


def server_instructions(product: str, workflow: str) -> str:
    """Instructions for one product's server: what it is for, its workflow, then the shared rules."""
    return f"{product.strip()}\n\n{workflow.strip()}\n\n{AI_BOUNDARY}"
