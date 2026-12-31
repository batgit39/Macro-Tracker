"""Worker entry point for the Phase 0 spike.

One Cloudflare Worker serves both halves of the backend:

- ``/mcp``    goes to the MCP server (ASGI)
- ``/api/*``  goes to the Flask app (WSGI)

Every request must carry ``Authorization: Bearer <SPIKE_TOKEN>``, because the
address is public. The check runs here, before Flask or MCP see the request, so
neither can be reached without it. The token is never logged.

Flask and the MCP SDK are imported at the top level on purpose. Cloudflare runs
top-level code once at deploy time and stores a memory snapshot, so the cost of
importing them isn't paid by each request.

This is throwaway code. Phase 1 replaces the single token with hashed,
revocable tokens in D1.
"""

import hmac
from urllib.parse import urlsplit

from workers import Response, WorkerEntrypoint, asgi, wsgi

from spike_api import app as flask_app
from spike_mcp import http_app

# How many requests this Worker instance has served. The first one on a new
# instance costs more, so the load script needs to tell them apart.
_served = 0


def _is_authorized(header: str | None, token: str | None) -> bool:
    """Check a bearer header in constant time. A missing secret refuses everyone."""
    if not header or not token:
        return False
    scheme, _, supplied = header.partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(
        supplied.strip().encode(), token.encode()
    )


def _counted(response):
    """Add this instance's request count to the response, for measuring only."""
    global _served
    _served += 1
    response.headers.set("X-Spike-Served", str(_served))
    return response


class Default(WorkerEntrypoint):
    """Check the token, then route the request by its path."""

    async def fetch(self, request):
        token = getattr(self.env, "SPIKE_TOKEN", None)
        if not _is_authorized(request.headers.get("authorization"), token):
            return Response.json({"error": "unauthorized"}, status=401)

        path = urlsplit(request.url).path
        if path == "/mcp":
            # The server is stateless, so there is no stream for GET to open.
            if request.method != "POST":
                return Response("Method not allowed", status=405, headers={"Allow": "POST"})
            return _counted(await asgi.fetch(http_app(self.env), request, self.env))

        if path.startswith("/api/"):
            return _counted(await wsgi.fetch(flask_app, request, self.env))

        return Response("Not found", status=404)
