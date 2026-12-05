"""Files for a hosted server: a local path inside allowed roots, or an HTTPS URL.

Local tools read the user's disk. A hosted MCP server cannot, so a remote client passes a signed HTTPS URL;
this module downloads it to a temporary path, refuses private or local hosts, caps the size and deletes the
copy after use. A tool that serves both modes calls :func:`source_file`.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable
from urllib.parse import urljoin, urlsplit

import httpx

MAX_BYTES = 200 * 1024 * 1024
TIMEOUT_SECONDS = 60.0
MAX_REDIRECTS = 3
CONTENT_TYPES = {
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.ms-excel": ".xlsx",
    "text/csv": ".csv",
    "application/csv": ".csv",
    "text/plain": ".csv",
    "application/octet-stream": None,
}


class HostedFileError(Exception):
    """A safe message for the caller; the detail stays in the server log."""


class HostedFileNotFound(HostedFileError):
    pass


class HostedFileTooLarge(HostedFileError):
    pass


class HostedFileUnsupported(HostedFileError):
    pass


def hosted() -> bool:
    """Whether this process serves remote users (set by the hosted deployment)."""
    return os.environ.get("YORAITO_MCP_HOSTED", "").strip().lower() in ("1", "true", "yes", "on")


def roots() -> list[Path]:
    """The local folders a hosted server may read, from ``YORAITO_MCP_ROOTS`` (path-separator separated)."""
    raw = os.environ.get("YORAITO_MCP_ROOTS", "").strip()
    return [Path(part).expanduser().resolve() for part in raw.split(os.pathsep) if part.strip()]


def is_url(value: str) -> bool:
    return value.strip().lower().startswith(("http://", "https://"))


def local_path(value: str, *, suffixes: Iterable[str] | None = None) -> Path:
    """A local file, restricted to the configured roots and refused in hosted mode without them."""
    path = Path(value).expanduser()
    try:
        resolved = path.resolve()
    except OSError:
        raise HostedFileNotFound("The file was not found.") from None
    if not resolved.is_file():
        raise HostedFileNotFound("The file was not found.")
    allowed = roots()
    if allowed and not any(resolved.is_relative_to(root) for root in allowed):
        raise HostedFileError("This file is outside the folders this server is allowed to read.")
    if hosted() and not allowed:
        raise HostedFileError("A hosted server reads files from an HTTPS URL, not a local path.")
    wanted = {suffix.lower() for suffix in suffixes} if suffixes else None
    if wanted and resolved.suffix.lower() not in wanted:
        raise HostedFileUnsupported(f"Use one of: {', '.join(sorted(wanted))}.")
    if resolved.stat().st_size > MAX_BYTES:
        raise HostedFileTooLarge(f"The file is larger than {MAX_BYTES // 1024 // 1024} MB.")
    return resolved


def _public_host(host: str) -> None:
    """Refuse loopback, private and link-local addresses so a URL cannot reach the server's network."""
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            addresses = [ipaddress.ip_address(info[4][0]) for info in socket.getaddrinfo(host, None)]
        except (OSError, ValueError):
            raise HostedFileError("The URL's host could not be resolved.") from None
    for address in addresses:
        if (address.is_private or address.is_loopback or address.is_link_local or address.is_reserved
                or address.is_multicast or address.is_unspecified):
            raise HostedFileError("The URL points to a private or local address.")


def _suffix(url: str, content_type: str, suffixes: Iterable[str] | None) -> str:
    allowed = {suffix.lower() for suffix in suffixes} if suffixes else None
    suffix = Path(urlsplit(url).path).suffix.lower()
    if allowed is None or suffix in allowed:
        if suffix:
            return suffix
    by_type = CONTENT_TYPES.get(content_type.split(";", 1)[0].strip().lower())
    if by_type and (allowed is None or by_type in allowed):
        return by_type
    raise HostedFileUnsupported("The URL must point to a supported file type"
                                + (f" ({', '.join(sorted(allowed))})." if allowed else "."))


def download(url: str, *, client: httpx.Client | None = None, suffixes: Iterable[str] | None = None) -> Path:
    """Download a model file to a temporary path. The caller deletes it."""
    current = url.strip()
    owns_client = client is None
    client = client or httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False)
    try:
        for _ in range(MAX_REDIRECTS + 1):
            parts = urlsplit(current)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise HostedFileError("Use an http:// or https:// URL.")
            _public_host(parts.hostname)
            with client.stream("GET", current) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        raise HostedFileError("The URL redirected without a destination.")
                    current = urljoin(current, location)
                    continue
                if response.status_code != 200:
                    raise HostedFileError(f"The URL returned HTTP {response.status_code}.")
                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > MAX_BYTES:
                    raise HostedFileTooLarge(f"The file is larger than {MAX_BYTES // 1024 // 1024} MB.")
                suffix = _suffix(current, response.headers.get("content-type", ""), suffixes)
                with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as target:
                    size = 0
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > MAX_BYTES:
                            target.close()
                            Path(target.name).unlink(missing_ok=True)
                            raise HostedFileTooLarge(f"The file is larger than {MAX_BYTES // 1024 // 1024} MB.")
                        target.write(chunk)
                return Path(target.name)
        raise HostedFileError("The URL redirected too many times.")
    finally:
        if owns_client:
            client.close()


@contextmanager
def source_file(value: str, *, suffixes: Iterable[str] | None = None):
    """Yield a local path for a path or URL, and delete a downloaded copy afterwards."""
    if is_url(value):
        path = download(value, suffixes=suffixes)
        try:
            yield path
        finally:
            path.unlink(missing_ok=True)
    else:
        yield local_path(value, suffixes=suffixes)
