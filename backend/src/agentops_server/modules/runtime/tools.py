"""The two v1 tools. Neither does I/O, so a run never reaches the network through a tool."""

import hashlib
from typing import Any, Final

# Queries that find nothing, so a branch on count 0 can be exercised.
EMPTY_QUERIES: Final = frozenset({"", "nothing", "no results"})
FIXTURES: Final[dict[str, list[dict[str, str]]]] = {
    "agentops": [
        {"title": "AgentOps overview", "snippet": "Observability for AI agents."},
        {"title": "Tracing agents", "snippet": "Every step of a run is a span."},
    ],
    "llm cost": [
        {"title": "Pricing tokens", "snippet": "Cost comes from versioned model prices."},
    ],
    "retries": [
        {"title": "Backoff with jitter", "snippet": "Retry delays double, with jitter."},
        {"title": "Idempotent steps", "snippet": "A retried step must be safe to repeat."},
        {"title": "Deadlines", "snippet": "A run stops at its global deadline."},
    ],
}
_FALLBACK_TOPICS: Final = ("agents", "tracing", "evaluation", "latency", "tokens", "reliability")


def mock_search(query: str) -> dict[str, Any]:
    """Deterministic fixtures keyed on the normalised query, a hash derived list otherwise."""
    key = " ".join(query.lower().split())
    if key in EMPTY_QUERIES:
        results: list[dict[str, str]] = []
    elif key in FIXTURES:
        results = FIXTURES[key]
    else:
        digest = hashlib.sha256(key.encode("utf-8", "surrogatepass")).digest()
        # The query itself is never echoed, so a result carries no input text.
        topics = [_FALLBACK_TOPICS[byte % len(_FALLBACK_TOPICS)] for byte in digest[1:4]]
        results = [
            {
                "title": f"Result {n + 1} on {topics[n]}",
                "snippet": f"Reference {digest[n + 4 : n + 8].hex()}",
            }
            for n in range(1 + digest[0] % 3)
        ]
    return {"count": len(results), "results": results}


async def run_tool(tool: str, args: dict[str, str]) -> Any:
    if tool == "mock_search":
        return mock_search(args["query"])
    return args["text"]
