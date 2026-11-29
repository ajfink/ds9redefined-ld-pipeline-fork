"""One HTTPS trust store for archive.org.

Mac 2026-11-28: a python.org Python on macOS trusts no roots until "Install Certificates.command" is run, so
every ``urllib`` request to archive.org failed with "self-signed certificate in certificate chain" and S02E06
could not be downloaded.
"""
from __future__ import annotations

import ssl
import urllib.error

import pytest

from fstk.core.errors import ToolError
from fstk.core.tls import ssl_context, trust_store_size


def test_the_shared_context_trusts_roots_and_is_built_once():
    context = ssl_context()
    assert context is ssl_context()
    assert trust_store_size(context) > 0
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname    # never weakened


def test_archive_requests_use_the_shared_context(monkeypatch):
    import fstk.tools.archive_http as archive_http

    seen = {}

    class Reply:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *args):
            return b'{"metadata": {"title": "x"}, "files": []}'

    def fake_urlopen(request, timeout=None, context=None):
        seen["context"] = context
        return Reply()

    monkeypatch.setattr(archive_http.urllib.request, "urlopen", fake_urlopen)
    archive_http.ArchiveClient().metadata("DS9-S02E06-LaserDisc-Copies")
    assert seen["context"] is ssl_context()


def test_a_certificate_failure_says_how_to_fix_it():
    reason = ssl.SSLCertVerificationError(
        1, "certificate verify failed: self-signed certificate in certificate chain")

    def refuse(request, timeout, **kwargs):
        raise urllib.error.URLError(reason)

    from fstk.tools.archive_http import ArchiveClient

    with pytest.raises(ToolError) as exc:
        ArchiveClient(opener=refuse).metadata("DS9-S02E06-LaserDisc-Copies")
    text = str(exc.value)
    assert "Restart FromStunToKill" in text and "certifi" in text


def test_catalog_requests_use_the_shared_context(monkeypatch):
    import fstk.catalog.build as build

    seen = {}

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"{}"

    def fake_urlopen(request, timeout=None, context=None):
        seen["context"] = context
        return Reply()

    monkeypatch.setattr(build, "urlopen", fake_urlopen)
    assert build.fetch_json("https://archive.org/metadata/x") == {}
    assert seen["context"] is ssl_context()
