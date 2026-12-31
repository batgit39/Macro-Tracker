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
"""

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

MAX_NOTE_LENGTH = 500
LOCAL_HOSTS = ["localhost:*", "127.0.0.1:*"]


def build_server(env) -> MCPServer:
    """Build the MCP server and its tool around this Worker's D1 binding."""
    server = MCPServer("Macro Tracker spike")

    @server.tool()
    async def save_note(text: str) -> dict:
        """Save a short test note, then return it with the five latest notes."""
        if not 0 < len(text) <= MAX_NOTE_LENGTH:
            return {"error": f"text must be 1 to {MAX_NOTE_LENGTH} characters"}
        # A batch counts as one query and succeeds or fails as a whole.
        saved, latest = await env.DB.batch(
            [
                env.DB.prepare(
                    "INSERT INTO spike_notes (text, created_by) VALUES (?, 'claude') "
                    "RETURNING id, text, created_at"
                ).bind(text),
                env.DB.prepare(
                    "SELECT id, text, created_at FROM spike_notes ORDER BY id DESC LIMIT 5"
                ),
            ]
        )
        return {
            "saved": _note(saved.results[0]),
            "latest": [_note(row) for row in latest.results],
        }

    return server


def http_app(server: MCPServer, env):
    """Wrap the server in a fresh ASGI app, good for one request."""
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
