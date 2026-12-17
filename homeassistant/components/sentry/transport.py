"""Sentry transport that tells Home Assistant why envelopes were dropped."""

from collections import Counter
from collections.abc import Callable
from typing import override

from sentry_sdk.transport import HttpTransport

# Sentry answers these when the DSN's key or project no longer exists
REJECTED_REASONS = frozenset({"status_401", "status_403"})


def make_transport_class(
    on_rejected: Callable[[], None],
) -> tuple[type[HttpTransport], Counter[str]]:
    """Return a transport class and the counter of its dropped envelopes.

    The SDK creates the transport itself, so it is configured with a class
    bound to this config entry.
    """
    dropped: Counter[str] = Counter()

    class HomeAssistantTransport(HttpTransport):
        """HTTP transport that reports dropped envelopes."""

        @override
        def on_dropped_event(self, reason: str) -> None:
            """Count a dropped envelope, called from the transport's worker."""
            dropped[reason] += 1
            if reason in REJECTED_REASONS and dropped[reason] == 1:
                on_rejected()

    return HomeAssistantTransport, dropped
