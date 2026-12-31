"""MCP half of the Phase 0 spike.

One tool, ``save_note``, writes a row to D1 and reads the latest rows back, so
a single call from Claude proves both directions. It is based on Cloudflare's
``mcp-server`` example and uses the v2 SDK (``MCPServer``, not ``FastMCP``).

The SDK refuses requests whose Host header it doesn't know, and by default it
knows only localhost. The live hostname is passed in as ``PUBLIC_HOST`` instead
of turning that check off.

Cloudflare's ASGI adapter starts and stops the app on every request, but the
SDK's session manager can only be started once. So the server and its tools are
built once and kept, and the thin HTTP app around them is made per request.

The server is built at import time, so it is part of the memory snapshot that
Cloudflare takes at deploy. The D1 binding only exists once a request arrives,
so the tool looks it up when it runs instead of capturing it.
"""

from mcp.server import MCPServer
from mcp.server.request_state import InvalidRequestState, RequestStateSecurity
from mcp.server.transport_security import TransportSecuritySettings

MAX_NOTE_LENGTH = 500
LOCAL_HOSTS = ["localhost:*", "127.0.0.1:*"]


class _NoRequestState:
    """Refuse all "request state", a multi-step feature this server doesn't use.

    The SDK's default makes a random key for it when the server is built, and
    Cloudflare doesn't allow randomness at import time. Refusing needs no key.
    """

    def seal(self, payload: bytes) -> str:
        raise RuntimeError("This server doesn't use request state")

    def unseal(self, token: str) -> bytes:
        raise InvalidRequestState("This server doesn't use request state")


# The Worker's environment, set by http_app before any tool can run. The bindings
# are the same for every request, so sharing them is safe.
_env = None


def _build_server() -> MCPServer:
    """Build the MCP server and its tool."""
    server = MCPServer(
        "Macro Tracker spike",
        request_state_security=RequestStateSecurity(codec=_NoRequestState()),
    )

    @server.tool()
    async def save_note(text: str) -> dict:
        """Save a short test note, then return it with the five latest notes."""
        if not 0 < len(text) <= MAX_NOTE_LENGTH:
            return {"error": f"text must be 1 to {MAX_NOTE_LENGTH} characters"}
        db = _env.DB
        # A batch counts as one query and succeeds or fails as a whole.
        saved, latest = await db.batch(
            [
                db.prepare(
                    "INSERT INTO spike_notes (text, created_by) VALUES (?, 'claude') "
                    "RETURNING id, text, created_at"
                ).bind(text),
                db.prepare(
                    "SELECT id, text, created_at FROM spike_notes ORDER BY id DESC LIMIT 5"
                ),
            ]
        )
        return {
            "saved": _note(saved.results[0]),
            "latest": [_note(row) for row in latest.results],
        }

    return server


server = _build_server()


def http_app(env):
    """Wrap the server in a fresh ASGI app, good for one request."""
    global _env
    _env = env
    public_host = getattr(env, "PUBLIC_HOST", None)
    hosts = LOCAL_HOSTS + ([public_host] if public_host else [])
    return server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(allowed_hosts=hosts),
    )


def _note(row) -> dict:
    """Turn a D1 row into a plain dict."""
    return {"id": row.id, "text": row.text, "created_at": row.created_at}
