"""The beat schedule."""

from typing import Any, Final

from agentops_server.worker.tasks import REAP_ABANDONED

REAP_INTERVAL_S: Final = 60.0

BEAT_SCHEDULE: Final[dict[str, dict[str, Any]]] = {
    "reap-abandoned-executions": {
        "task": REAP_ABANDONED,
        "schedule": REAP_INTERVAL_S,
        # Expires before the next run, so a stopped worker never comes back to a backlog.
        "options": {"expires": REAP_INTERVAL_S - 10},
    },
}
