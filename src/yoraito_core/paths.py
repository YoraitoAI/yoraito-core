"""Where Yoraito tools keep their files.

All tools share one home folder so a ledger pulled by yoraito-sync can be read
by yoraito-reporting without copying. Override with the YORAITO_HOME
environment variable (tests and portable installs do this).
"""

from __future__ import annotations

import os
from pathlib import Path


def yoraito_home() -> Path:
    env = os.environ.get("YORAITO_HOME")
    home = Path(env) if env else Path.home() / ".yoraito"
    home.mkdir(parents=True, exist_ok=True)
    return home


def app_dir(app: str) -> Path:
    """Private folder for one tool, for example ``app_dir("sync")``."""
    if not app or any(c in app for c in "/\\.:"):
        raise ValueError(f"invalid app name: {app!r}")
    path = yoraito_home() / app
    path.mkdir(parents=True, exist_ok=True)
    return path


def storage_root() -> Path:
    """Shared ledger storage that every tool reads."""
    path = yoraito_home() / "storage"
    path.mkdir(parents=True, exist_ok=True)
    return path
