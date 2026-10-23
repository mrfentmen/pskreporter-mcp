import pathlib
import sys
import time
import xml.etree.ElementTree as ET

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import server

FIXTURES = pathlib.Path(__file__).parent / "fixtures"


def fixture_xml() -> str:
    return (FIXTURES / "reception_reports.xml").read_text()


# ----- maidenhead / distance -------------------------------------------------------


def test_maidenhead_to_latlon():
    # JO22LL is near Rotterdam area; FN42hn near Boston
    lat, lon = server.maidenhead_to_latlon("JO22LL")
    assert 50 < lat < 53
    assert 2 < lon < 6
    lat, lon = server.maidenhead_to_latlon("FN42hn")
    assert 41 < lat < 44
    assert -73 < lon < -70


def test_maidenhead_rejects_garbage():
    assert server.maidenhead_to_latlon("") is None
    assert server.maidenhead_to_latlon("XX") is None
    assert server.maidenhead_to_latlon("99999") is None


def test_great_circle_known_distance():
    # Boston to London ~ 5,250 km
    d = server.great_circle_km(42.36, -71.06, 51.51, -0.13)
    assert 5000 < d < 5600


# ----- parsing ---------------------------------------------------------------------


def test_parse_reports_fixture():
    parsed = server.parse_reports(fixture_xml())
    assert parsed["reports"], "fixture must contain reception reports"
    assert parsed["receivers"], "fixture must contain active receivers"
    rep = parsed["reports"][0]
    assert rep.get("senderCallsign")
    assert rep.get("receiverCallsign")
    assert rep.get("frequency")
    rcv = parsed["receivers"][0]
    assert rcv.get("callsign")
    assert rcv.get("locator")


def test_parse_reports_invalid_xml_raises():
    with pytest.raises(ET.ParseError):
        server.parse_reports("<not-xml")


# ----- formatting ------------------------------------------------------------------


def test_format_reports_sorted_and_counts():
    parsed = server.parse_reports(fixture_xml())
    now = time.time()
    out = server.format_reports("test", parsed["reports"], now)
    assert out.startswith("## test")
    assert "min ago" in out
    assert "freq" in out


def test_format_reports_empty():
    out = server.format_reports("empty", [], time.time())
    assert "No reception reports found" in out


def test_format_reports_snr_sort():
    parsed = server.parse_reports(fixture_xml())
    now = time.time()
    out = server.format_reports("snr", parsed["reports"], now, sort_by="snr")
    assert out.startswith("## snr")


def test_format_propagation_summary():
    parsed = server.parse_reports(fixture_xml())
    now = time.time()
    out = server.format_propagation_summary(parsed["reports"], "K5TRW", now)
    assert out.startswith("## Propagation summary for K5TRW")
    assert "distinct receivers" in out
    assert "SNR" in out


def test_format_best_frequency():
    raw = "14080000 16521 3251 15 77\n7080000 9675 2098 7 71\n"
    out = server.format_best_frequency(raw, 51.5, -0.1)
    assert "14080000 Hz" in out
    assert "score" in out


# ----- input validation --------------------------------------------------------------


@pytest.mark.asyncio
async def test_callsign_rejects_bad_input():
    out = await server.call_tool_implementation("who_heard_me", {"callsign": "A!"})
    assert out.startswith("Error:")
    out = await server.call_tool_implementation("who_heard_me", {})
    assert out.startswith("Error:")


@pytest.mark.asyncio
async def test_best_frequency_rejects_bad_coords():
    out = await server.call_tool_implementation("best_frequency", {"lat": 999, "lon": 0})
    assert out.startswith("Error:")
    out = await server.call_tool_implementation("best_frequency", {"lat": "x", "lon": 0})
    assert out.startswith("Error:")


@pytest.mark.asyncio
async def test_unknown_tool():
    out = await server.call_tool_implementation("nope", {})
    assert out == "Unknown tool: nope"


# ----- params / cache ----------------------------------------------------------------


def test_build_params_defaults():
    p = server._build_params({"callsign": "K1JT"}, "K1JT", sender=True, receiver=False)
    assert p["senderCallsign"] == "K1JT"
    assert p["rronly"] == "1"
    assert "flowStartSeconds" not in p  # default 6h window needs no param
    assert p["rptlimit"] == "100"


def test_build_params_receiver_uses_reporter_callsign():
    # regression: the API ignores 'receiverCallsign'; the working param is
    # 'reporterCallsign' (verified live 2026-10-23)
    p = server._build_params({"callsign": "K5TRW"}, "K5TRW", sender=False, receiver=True)
    assert p["reporterCallsign"] == "K5TRW"
    assert "receiverCallsign" not in p


def test_build_params_mode_hours_limit():
    p = server._build_params({"mode": "FT8", "hours": 2, "limit": 500}, "K1JT", sender=True, receiver=False)
    assert p["mode"] == "FT8"
    assert p["flowStartSeconds"] == "-7200"
    assert p["rptlimit"] == "500"


def test_hours_and_limit_bounds():
    assert server._hours_arg({"hours": 99}) == 24
    assert server._hours_arg({"hours": 0}) == 1
    assert server._limit_arg({"limit": 9999}) == 1000


def test_cache_hit_avoids_refetch(monkeypatch):
    server._query_cache.clear()
    calls = {"n": 0}

    class FakeResp:
        status_code = 200
        text = "<receptionReports></receptionReports>"

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **k):
            calls["n"] += 1
            return FakeResp()

    monkeypatch.setattr(server.httpx, "AsyncClient", FakeClient)

    async def run():
        first = await server.psk_query({"senderCallsign": "XX1XX"})
        second = await server.psk_query({"senderCallsign": "XX1XX"})
        return first, second

    import asyncio
    first, second = asyncio.run(run())
    assert first == second
    assert calls["n"] == 1


# ----- tool registry / transports ----------------------------------------------------


def test_list_tools_exposes_all_tools():
    names = {t[0] for t in server.LIST_TOOLS_SPEC}
    assert names == {
        "who_heard_me",
        "who_did_i_hear",
        "propagation_check",
        "get_active_monitors",
        "best_frequency",
    }


def test_build_sse_app_routes():
    app_ = server.build_sse_app(sse_path="/sse", message_path="/messages/")
    paths = {getattr(r, "path", None) for r in app_.routes}
    assert "/sse" in paths and "/messages" in paths


def test_build_streamable_http_app_routes():
    app_ = server.build_streamable_http_app()
    paths = {getattr(r, "path", None) for r in app_.routes}
    assert "/mcp" in paths


def test_main_dispatches_stdio_by_default(monkeypatch):
    called = {}
    monkeypatch.setattr("anyio.run", lambda fn: called.setdefault("run", fn.__name__))
    monkeypatch.setattr(sys, "argv", ["pskreporter-mcp"])
    server.main()
    assert called.get("run") == "_serve_stdio"
