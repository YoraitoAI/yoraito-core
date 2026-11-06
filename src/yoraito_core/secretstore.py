"""Secrets in the operating system's keychain.

macOS Keychain, Windows Credential Manager and the Secret Service on Linux are
reached through the ``keyring`` package. Windows Credential Manager caps one
entry at 2,560 bytes, which ``keyring`` stores as UTF-16, so about 1,280
characters. An Intuit access token can be 4,096 characters. Long values are
therefore split across numbered entries and joined on read.

Nothing in this module logs or prints secret values.
"""

from __future__ import annotations

import threading
from typing import Protocol

# Safe under the Windows limit with room for keyring's own overhead.
CHUNK_CHARS = 1000
_CHUNK_MARKER = "yoraito-chunked:"


class SecretStore(Protocol):
    def get(self, name: str) -> str | None: ...

    def set(self, name: str, value: str) -> None: ...

    def delete(self, name: str) -> None: ...


class MemorySecretStore:
    """In-process store for tests and for ``--no-keychain`` runs."""

    def __init__(self) -> None:
        self._values: dict[str, str] = {}
        self._lock = threading.Lock()

    def get(self, name: str) -> str | None:
        with self._lock:
            return self._values.get(name)

    def set(self, name: str, value: str) -> None:
        with self._lock:
            self._values[name] = value

    def delete(self, name: str) -> None:
        with self._lock:
            self._values.pop(name, None)


class KeyringSecretStore:
    """OS keychain store. ``service`` groups entries, e.g. ``yoraito``."""

    def __init__(self, service: str = "yoraito", backend=None) -> None:
        import keyring

        self._service = service
        self._kr = backend or keyring.get_keyring()

    def get(self, name: str) -> str | None:
        head = self._kr.get_password(self._service, name)
        if head is None or not head.startswith(_CHUNK_MARKER):
            return head
        count = int(head[len(_CHUNK_MARKER) :])
        parts = []
        for i in range(count):
            part = self._kr.get_password(self._service, f"{name}#{i}")
            if part is None:
                # A half-written value is treated as missing, not as truncated data.
                return None
            parts.append(part)
        return "".join(parts)

    def set(self, name: str, value: str) -> None:
        self.delete(name)
        if len(value) <= CHUNK_CHARS:
            self._kr.set_password(self._service, name, value)
            return
        parts = [value[i : i + CHUNK_CHARS] for i in range(0, len(value), CHUNK_CHARS)]
        for i, part in enumerate(parts):
            self._kr.set_password(self._service, f"{name}#{i}", part)
        # The head entry is written last so a crash mid-write leaves no readable value.
        self._kr.set_password(self._service, name, f"{_CHUNK_MARKER}{len(parts)}")

    def delete(self, name: str) -> None:
        import keyring.errors

        head = self._kr.get_password(self._service, name)
        if head is None:
            return
        if head.startswith(_CHUNK_MARKER):
            for i in range(int(head[len(_CHUNK_MARKER) :])):
                try:
                    self._kr.delete_password(self._service, f"{name}#{i}")
                except keyring.errors.PasswordDeleteError:
                    pass
        try:
            self._kr.delete_password(self._service, name)
        except keyring.errors.PasswordDeleteError:
            pass
