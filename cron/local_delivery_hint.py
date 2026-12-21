"""The cron hint for a job whose response is only saved (fork): upstream's tells every job that its
final response is delivered to the user, which a ``deliver: local`` (or unset) job's is not.
"""

from __future__ import annotations

from cron import scheduler_delivery as _delivery

_DELIVERY_LOCAL = (
    "DELIVERY: A normal final response is only saved locally; it is "
    "not sent to anyone. Post it elsewhere only if the task below "
    "explicitly tells you where; otherwise do not send it. "
)


def delivery_hint(job: dict, hint: str) -> str:
    """*hint*, its DELIVERY part swapped for a local job. Each result is byte-stable for prompt
    caching. An upstream hint reworded without these markers goes out as it is
    (tests/cron/test_cron_local_delivery_hint.py fails then); no job stops over its wording."""
    if _delivery._normalize_deliver_value(job.get("deliver")) != "local":
        return hint
    head, _, rest = hint.partition("DELIVERY: ")
    _, silent, tail = rest.partition("SILENT: ")
    return head + _DELIVERY_LOCAL + silent + tail if silent else hint
