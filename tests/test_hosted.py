"""Hosted files: roots, HTTPS downloads, size limits and cleanup."""

from __future__ import annotations

import httpx
import pytest

from yoraito_core import hosted
from yoraito_core.hosted import HostedFileError, HostedFileNotFound, HostedFileTooLarge, HostedFileUnsupported


def _xlsx(path):
    path.write_bytes(b"not really a workbook")
    return path


def test_a_local_file_is_used_when_no_roots_are_set(tmp_path, monkeypatch):
    monkeypatch.delenv("YORAITO_MCP_ROOTS", raising=False)
    monkeypatch.delenv("YORAITO_MCP_HOSTED", raising=False)
    path = _xlsx(tmp_path / "model.xlsx")
    assert hosted.local_path(str(path), suffixes={".xlsx"}) == path.resolve()


def test_roots_refuse_a_file_outside_them(tmp_path, monkeypatch):
    inside = tmp_path / "inside"
    inside.mkdir()
    allowed = _xlsx(inside / "ok.xlsx")
    outside = _xlsx(tmp_path / "outside.xlsx")
    monkeypatch.setenv("YORAITO_MCP_ROOTS", str(inside))
    assert hosted.local_path(str(allowed), suffixes={".xlsx"}) == allowed.resolve()
    with pytest.raises(HostedFileError, match="outside the folders"):
        hosted.local_path(str(outside), suffixes={".xlsx"})


def test_hosted_mode_refuses_a_local_path_without_roots(tmp_path, monkeypatch):
    monkeypatch.delenv("YORAITO_MCP_ROOTS", raising=False)
    monkeypatch.setenv("YORAITO_MCP_HOSTED", "1")
    path = _xlsx(tmp_path / "model.xlsx")
    with pytest.raises(HostedFileError, match="HTTPS URL"):
        hosted.local_path(str(path), suffixes={".xlsx"})


def test_a_missing_file_and_a_bad_suffix_are_refused(tmp_path):
    with pytest.raises(HostedFileNotFound):
        hosted.local_path(str(tmp_path / "missing.xlsx"))
    path = tmp_path / "model.xls"
    path.write_bytes(b"x")
    with pytest.raises(HostedFileUnsupported):
        hosted.local_path(str(path), suffixes={".xlsx"})


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/model.xlsx",
    "http://localhost/model.xlsx",
    "http://10.0.0.1/model.xlsx",
    "http://192.168.1.5/model.xlsx",
    "http://[::1]/model.xlsx",
    "ftp://example.com/model.xlsx",
    "file:///tmp/model.xlsx",
])
def test_a_private_or_non_http_url_is_refused(url):
    with pytest.raises(HostedFileError):
        hosted.download(url, suffixes={".xlsx"})


def test_a_downloaded_file_is_returned_and_removed():
    def handler(request):
        return httpx.Response(200, headers={"content-type": "application/octet-stream"}, content=b"abc")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    path = hosted.download("https://93.184.216.34/model.xlsx", client=client, suffixes={".xlsx"})
    try:
        assert path.read_bytes() == b"abc"
    finally:
        path.unlink(missing_ok=True)


def test_a_redirect_is_followed():
    def handler(request):
        if request.url.path == "/start.xlsx":
            return httpx.Response(302, headers={"location": "/next.xlsx"})
        return httpx.Response(200, headers={"content-type": "text/csv"}, content=b"a,b\n1,2\n")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    path = hosted.download("https://93.184.216.34/start.xlsx", client=client, suffixes={".xlsx"})
    try:
        assert path.suffix == ".xlsx"
        assert path.read_bytes() == b"a,b\n1,2\n"
    finally:
        path.unlink(missing_ok=True)


def test_an_oversized_download_is_refused(monkeypatch):
    monkeypatch.setattr(hosted, "MAX_BYTES", 4)

    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/csv"}, content=b"12345")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(HostedFileTooLarge):
        hosted.download("https://93.184.216.34/model.csv", client=client, suffixes={".csv"})


def test_source_file_deletes_the_downloaded_copy(tmp_path, monkeypatch):
    downloaded = tmp_path / "model.csv"
    downloaded.write_bytes(b"a,b\n1,2\n")
    monkeypatch.setattr(hosted, "download", lambda url, suffixes=None: downloaded)
    with hosted.source_file("https://93.184.216.34/model.csv", suffixes={".csv"}) as path:
        assert path.is_file()
    assert not downloaded.exists()
