"""One HTTPS trust store for every request fstk makes.

A python.org Python on macOS ships an *empty* certificate store until its "Install Certificates.command" is run,
so ``urllib`` rejects archive.org with::

    certificate verify failed: self-signed certificate in certificate chain

(archive.org's chain ends in the self-signed Go Daddy root, which is what OpenSSL reports when nothing is trusted).
certifi is a declared dependency, so the environment the launcher builds always has a usable bundle; the system
bundle and OpenSSL's own defaults are loaded too, for an environment built before that. Verification is never
disabled: a machine without any trusted root still fails, but says why.
"""
from __future__ import annotations

import functools
import ssl
from collections.abc import Iterator
from pathlib import Path

#: where Linux distributions and macOS keep the system's trusted roots
SYSTEM_BUNDLES = (
    "/etc/ssl/cert.pem",                     # macOS; also the usual OpenSSL location
    "/etc/ssl/certs/ca-certificates.crt",    # Debian/Ubuntu
    "/etc/pki/tls/certs/ca-bundle.crt",      # Fedora/RHEL
    "/etc/ssl/ca-bundle.pem",                # openSUSE
)


def _bundles() -> Iterator[Path]:
    """Every CA file this machine offers: certifi's, then the system's (skipping ones that are not there)."""
    try:
        import certifi
    except ImportError:
        pass
    else:
        yield Path(certifi.where())
    for name in SYSTEM_BUNDLES:
        path = Path(name)
        if path.is_file():
            yield path


@functools.lru_cache(maxsize=1)
def ssl_context() -> ssl.SSLContext:
    """The context for every HTTPS request: the machine's roots plus certifi's bundle (built once)."""
    context = ssl.create_default_context()
    for bundle in _bundles():
        try:
            context.load_verify_locations(cafile=str(bundle))
        except (OSError, ssl.SSLError):
            continue                    # an unreadable optional bundle must not remove the roots already loaded
    return context


def trust_store_size(context: ssl.SSLContext | None = None) -> int:
    """How many CA certificates the context trusts (0 means every HTTPS request will fail)."""
    return (context or ssl_context()).cert_store_stats().get("x509_ca", 0)
