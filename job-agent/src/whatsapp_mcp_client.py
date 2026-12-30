import asyncio
import json
import os
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import httpx2
from dotenv import load_dotenv
from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider
from mcp.client.auth.oauth2 import TokenStorage, OAuthToken, OAuthClientInformationFull
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientMetadata, AuthorizationCodeResult

from mcp_linkedin_client import parse_tool_result
from state import ROOT

load_dotenv(ROOT / "config" / ".env", override=True)

# The self-hosted whatsapp-mcp Docker container, reached through a
# cloudflared quick tunnel (see /Users/chinmay/claude.md/Project/whatsapp-mcp).
# Kept out of source (config/.env, gitignored) rather than hardcoded — the
# repo is public, and this URL is the address of a personal data server,
# not just an API endpoint. That tunnel's hostname also changes if the
# tunnel process restarts, so update config/.env's WHATSAPP_MCP_URL then.
WHATSAPP_MCP_URL = os.environ.get("WHATSAPP_MCP_URL", "")

# Outside the job-agent repo, same pattern as the LinkedIn/Naukri browser
# profile dirs — this is session state (OAuth tokens), not source.
TOKEN_FILE = Path.home() / ".whatsapp_mcp_client" / "tokens.json"
CALLBACK_PORT = 8765
REDIRECT_URI = f"http://localhost:{CALLBACK_PORT}/callback"


class FileTokenStorage(TokenStorage):
    """Persists OAuth tokens + the dynamically-registered client info to a
    local file, so the one-time browser authorization (authorize_once()
    below) doesn't need to repeat on every run — only when the refresh
    token itself expires or is revoked."""

    def __init__(self, path=TOKEN_FILE):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._data = json.loads(self.path.read_text()) if self.path.exists() else {}

    def _save(self):
        self.path.write_text(json.dumps(self._data))
        self.path.chmod(0o600)

    async def get_tokens(self):
        t = self._data.get("tokens")
        return OAuthToken(**t) if t else None

    async def set_tokens(self, tokens):
        self._data["tokens"] = tokens.model_dump(mode="json")
        self._save()

    async def get_client_info(self):
        c = self._data.get("client_info")
        return OAuthClientInformationFull(**c) if c else None

    async def set_client_info(self, client_info):
        self._data["client_info"] = client_info.model_dump(mode="json")
        self._save()


class _CallbackServer:
    """A one-shot local HTTP server to catch the OAuth redirect — only
    runs during the initial browser authorization, not on every call."""

    def __init__(self, port):
        self.port = port
        self.result = None

    def _serve_once(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                qs = parse_qs(urlparse(self.path).query)
                outer.result = {
                    "code": qs.get("code", [None])[0],
                    "state": qs.get("state", [None])[0],
                    "iss": qs.get("iss", [None])[0],
                }
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"Authorized. You can close this tab and return to the terminal.")

            def log_message(self, *args):
                pass

        server = HTTPServer(("localhost", self.port), Handler)
        server.timeout = 180
        server.handle_request()

    async def wait_for_code(self):
        await asyncio.get_event_loop().run_in_executor(None, self._serve_once)
        if not self.result or not self.result.get("code"):
            raise RuntimeError("OAuth callback did not receive an authorization code (timed out or denied)")
        return AuthorizationCodeResult(**self.result)


async def _redirect_handler(url):
    print(f"\nOpen this URL in your browser to authorize job-agent against WhatsApp MCP:\n{url}\n")
    try:
        webbrowser.open(url)
    except Exception:
        pass


async def _callback_handler():
    return await _CallbackServer(CALLBACK_PORT).wait_for_code()


def _make_oauth_provider(server_url):
    metadata = OAuthClientMetadata(
        redirect_uris=[REDIRECT_URI],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",
        client_name="job-agent",
    )
    return OAuthClientProvider(
        server_url=server_url,
        client_metadata=metadata,
        storage=FileTokenStorage(),
        redirect_handler=_redirect_handler,
        callback_handler=_callback_handler,
    )


class WhatsAppMCPClient:
    """Thin wrapper around the self-hosted whatsapp-mcp server, mirroring
    LinkedInMCPClient's shape (calls_made counter, call() wrapper) even
    though the transport is Streamable HTTP + OAuth here, not stdio.
    Read-only by design — this server has no send/edit/delete tools at all
    (verified by reading its source, not just trusting its README)."""

    def __init__(self, server_url=WHATSAPP_MCP_URL):
        if not server_url:
            raise RuntimeError("WHATSAPP_MCP_URL not set in config/.env")
        self.server_url = server_url
        self.calls_made = 0
        self._http_client = None
        self._streams_ctx = None
        self._session = None

    async def __aenter__(self):
        oauth = _make_oauth_provider(self.server_url)
        self._http_client = httpx2.AsyncClient(auth=oauth, timeout=60)
        self._streams_ctx = streamable_http_client(self.server_url, http_client=self._http_client)
        read, write = await self._streams_ctx.__aenter__()
        self._session = ClientSession(read, write)
        await self._session.__aenter__()
        await self._session.initialize()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self._session.__aexit__(exc_type, exc, tb)
        await self._streams_ctx.__aexit__(exc_type, exc, tb)
        await self._http_client.aclose()

    async def call(self, tool_name: str, arguments: dict):
        result = await self._session.call_tool(tool_name, arguments)
        self.calls_made += 1
        return parse_tool_result(result)

    async def list_chats(self, **kwargs):
        return await self.call("list_chats", kwargs)

    async def search_messages(self, queries: list[str], **kwargs):
        return await self.call("search_messages", {"queries": queries, **kwargs})

    async def get_messages(self, **kwargs):
        return await self.call("get_messages", kwargs)

    async def unanswered_chats(self, **kwargs):
        return await self.call("unanswered_chats", kwargs)


async def authorize_once():
    """Run this standalone (python3 whatsapp_mcp_client.py) the first time
    only — opens a browser for the one-time consent, then every future
    WhatsAppMCPClient use picks up the cached token silently."""
    async with WhatsAppMCPClient() as client:
        tools = await client._session.list_tools()
        print(f"Authorized. {len(tools.tools)} tools available:")
        for t in tools.tools:
            print(f"  - {t.name}")


if __name__ == "__main__":
    asyncio.run(authorize_once())
