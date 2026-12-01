"""HTTP helpers. Uses the Windows certificate store (truststore) so corporate
TLS inspection works without disabling certificate verification."""
import os
import threading

try:  # must run before requests/urllib3 create SSL contexts
    import truststore
    truststore.inject_into_ssl()
except Exception:  # pragma: no cover - truststore optional off-Windows
    pass

import requests

# Honest, identifiable client string (public-data scraping etiquette): says what the tool is and where
# to find it, instead of impersonating a browser. Override with LARAIN_USER_AGENT.
UA = os.environ.get("LARAIN_USER_AGENT") or \
    "lacounty-storm/1.0 (+https://github.com/samuelhwang35/lacounty-storm; open-source rain-gauge archive)"

_local = threading.local()


def session() -> requests.Session:
    s = getattr(_local, "s", None)
    if s is None:
        s = requests.Session()
        s.headers.update({
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/json,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })
        _local.s = s
    return s


def get(url, **kw) -> requests.Response:
    kw.setdefault("timeout", 60)
    return session().get(url, **kw)
