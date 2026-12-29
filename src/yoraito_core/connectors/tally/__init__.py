"""TallyPrime connector (XML over HTTP to the TallyPrime on the user's PC)."""

from .client import TallyClient, TallyCompanyNotOpen, TallyError, TallyResponseError, TallyUnavailable

__all__ = ["TallyClient", "TallyCompanyNotOpen", "TallyError", "TallyResponseError", "TallyUnavailable",
           "TallyCompanySettings", "TallyConnector", "tenant_id_for"]


def __getattr__(name: str):
    # The sync connector brings snapshot storage (DuckDB, PyArrow). Load it only when asked for, so the tally_* tools
    # start quickly and their standalone build does not carry both libraries.
    if name in ("TallyCompanySettings", "TallyConnector", "tenant_id_for"):
        from . import connector

        return getattr(connector, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
