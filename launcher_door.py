"""Pacing inside the launcher, at launcher.reporting.zone/pacing.

The launcher signs the person in and passes /pacing requests here with a shared
token and the sign-in email. Such a request needs no second login, and every
address in what goes back gets /pacing in front. Pages are built and cached
once, without the prefix, so both addresses share the same copy.
"""
from __future__ import annotations

import hmac
import json
import os
import re
from urllib.parse import urlsplit

PREFIX = "/pacing"
TOKEN_HEADER = "HTTP_X_LAUNCHER_TOKEN"
EMAIL_HEADER = "HTTP_X_LAUNCHER_EMAIL"
PAGE_HEADER = "HTTP_X_LAUNCHER_PAGE"  # a form sent from a page drawn in the launcher: which page
KEY = "pacing.launcher_email"  # in environ only on a request the launcher passed on

_TEXT = ("text/html", "text/javascript", "application/javascript", "text/css")


def _tokens() -> list[str]:
    return [t for t in (os.getenv("EXPORT_TOKEN", ""), os.getenv("SA_ALERTS_TOKEN", "")) if t]


def email(environ) -> str | None:
    """The sign-in email ("" when the launcher has none), or None for a request straight to pacing."""
    return environ.get(KEY)


def buyer_of(address: str | None, buyers) -> str | None:
    """The buyer whose first name starts the email. None when no one or more than one fits."""
    local = (address or "").split("@")[0].lower()
    if not local:
        return None
    hits = [b for b in buyers if b and local.startswith(b.split()[0].lower())]
    return hits[0] if len(hits) == 1 else None


# The old address. Its pages open in the launcher (kiri 1/1); everything else there (APIs, saves, exports, scripts) answers as before.
OLD_HOST = "pacing.reporting.zone"
LAUNCHER = "https://launcher.reporting.zone/"
_PAGE = re.compile(r"/(?:(?:home|my-day|pinned|monthly|data|data/db-activity|timings|orders/\d+(?:/budgeting|/details/\d+)?)/?)?")


def forward_to(request) -> str | None:
    """Where a page opened at the old address is in the launcher, or None to answer it here. FORWARD_PAGES=0 turns it off."""
    if (request.method != "GET" or request.host.lower() != OLD_HOST or email(request.environ) is not None
            or os.getenv("FORWARD_PAGES", "1") == "0"
            # only an address opened in a tab: an old tab still open keeps loading its own parts
            or request.headers.get("Sec-Fetch-Mode") != "navigate" or request.headers.get("Sec-Fetch-Dest") != "document"):
        return None
    path, query = request.path, request.query_string.decode("latin-1")
    if path in ("/login", "/logout"):
        path, query = request.args.get("next", "/"), ""
        if not _PAGE.fullmatch(path):
            path = "/"
    if not _PAGE.fullmatch(path):
        return None
    return LAUNCHER + "#pacing" + ("" if path == "/" and not query else path) + (f"?{query}" if query else "")


class LauncherDoor:
    def __init__(self, app, wsgi_app):
        self.wsgi_app = wsgi_app
        self._app = app
        self._known = None

    def _paths(self) -> re.Pattern:
        # first path parts of this app's own routes: what a quoted "/..." in a page or script can point at.
        # After a + it's the end of another site's address (sarecs.js: Insights + '/api/line_recs/')
        if self._known is None:
            first = {r.rule.split("/")[1] for r in self._app.url_map.iter_rules()} - {""}
            first = {f for f in first if "<" not in f}
            names = "|".join(sorted(map(re.escape, first)))
            self._known = re.compile(r"""(?<!\+ )(?<!\+)(["'`(])/(?=(?:%s)(?:[/?#"'`)&]|$))""" % names)
        return self._known

    def _prefixed(self, text: str, html: bool) -> str:
        if html:
            text = re.sub(r"""(\s(?:href|src|action|formaction)=["'])/(?!/)""", rf"\1{PREFIX}/", text)
        return self._paths().sub(rf"\1{PREFIX}/", text)

    def __call__(self, environ, start_response):
        sent = environ.pop(TOKEN_HEADER, "")
        address = environ.pop(EMAIL_HEADER, "")
        page = environ.pop(PAGE_HEADER, "")
        environ.pop(KEY, None)
        if not sent or not any(hmac.compare_digest(t.encode(), sent.encode()) for t in _tokens()):
            return self.wsgi_app(environ, start_response)
        environ[KEY] = address.strip().lower()[:120]

        host = f"{environ.get('wsgi.url_scheme', 'http')}://{environ.get('HTTP_HOST', '')}"
        back = urlsplit(environ.get("HTTP_REFERER", ""))
        if back.path.startswith(PREFIX + "/"):
            environ["HTTP_REFERER"] = host + back.path[len(PREFIX):] + (f"?{back.query}" if back.query else "")

        if page.startswith("/") and not page.startswith("//"):
            environ["HTTP_REFERER"] = host + page
        else:
            page = ""

        held: dict = {}

        def start(status, headers, exc_info=None):
            kind = next((v for k, v in headers if k.lower() == "content-type"), "").split(";")[0]
            coded = any(k.lower() == "content-encoding" for k, _ in headers)
            out = []
            for k, v in headers:
                low = k.lower()
                if low == "location":
                    if v.startswith(host + "/"):
                        v = v[len(host):]
                    if v.startswith("/") and not v.startswith("//"):
                        v = PREFIX + v
                elif low == "set-cookie":
                    v = re.sub(r"(?i)(;\s*path=)/(?=;|$)", rf"\1{PREFIX}", v)
                out.append((k, v))
            if page and status.startswith("3") and any(k.lower() == "location" for k, _ in out):
                # a browser follows a redirect out of sight and drops its #part, so say where it goes instead
                held.update(status="200 OK", exc=exc_info, go=next(v for k, v in out if k.lower() == "location"), html=False,
                            headers=[("Content-Type", "application/json")] + [(k, v) for k, v in out if k.lower() == "set-cookie"])
                return lambda data: None
            if kind in _TEXT and not coded and not status.startswith("304"):
                held.update(status=status, headers=out, html=kind == "text/html", exc=exc_info)
                return lambda data: held.setdefault("early", []).append(data)
            return start_response(status, out, exc_info) if exc_info else start_response(status, out)

        body = self.wsgi_app(environ, start)
        if not held:
            return body
        try:
            raw = b"".join([*held.get("early", []), *body])
        finally:
            if hasattr(body, "close"):
                body.close()
        if "go" in held:
            raw = json.dumps({"go": held["go"]}).encode()
            held["headers"].append(("Content-Length", str(len(raw))))
        elif environ.get("REQUEST_METHOD") != "HEAD":
            raw = self._prefixed(raw.decode("utf-8"), held["html"]).encode("utf-8")
            held["headers"] = [(k, v) for k, v in held["headers"] if k.lower() != "content-length"]
            held["headers"].append(("Content-Length", str(len(raw))))
        start_response(held["status"], held["headers"])
        return [raw]
