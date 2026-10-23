"""pskreporter-mcp — MCP server over the PSK Reporter propagation network.

PSK Reporter (pskreporter.info) collects near-realtime reception reports from
thousands of amateur-radio digital-mode receivers worldwide (FT8, FT4, WSPR,
CW, RTTY…). This server lets an LLM client ask: "who heard my signal?",
"what did my receiver hear?", "is 20m open towards Japan right now?" —
plus a best-frequency recommender based on your location. Keyless, read-only.

Rate limits: PSK Reporter allows only a few queries per minute per IP, so
identical query results are cached for 90 seconds and 429-style blocks are
reported politely instead of retried.
"""

from __future__ import annotations

import asyncio
import math
import re
import time
import xml.etree.ElementTree as ET

import httpx
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent
from starlette.applications import Starlette
from starlette.routing import Mount, Route
from mcp.server.sse import SseServerTransport
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

BASE_URL = "https://retrieve.pskreporter.info/query"
FREQ_URL = "https://pskreporter.info/cgi-bin/psk-freq.pl"
USER_AGENT = "pskreporter-mcp/0.1 (MCP server; PSK Reporter propagation data)"
TIMEOUT = 45.0
CACHE_TTL = 90.0  # seconds — PSK Reporter rate-limits aggressively
MIN_QUERY_INTERVAL = 30.0  # seconds — space out live queries to stay under the limit

_query_cache: dict[tuple, tuple[float, str]] = {}
_last_live_query = [0.0]

app = Server("pskreporter-mcp")

_CALLSIGN_RE = re.compile(r"^[A-Za-z0-9]{3,8}$")



# ----- fetching -----------------------------------------------------------------


def _cache_key(params: dict) -> tuple:
    return tuple(sorted((k, v) for k, v in params.items() if k not in ("rptlimit",)))


async def psk_query(params: dict) -> str:
    """GET the PSK Reporter query API; returns raw XML (cached 90 s per query)."""
    key = ("query", _cache_key(params))
    cached = _query_cache.get(key)
    if cached and time.monotonic() - cached[0] < CACHE_TTL:
        return cached[1]
    since_last = time.monotonic() - _last_live_query[0]
    if since_last < MIN_QUERY_INTERVAL:
        await asyncio.sleep(MIN_QUERY_INTERVAL - since_last)
    _last_live_query[0] = time.monotonic()
    async with httpx.AsyncClient(timeout=TIMEOUT, headers={"User-Agent": USER_AGENT}) as client:
        try:
            r = await client.get(BASE_URL, params=params)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise ValueError(f"PSK Reporter unreachable: {type(e).__name__}: {e}") from e
        if r.status_code == 429:
            raise ValueError("PSK Reporter rate limit hit — wait a minute and try again.")
        if r.status_code != 200:
            raise ValueError(f"PSK Reporter returned HTTP {r.status_code}.")
        text = r.text
        if "too many queries" in text.lower():
            raise ValueError("PSK Reporter rate limit hit — wait a minute and try again.")
    _query_cache[key] = (time.monotonic(), text)
    return text


async def psk_best_frequency(lat: float, lon: float) -> str:
    """GET the psk-freq recommender; returns raw text rows (cached 90 s)."""
    key = ("freq", round(lat, 2), round(lon, 2))
    cached = _query_cache.get(key)
    if cached and time.monotonic() - cached[0] < CACHE_TTL:
        return cached[1]
    async with httpx.AsyncClient(timeout=TIMEOUT, headers={"User-Agent": USER_AGENT}) as client:
        try:
            r = await client.get(FREQ_URL, params={"lat": lat, "lon": lon})
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise ValueError(f"psk-freq unreachable: {type(e).__name__}: {e}") from e
        if r.status_code != 200:
            raise ValueError(f"psk-freq returned HTTP {r.status_code}.")
        text = r.text
    _query_cache[key] = (time.monotonic(), text)
    return text


# ----- parsing ------------------------------------------------------------------


def parse_reports(xml_text: str) -> dict:
    """Parse the PSK Reporter XML into receivers + reports."""
    root = ET.fromstring(xml_text)
    receivers = []
    for el in root.findall("activeReceiver"):
        receivers.append({k: el.get(k) for k in el.attrib})
    reports = []
    for el in root.findall("receptionReport"):
        rep = {k: el.get(k) for k in el.attrib}
        reports.append(rep)
    return {"receivers": receivers, "reports": reports}


def _int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def maidenhead_to_latlon(locator: str) -> tuple[float, float] | None:
    """Convert a Maidenhead locator (4-8 chars) to (lat, lon) degrees."""
    if not locator or len(locator) < 4:
        return None
    loc = locator.upper()[:8]
    field = loc[0:2]
    sq = loc[2:4]
    if not ("A" <= field[0] <= "X" and "A" <= field[1] <= "X" and sq[0].isdigit() and sq[1].isdigit()):
        return None
    lon = (ord(field[0]) - ord("A")) * 20 + int(sq[0]) * 2 - 180
    lat = (ord(field[1]) - ord("A")) * 10 + int(sq[1]) * 1 - 90
    if len(loc) >= 6:
        sub = loc[4:6]
        if "A" <= sub[0] <= "X" and "A" <= sub[1] <= "X":
            lon += (ord(sub[0]) - ord("A")) * (2 / 24)
            lat += (ord(sub[1]) - ord("A")) * (1 / 24)
    if len(loc) >= 8 and loc[6].isdigit() and loc[7].isdigit():
        lon += int(loc[6]) * (2 / 240)
        lat += int(loc[7]) * (1 / 240)
    return round(lat + 0.5 / 60, 4), round(lon + 1 / 60, 4)


def great_circle_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


# ----- formatting ----------------------------------------------------------------


def _age_minutes(rep: dict, now: float) -> int | None:
    ts = _int(rep.get("flowStartSeconds"))
    return int((now - ts) / 60) if ts else None


def format_reports(title: str, reports: list[dict], now: float, sort_by: str = "time") -> str:
    lines = [f"## {title} ({len(reports)} reports)", ""]
    if not reports:
        lines.append("No reception reports found (station may be silent, or the last hour was quiet).")
        return "\n".join(lines)
    if sort_by == "snr":
        reports = sorted(reports, key=lambda r: _int(r.get("sNR"), -999), reverse=True)
    else:
        reports = sorted(reports, key=lambda r: _int(r.get("flowStartSeconds"), 0), reverse=True)
    for rep in reports[:40]:
        age = _age_minutes(rep, now)
        snr = rep.get("sNR")
        lines.append(
            f"- {rep.get('receiverCallsign', '?')} ({rep.get('receiverLocator', '?')})"
            f"  freq {int(_int(rep.get('frequency'), 0)/1000)} kHz  SNR {snr or '-'} dB"
            f"  {age} min ago"
        )
    if len(reports) > 40:
        lines.append(f"… and {len(reports) - 40} more")
    return "\n".join(lines)


def format_propagation_summary(reports: list[dict], sender: str, now: float) -> str:
    if not reports:
        return f"## Propagation for {sender}\n\nNo reports in the query window."
    receivers = {r.get("receiverCallsign"): r.get("receiverLocator", "") for r in reports}
    dxcc = {r.get("receiverDXCC", "?") for r in reports}
    modes = {r.get("mode", "?") for r in reports}
    bands = set()
    for r in reports:
        f = _int(r.get("frequency"))
        if f:
            bands.add(f"{f / 1_000_000:g} MHz")
    snrs = [s for s in (_int(r.get("sNR")) for r in reports) if s is not None]
    newest = max((_int(r.get("flowStartSeconds"), 0) for r in reports), default=0)
    ages = sorted((int((now - _int(r.get("flowStartSeconds"), 0)) / 60) for r in reports))
    # distances: from sender locator to each receiver locator
    dists: list[float] = []
    for r in reports:
        if r.get("senderLocator") and r.get("receiverLocator"):
            p1 = maidenhead_to_latlon(r["senderLocator"])
            p2 = maidenhead_to_latlon(r["receiverLocator"])
            if p1 and p2:
                dists.append(great_circle_km(p1[0], p1[1], p2[0], p2[1]))
    lines = [f"## Propagation summary for {sender}", ""]
    lines.append(f"- Reports in window: {len(reports)} from {len(receivers)} distinct receivers")
    lines.append(f"- Received in: {', '.join(sorted(d for d in dxcc if d and d != '?')) or 'unknown'}")
    lines.append(f"- Bands: {', '.join(sorted(bands)) or '?'}  Modes: {', '.join(sorted(modes))}")
    if snrs:
        lines.append(f"- SNR: best {max(snrs)} dB, median {sorted(snrs)[len(snrs)//2]} dB, worst {min(snrs)} dB")
    lines.append(f"- Most recent report: {int((now - newest)/60)} min ago; oldest: {ages[-1]} min ago")
    if dists:
        lines.append(f"- Heard up to {max(dists):,.0f} km away (median {sorted(dists)[len(dists)//2]:,.0f} km)")
    return "\n".join(lines)


def format_best_frequency(raw: str, lat: float, lon: float) -> str:
    rows = [ln.split() for ln in raw.strip().splitlines() if ln.strip()]
    lines = [f"## Best frequencies near {lat}, {lon} (PSK Reporter activity)", ""]
    lines.append("Freq (Hz) — spots — score")
    for r in rows[:10]:
        lines.append(f"- {r[0]} Hz  spots: {r[1] if len(r) > 1 else '?'}  score: {r[-1] if len(r) > 1 else '?'}")
    return "\n".join(lines)


# ----- tool spec -----------------------------------------------------------------

LIST_TOOLS_SPEC = [
    ("who_heard_me", "Which receivers around the world heard a station's transmissions (PSK Reporter reception reports for a sender).",
     {"callsign": {"type": "string", "description": "Sender callsign, e.g. 'K1JT'."},
      "mode": {"type": "string", "description": "Optional mode filter, e.g. 'FT8', 'FT4', 'WSPR', 'CW'."},
      "hours": {"type": "integer", "description": "Look-back window in hours (1-24, default 6)."},
      "limit": {"type": "integer", "description": "Max reports (default 100)."}}),
    ("who_did_i_hear", "Which stations a receiver heard (PSK Reporter reports where the callsign was the receiver).",
     {"callsign": {"type": "string", "description": "Receiver callsign."},
      "mode": {"type": "string", "description": "Optional mode filter."},
      "hours": {"type": "integer", "description": "Look-back window in hours (1-24, default 6)."},
      "limit": {"type": "integer", "description": "Max reports (default 100)."}}),
    ("propagation_check", "One-shot propagation summary for a station: reports, countries heard in, bands, SNR spread, distance reach.",
     {"callsign": {"type": "string", "description": "Sender callsign to check."},
      "hours": {"type": "integer", "description": "Look-back window in hours (1-24, default 6)."}}),
    ("get_active_monitors", "List currently-active monitoring receivers, optionally filtered by band.",
     {"band": {"type": "string", "description": "Optional band filter, e.g. '20m', '40m'."}}),
    ("best_frequency", "PSK Reporter's recommended HF frequencies for a location based on recent worldwide activity.",
     {"lat": {"type": "number", "description": "Latitude."},
      "lon": {"type": "number", "description": "Longitude."}}),
]


@app.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        types.Tool(name=name, description=description, inputSchema={"type": "object", "properties": props})
        for name, description, props in LIST_TOOLS_SPEC
    ]


def _build_params(arguments: dict, callsign: str, sender: bool, receiver: bool) -> dict:
    # NB: the retrieval API's receiver-side param is spelled 'reporterCallsign'
    # (the documented 'receiverCallsign' is silently ignored and returns nothing).
    params: dict[str, str] = {"rronly": "1", "noactive": "1"}
    if sender:
        params["senderCallsign"] = callsign
    if receiver:
        params["reporterCallsign"] = callsign
    mode = (arguments.get("mode") or "").strip()
    if mode:
        params["mode"] = mode
    hours = _hours_arg(arguments)
    if hours < 6:
        params["flowStartSeconds"] = str(-int(hours * 3600))
    limit = _limit_arg(arguments)
    if limit:
        params["rptlimit"] = str(limit)
    return params


def _hours_arg(arguments: dict) -> int:
    try:
        return max(1, min(int(arguments.get("hours")), 24))
    except (TypeError, ValueError):
        return 6


def _limit_arg(arguments: dict) -> int:
    try:
        return max(10, min(int(arguments.get("limit")), 1000))
    except (TypeError, ValueError):
        return 100


async def call_tool_implementation(name: str, arguments: dict) -> str:
    if name in ("who_heard_me", "who_did_i_hear", "propagation_check"):
        callsign = (arguments.get("callsign") or "").strip().upper()
        if not _CALLSIGN_RE.fullmatch(callsign):
            return "Error: callsign must be 3-8 letters/digits."
        sender = name in ("who_heard_me", "propagation_check")
        receiver = name in ("who_did_i_hear",)
        xml_text = await psk_query(_build_params(arguments, callsign, sender, receiver))
        parsed = parse_reports(xml_text)
        now = time.time()
        if name == "propagation_check":
            return format_propagation_summary(parsed["reports"], callsign, now)
        title = f"Receivers that heard {callsign}" if sender else f"Stations heard by {callsign}"
        return format_reports(title, parsed["reports"], now)

    if name == "get_active_monitors":
        band = (arguments.get("band") or "").strip()
        params = {}
        if band:
            if not _CALLSIGN_RE.fullmatch(band):
                return "Error: band must be 2-8 letters/digits (e.g. '20m')."
            params["band"] = band
        xml_text = await psk_query(params)
        parsed = parse_reports(xml_text)
        rcv = parsed["receivers"]
        lines = [f"## Active PSK Reporter monitors" + (f" on {band}" if band else "") + f" ({len(rcv)} shown)", ""]
        for r in rcv[:60]:
            lines.append(f"- {r.get('callsign', '?')}  {r.get('locator', '?')}"
                         f"  {r.get('DXCC', '')}  {r.get('mode', '')}")
        if len(rcv) > 60:
            lines.append(f"… and {len(rcv) - 60} more")
        return "\n".join(lines)

    if name == "best_frequency":
        try:
            lat = float(arguments.get("lat"))
            lon = float(arguments.get("lon"))
        except (TypeError, ValueError):
            return "Error: lat and lon must be numbers."
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return "Error: lat must be -90..90, lon must be -180..180."
        raw = await psk_best_frequency(lat, lon)
        return format_best_frequency(raw, lat, lon)

    return f"Unknown tool: {name}"





@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    try:
        text = await call_tool_implementation(name, arguments or {})
    except ValueError as e:
        text = f"Error: {e}"
    except ET.ParseError:
        text = "Error: PSK Reporter returned malformed XML."
    except Exception as e:
        text = f"Error: {type(e).__name__}: {e}"
    return [TextContent(type="text", text=text)]


async def _serve_stdio() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


def build_sse_app(message_path: str = "/messages/", sse_path: str = "/sse") -> Starlette:
    sse = SseServerTransport(message_path)

    async def handle_sse(request):
        async with sse.connect_sse(request.scope, request.receive, request._send) as streams:
            await app.run(streams[0], streams[1], app.create_initialization_options())

    return Starlette(
        routes=[Route(sse_path, handle_sse), Mount(message_path, app=sse.handle_post_message)],
    )


def build_streamable_http_app() -> Starlette:
    manager = StreamableHTTPSessionManager(app=app, json_response=True, stateless=True)

    async def handle_http(request):
        await manager.handle_request(request.scope, request.receive, request._send)

    return Starlette(
        routes=[Route("/mcp", handle_http, methods=["GET", "POST"], name="mcp")],
        lifespan=lambda app_ctx: manager.run(),
    )


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="pskreporter-mcp: ham-radio propagation MCP server")
    parser.add_argument("--transport", choices=["stdio", "sse", "http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    if args.transport == "stdio":
        import anyio
        anyio.run(_serve_stdio)
    else:
        import uvicorn
        http_app = build_sse_app() if args.transport == "sse" else build_streamable_http_app()
        uvicorn.run(http_app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
