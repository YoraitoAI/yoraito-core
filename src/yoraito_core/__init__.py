"""Shared foundation for Yoraito's local-first tools.

Every Yoraito tool (sync, reporting, recon, evidence, lineage, ...) runs on the
user's machine and keeps ledger data there. This package holds the parts they
all need: where files live, how secrets are kept, how the local HTTP API is
guarded, how snapshots are stored and compared, and the source connectors.
"""

__version__ = "0.1.0.dev0"
