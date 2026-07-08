"""
PETER Spotify Plugin — v1
==========================
Control Spotify playback via Spotify Web API (OAuth2 PKCE).

Setup (one-time):
  1. Go to https://developer.spotify.com/dashboard
  2. Create an app → set Redirect URI to: http://localhost:8888/callback
  3. Copy Client ID → set env var: setx SPOTIFY_CLIENT_ID "your-client-id"
  4. First use will open browser for Spotify auth
  5. Token saved to ~/.peter/credentials/spotify_token.json

Actions: play, pause, next, previous, set_volume,
         search_and_play, get_current_track, get_devices
"""
from __future__ import annotations
import asyncio
import base64
import hashlib
import json
import logging
import os
import secrets
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from peter.plugins.base import Capability, ExecutionResult, PeterPlugin

logger = logging.getLogger("peter.plugins.spotify")

CREDS_DIR  = Path.home() / ".peter" / "credentials"
TOKEN_FILE = CREDS_DIR / "spotify_token.json"

SPOTIFY_AUTH_URL  = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_API_BASE  = "https://api.spotify.com/v1"
REDIRECT_URI      = "http://localhost:8888/callback"
SCOPES            = " ".join([
    "user-read-playback-state",
    "user-modify-playback-state",
    "user-read-currently-playing",
    "streaming",
    "playlist-read-private",
])

_TIMEOUTS = httpx.Timeout(connect=5.0, read=15.0, write=5.0, pool=5.0)


# ── PKCE Auth ─────────────────────────────────────────────────────────────────

def _pkce_pair() -> tuple[str, str]:
    verifier  = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).rstrip(b"=").decode()
    return verifier, challenge


def _auth_sync(client_id: str) -> dict:
    """Full PKCE flow — opens browser, waits for callback."""
    verifier, challenge = _pkce_pair()
    state = secrets.token_hex(8)
    code  = None

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            nonlocal code
            qs   = parse_qs(urlparse(self.path).query)
            code = qs.get("code", [None])[0]
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"<h2>PETER: Spotify connected. You can close this tab.</h2>")

        def log_message(self, *_):
            pass

    params = {
        "client_id":             client_id,
        "response_type":         "code",
        "redirect_uri":          REDIRECT_URI,
        "scope":                 SCOPES,
        "state":                 state,
        "code_challenge_method": "S256",
        "code_challenge":        challenge,
    }
    url = f"{SPOTIFY_AUTH_URL}?{urlencode(params)}"
    print(f"\n[PETER Spotify] Opening browser for auth...\n{url}\n")
    webbrowser.open(url)

    server = HTTPServer(("localhost", 8888), Handler)
    server.handle_request()  # wait for one callback

    if not code:
        raise RuntimeError("Spotify auth: no code received")

    import httpx as _httpx
    r = _httpx.post(SPOTIFY_TOKEN_URL, data={
        "grant_type":    "authorization_code",
        "code":          code,
        "redirect_uri":  REDIRECT_URI,
        "client_id":     client_id,
        "code_verifier": verifier,
    })
    r.raise_for_status()
    token = r.json()
    CREDS_DIR.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(json.dumps(token))
    return token


def _refresh_sync(client_id: str, refresh_token: str) -> dict:
    import httpx as _httpx
    r = _httpx.post(SPOTIFY_TOKEN_URL, data={
        "grant_type":    "refresh_token",
        "refresh_token": refresh_token,
        "client_id":     client_id,
    })
    r.raise_for_status()
    token = r.json()
    if "refresh_token" not in token:
        token["refresh_token"] = refresh_token
    TOKEN_FILE.write_text(json.dumps(token))
    return token


# ── API client ────────────────────────────────────────────────────────────────

class SpotifyClient:
    def __init__(self):
        self._token: str | None = None

    async def _access_token(self) -> str:
        client_id = os.environ.get("SPOTIFY_CLIENT_ID", "")
        if not client_id:
            raise RuntimeError(
                "SPOTIFY_CLIENT_ID not set. Run: setx SPOTIFY_CLIENT_ID 'your-client-id'"
            )

        token_data: dict | None = None
        if TOKEN_FILE.exists():
            token_data = json.loads(TOKEN_FILE.read_text())

        if token_data and token_data.get("refresh_token"):
            # Try refresh first
            try:
                token_data = await asyncio.to_thread(
                    _refresh_sync, client_id, token_data["refresh_token"]
                )
            except Exception:
                token_data = None

        if not token_data:
            token_data = await asyncio.to_thread(_auth_sync, client_id)

        return token_data["access_token"]

    async def get(self, path: str) -> dict:
        token = await self._access_token()
        async with httpx.AsyncClient(timeout=_TIMEOUTS) as c:
            r = await c.get(f"{SPOTIFY_API_BASE}{path}",
                            headers={"Authorization": f"Bearer {token}"})
            r.raise_for_status()
            return r.json() if r.content else {}

    async def put(self, path: str, body: dict | None = None) -> dict:
        token = await self._access_token()
        async with httpx.AsyncClient(timeout=_TIMEOUTS) as c:
            r = await c.put(f"{SPOTIFY_API_BASE}{path}",
                            headers={"Authorization": f"Bearer {token}"},
                            json=body or {})
            # 204 = success, no body
            return r.json() if r.content and r.status_code != 204 else {}

    async def post(self, path: str, body: dict | None = None) -> dict:
        token = await self._access_token()
        async with httpx.AsyncClient(timeout=_TIMEOUTS) as c:
            r = await c.post(f"{SPOTIFY_API_BASE}{path}",
                             headers={"Authorization": f"Bearer {token}"},
                             json=body or {})
            return r.json() if r.content and r.status_code != 204 else {}


# ── Plugin ────────────────────────────────────────────────────────────────────

class SpotifyPlugin(PeterPlugin):
    name        = "spotify"
    version     = "1.0.0"
    description = "Control Spotify playback via Spotify Web API."

    capabilities = [
        Capability(
            action="play",
            description="Resume playback on active Spotify device",
            required_params=[],
            optional_params=["device_id"],
            example_phrases=["play spotify", "resume music", "unpause"],
            risk_level="low",
        ),
        Capability(
            action="pause",
            description="Pause Spotify playback",
            required_params=[],
            example_phrases=["pause music", "pause spotify", "stop music"],
            risk_level="low",
        ),
        Capability(
            action="next",
            description="Skip to next track",
            required_params=[],
            example_phrases=["next song", "skip this", "next track"],
            risk_level="low",
        ),
        Capability(
            action="previous",
            description="Go to previous track",
            required_params=[],
            example_phrases=["previous song", "go back", "last song"],
            risk_level="low",
        ),
        Capability(
            action="set_volume",
            description="Set Spotify volume (0-100)",
            required_params=["volume"],
            example_phrases=["set volume to 50", "volume 80", "lower volume"],
            risk_level="low",
        ),
        Capability(
            action="search_and_play",
            description="Search Spotify and play a track, artist, album, or playlist",
            required_params=["query"],
            optional_params=["type"],
            example_phrases=[
                "play lofi music", "play Diljit", "play Bohemian Rhapsody",
                "play focus playlist", "play Taylor Swift album",
            ],
            risk_level="low",
        ),
        Capability(
            action="get_current_track",
            description="Get the currently playing track",
            required_params=[],
            example_phrases=["what's playing", "current song", "what song is this"],
            risk_level="low",
        ),
        Capability(
            action="get_devices",
            description="List available Spotify devices",
            required_params=[],
            example_phrases=["list spotify devices", "what devices are available"],
            risk_level="low",
        ),
    ]

    def __init__(self):
        self._client = SpotifyClient()

    async def _play(self, p: dict) -> ExecutionResult:
        try:
            body = {}
            if "device_id" in p:
                body["device_id"] = p["device_id"]
            await self._client.put("/me/player/play", body)
            return ExecutionResult.ok(message="Playback resumed")
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return ExecutionResult.fail("No active Spotify device. Open Spotify first.")
            return ExecutionResult.fail(str(e))
        except Exception as e:
            return ExecutionResult.fail(str(e))

    async def _pause(self, _: dict) -> ExecutionResult:
        try:
            await self._client.put("/me/player/pause")
            return ExecutionResult.ok(message="Playback paused")
        except Exception as e:
            return ExecutionResult.fail(str(e))

    async def _next(self, _: dict) -> ExecutionResult:
        try:
            await self._client.post("/me/player/next")
            return ExecutionResult.ok(message="Skipped to next track")
        except Exception as e:
            return ExecutionResult.fail(str(e))

    async def _previous(self, _: dict) -> ExecutionResult:
        try:
            await self._client.post("/me/player/previous")
            return ExecutionResult.ok(message="Went to previous track")
        except Exception as e:
            return ExecutionResult.fail(str(e))

    async def _set_volume(self, p: dict) -> ExecutionResult:
        vol = max(0, min(100, int(p["volume"])))
        try:
            await self._client.put(f"/me/player/volume?volume_percent={vol}")
            return ExecutionResult.ok(message=f"Volume set to {vol}%", volume=vol)
        except Exception as e:
            return ExecutionResult.fail(str(e))

    async def _search_and_play(self, p: dict) -> ExecutionResult:
        query    = p["query"]
        s_type   = p.get("type", "track,artist,playlist,album")
        try:
            from urllib.parse import quote_plus
            data = await self._client.get(
                f"/search?q={quote_plus(query)}&type={s_type}&limit=5"
            )

            # Pick best result: track > playlist > artist > album
            uri = None
            name = query
            for key in ("tracks", "playlists", "artists", "albums"):
                items = data.get(key, {}).get("items", [])
                if items:
                    item = items[0]
                    uri  = item.get("uri")
                    name = item.get("name", query)
                    break

            if not uri:
                return ExecutionResult.fail(f"Nothing found for '{query}' on Spotify")

            if uri.startswith("spotify:track:") or uri.startswith("spotify:episode:"):
                body = {"uris": [uri]}
            else:
                body = {"context_uri": uri}

            await self._client.put("/me/player/play", body)
            return ExecutionResult.ok(message=f"Playing: {name}", uri=uri, name=name)

        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return ExecutionResult.fail("No active Spotify device. Open Spotify first.")
            return ExecutionResult.fail(str(e))
        except Exception as e:
            return ExecutionResult.fail(str(e))

    async def _get_current_track(self, _: dict) -> ExecutionResult:
        try:
            data = await self._client.get("/me/player/currently-playing")
            if not data or not data.get("item"):
                return ExecutionResult.ok(message="Nothing is currently playing")
            item    = data["item"]
            artists = ", ".join(a["name"] for a in item.get("artists", []))
            track   = item.get("name", "Unknown")
            album   = item.get("album", {}).get("name", "")
            is_playing = data.get("is_playing", False)
            return ExecutionResult.ok(
                message=f"{'Playing' if is_playing else 'Paused'}: {track} — {artists}",
                track=track, artists=artists, album=album,
                is_playing=is_playing,
                progress_ms=data.get("progress_ms", 0),
                duration_ms=item.get("duration_ms", 0),
            )
        except Exception as e:
            return ExecutionResult.fail(str(e))

    async def _get_devices(self, _: dict) -> ExecutionResult:
        try:
            data    = await self._client.get("/me/player/devices")
            devices = data.get("devices", [])
            items   = [{"id": d["id"], "name": d["name"],
                        "type": d["type"], "active": d["is_active"]}
                       for d in devices]
            return ExecutionResult.ok(message=f"{len(items)} device(s)", devices=items)
        except Exception as e:
            return ExecutionResult.fail(str(e))

    async def execute(self, action: str, params: dict) -> ExecutionResult:
        h = {
            "play":             self._play,
            "pause":            self._pause,
            "next":             self._next,
            "previous":         self._previous,
            "set_volume":       self._set_volume,
            "search_and_play":  self._search_and_play,
            "get_current_track": self._get_current_track,
            "get_devices":      self._get_devices,
        }.get(action)
        return await h(params) if h else ExecutionResult.fail(f"Unknown action '{action}'")