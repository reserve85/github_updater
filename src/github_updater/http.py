"""HTTP access that never forwards credentials to another host.

GitHub answers an asset download with a redirect to a signed storage URL on a
different host. ``urllib`` copies every header to the redirect target, so the
``Authorization`` header would leak to the storage host, which may also reject a
request that carries two kinds of authentication.
"""

from __future__ import annotations

from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class _StripAuthOnHostChange(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urlsplit(newurl).netloc != urlsplit(req.full_url).netloc:
            new.remove_header("Authorization")
        return new


_opener = build_opener(_StripAuthOnHostChange)


def urlopen(request: Request, timeout: float):
    """Drop-in for ``urllib.request.urlopen`` with safe redirects."""
    return _opener.open(request, timeout=timeout)


def auth_headers(token: str) -> dict[str, str]:
    """Authorization header for a GitHub token (empty without a token)."""
    if not token:
        return {}
    scheme = "Bearer" if token.startswith("github_pat") else "token"
    return {"Authorization": f"{scheme} {token}"}
