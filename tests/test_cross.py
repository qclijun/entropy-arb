"""Cross-venue research: symbol matching, the book format, the replay rule."""
import gzip

from entropy_arb.cross import sim, store
from entropy_arb.cross.symbols import Market, canon, groups, pairs
from entropy_arb.cross.venues import LighterFeed, deeper

ALIASES = {"OAI": "OPENAI", "ANTH": "ANTHROPIC", "hl-para.ANTH": "ANT", "lighter.QNT": "QUANT"}


def test_canon_resolves_aliases_and_kilo_prefix():
    assert canon("hl-io", "OAI", ALIASES) == canon("lighter", "OPENAI", ALIASES) == "OPENAI"
    assert canon("hl-io", "ANTH", ALIASES) == "ANTHROPIC"
    assert canon("hl-para", "ANTH", ALIASES) == "ANT"          # venue alias wins
    assert canon("hl", "kPEPE", ALIASES) == canon("lighter", "1000PEPE", ALIASES) == "1000PEPE"
    assert canon("lighter", "kaito", ALIASES) == "kaito"       # only k + CAPS is a kilo ticker


def test_groups_pair_any_two_venues_and_split_shared_tickers():
    ms = [Market("hl-io", "NVDA", "io:NVDA"), Market("hl-xyz", "NVDA", "xyz:NVDA"),
          Market("arcus", "NVDA", "NVDA-USD"), Market("hl-xyz", "QNT", "xyz:QNT"),
          Market("lighter", "QNT", "7"), Market("hl", "SOLO", "SOLO")]
    by = groups(ms, ALIASES)
    assert list(by) == ["NVDA"]                                # QNT split, SOLO has no counterpart
    assert {(a.id, b.id) for a, b in pairs(by["NVDA"])} == {
        ("arcus.NVDA", "hl-io.NVDA"), ("arcus.NVDA", "hl-xyz.NVDA"), ("hl-io.NVDA", "hl-xyz.NVDA")}


def test_store_round_trip_plain_then_gzipped(tmp_path):
    bids, asks = [("156.04", "7.25"), ("156.03", "86.551")], [("156.06", "12.1")]
    tick = 1794869640
    store.append(tmp_path, tick, [("hl-io.NVDA", 212, bids, asks), ("arcus.NVDA", -1, [], [])])
    store.append(tmp_path, tick + 10, [("hl-io.NVDA", 180, bids, [])])
    day = store.day_of(tick)
    (tmp_path / day / "hl-io.NVDA.csv").open("a").write("17948696")   # torn last row
    want = [(tick, 212, "156.04:7.25|156.03:86.551", "156.06:12.1"), (tick + 10, 180, "156.04:7.25|156.03:86.551", "")]
    assert list(store.read(tmp_path, day, "hl-io.NVDA")) == want
    assert list(store.read(tmp_path, day, "arcus.NVDA")) == [(tick, -1, "", "")]
    assert store.decode(want[0][2]) == [(156.04, 7.25), (156.03, 86.551)] and store.decode("") == []

    assert store.compress_past(tmp_path, "9999-01-01") == 2
    assert not list((tmp_path / day).glob("*.csv"))
    assert gzip.open(tmp_path / day / "hl-io.NVDA.csv.gz", "rt").readline() == store.HEADER
    assert list(store.read(tmp_path, day, "hl-io.NVDA")) == want
    assert list(store.read(tmp_path, day, "nope.X")) == []


def test_manifest_keeps_markets_from_before_a_restart(tmp_path):
    a, b = Market("hl-io", "NVDA", "io:NVDA", 0.9), Market("arcus", "NVDA", "NVDA-USD", 2.25)
    store.write_manifest(tmp_path, "2026-11-17", [a], {"interval": 10})
    store.write_manifest(tmp_path, "2026-11-17", [b], {"interval": 10})
    params, markets = store.read_manifest(tmp_path, "2026-11-17")
    assert params == {"interval": 10} and set(markets) == {a, b}
    assert store.days(tmp_path) == ["2026-11-17"]


def test_trim_keeps_the_level_that_crosses_the_cap():
    levels = [("100", "10"), ("99", "10"), ("98", "10"), ("97", "10")]
    assert store.trim(levels, 1500, 20) == levels[:2]
    assert store.trim(levels, 1e9, 3) == levels[:3]


def test_hl_depth_comes_from_the_slow_stream_only_past_the_fast_levels():
    fast = [(str(100 - i), "1") for i in range(5)]             # 100..96
    deep = [(str(100 - i), "9") for i in range(8)]             # 100..93
    assert deeper(fast, deep, -1) == fast + [("95", "9"), ("94", "9"), ("93", "9")]
    assert deeper(fast[:3], deep, -1) == fast[:3]              # a short side is the whole side
    asks = [(str(101 + i), "1") for i in range(5)]
    assert deeper(asks, [("105", "9"), ("106", "9")], +1) == asks + [("106", "9")]


def test_lighter_book_follows_diffs_and_flags_a_missed_one():
    feed = LighterFeed("lighter", [Market("lighter", "NVDA", "110")])
    frame = lambda begin, end, bids: {"channel": "order_book:110", "order_book": {  # noqa: E731
        "begin_nonce": begin, "nonce": end, "bids": bids, "asks": []}}
    assert feed.on_book(frame(4, 5, [{"price": "9", "size": "1"}]), snapshot=False) is None
    assert not feed.books[110].ready                           # diff before the snapshot
    feed.on_book({"channel": "order_book:110", "order_book": {
        "nonce": 10, "bids": [{"price": "100", "size": "2"}], "asks": [{"price": "101", "size": "3"}]}},
        snapshot=True)
    assert feed.on_book(frame(11, 11, [{"price": "100", "size": "0"}, {"price": "99", "size": "4"}]),
                        snapshot=False) is None
    feed.clocks[0].saw(50.1, 50.0)                            # venue stamped the last frame at 50s
    assert feed.snapshot(Market("lighter", "NVDA", "110"), 50.25) == (250, [("99.0", "4.0")], [("101.0", "3.0")])
    assert feed.on_book(frame(13, 13, []), snapshot=False) == 110   # nonce 12 never arrived
    assert feed.snapshot(Market("lighter", "NVDA", "110"), 51.0) is None


def test_vwap_walks_levels_and_refuses_thin_books():
    asks = [(100.0, 10.0), (101.0, 10.0)]
    assert sim.vwap(asks, 500) == 100.0
    assert abs(sim.vwap(asks, 1505) - 1505 / (10 + 5)) < 1e-9
    assert sim.vwap(asks, 5000) is None
    assert sim.quote([(99.0, 100.0)], asks, 500) == (99.0, 100.0, 99.0, 100.0)
    assert sim.quote([(100.0, 1.0)], asks, 50) is None         # crossed book is not a quote


P = sim.Params(notional=1000, interval=10, window=1000, stop_bps=30, lag=1)


def series(mids_bps):
    """A = B shifted by the given mid spread; each book is 2bp wide."""
    a, b = {}, {}
    for i, bps in enumerate(mids_bps):
        t, up = 1000 + 10 * i, 100 * (1 + bps / 1e4)
        b[t] = (99.99, 100.01, 99.99, 100.01)
        a[t] = (up - 0.01, up + 0.01, up - 0.01, up + 0.01)
    return a, b


def replay(mids_bps, entry=15.0, fee=0.0, p=P):
    a, b = series(mids_bps)
    return sim.simulate(a, b, sim.spreads(a, b, p), entry, fee, p)


def test_spike_that_reverts_is_one_winning_round_filled_a_tick_late():
    (r,) = replay([0] * 70 + [30] * 5 + [0] * 10)
    assert (r.side, r.reason) == (-1, "revert")
    assert r.t_in == 1000 + 10 * 71                            # seen at tick 70, filled at 71
    assert r.t_out == 1000 + 10 * 76                           # back at 75, filled at 76
    assert abs(r.pnl_bps - 26) < 0.2                           # 30 minus 2bp crossing each way
    (same_tick,) = replay([0] * 70 + [30] * 5 + [0] * 10, p=sim.Params(**{**P.__dict__, "lag": 0}))
    assert same_tick.t_in == 1000 + 10 * 70
    assert replay([0] * 70 + [-30] * 5 + [0] * 10)[0].side == 1


def test_costs_are_inside_the_entry_threshold():
    spike = [0] * 70 + [30] * 5 + [0] * 10
    assert replay(spike, entry=26.5) == []                     # 30 - 4bp crossing < 26.5
    assert replay(spike, entry=15, fee=12) == []               # 30 - 4 - 12 < 15
    assert abs(replay(spike, entry=15, fee=10)[0].pnl_bps - 16) < 0.2


def test_level_shift_loses_and_a_runaway_spread_stops_out():
    (shifted,) = replay([0] * 70 + [30] * 120)                 # the median walks up to the new level
    assert shifted.reason == "revert" and -5 < shifted.pnl_bps < -3
    (stopped,) = replay([0] * 70 + [30] * 3 + [70] * 10)
    assert stopped.reason == "stop" and abs(stopped.pnl_bps + 44) < 0.3
    (held,) = replay([0] * 70 + [30] * 10)
    assert held.reason == "open"


def test_no_signal_until_the_window_has_data_or_across_a_gap():
    assert replay([0] * 40 + [30] * 5 + [0] * 10) == []        # 40 ticks < half of the 100-tick window
    a, b = series([0] * 70 + [30] * 5 + [0] * 10)
    for t in range(1000 + 10 * 71, 1000 + 10 * 80, 10):        # feed drops right after the signal
        del a[t]
    assert sim.simulate(a, b, sim.spreads(a, b, P), 15, 0, P) == []


def test_describe_and_summarize_report_the_spread_and_the_money():
    a, b = series([0] * 70 + [30] * 5 + [0] * 10)
    s = sim.spreads(a, b, P)
    d = sim.describe(s, P)
    assert abs(d["hours"] - 850 / 3600) < 1e-9 and abs(d["level"]) < 0.01 and abs(d["cross"] - 4) < 0.01
    assert abs(d["dev_high"] - 30) < 0.1 and d["dev_std"] > 5
    out = sim.summarize(sim.simulate(a, b, s, 15, 0, P), d["hours"], P)
    assert out["rounds"] == out["wins"] == 1 and abs(out["usd"] - 2.6) < 0.02
    assert out["exits"] == {"revert": 1} and abs(out["usd_day"] - out["usd"] / d["hours"] * 24) < 1e-9


def test_after_a_stop_waits_for_the_spread_to_come_back_before_entering_again():
    path = [0] * 70 + [30] * 3 + [70] * 10 + [0] * 3 + [30] * 3 + [0] * 3
    first, second = replay(path)
    assert first.reason == "stop" and second.reason == "revert" and second.pnl_bps > 20
    assert second.t_in > 1000 + 10 * 86                        # not while still out at 70


def test_groups_only_filters_to_the_allowlist():
    ms = [Market("hl-io", "NVDA", "io:NVDA"), Market("hl-xyz", "NVDA", "xyz:NVDA"),
          Market("arcus", "AAVE", "AAVE-USD"), Market("hl", "AAVE", "AAVE")]
    assert list(groups(ms, ALIASES, {"nvda"})) == ["NVDA"]              # case-insensitive
    assert list(groups(ms, ALIASES, {"NVDA", "AAVE"})) == ["AAVE", "NVDA"]
    assert list(groups(ms, ALIASES, {"DOGE"})) == []                     # allowlist excludes all
    assert list(groups(ms, ALIASES, None)) == ["AAVE", "NVDA"]           # None keeps everything
    assert list(groups(ms, ALIASES, set())) == []                        # empty set != None


def test_discover_with_an_allowlist_keeps_the_alias_check_and_warns_on_misses(monkeypatch, capsys,
                                                                              caplog):
    import asyncio
    import os
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
    import xcollect
    found = [Market("hl-io", "NVDA", "io:NVDA"), Market("hl-xyz", "NVDA", "xyz:NVDA"),
             Market("arcus", "AAVE", "AAVE-USD"), Market("hl", "AAVE", "AAVE"),
             Market("hl", "DOGE", "DOGE")]

    async def discover(_session, _only=None):
        return found
    monkeypatch.setattr(xcollect.venues, "discover", discover)
    monkeypatch.setattr(xcollect, "load_aliases", lambda: ALIASES)
    with caplog.at_level("WARNING", logger="xcollect"):
        result = asyncio.run(xcollect.universe(None, {"NVDA", "NVDQ"}))
    assert caplog.messages == ["--symbols entries matching no multi-venue symbol: NVDQ"]
    xcollect.print_universe(*result)
    out = capsys.readouterr().out
    assert "recording 1 of 2 symbols" in out
    assert out.strip().endswith("DOGE")              # AAVE is cut by --symbols, not alone


def test_skipped_venues_drop_out_and_take_their_only_pairs_with_them(monkeypatch):
    import asyncio
    import os
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
    import xcollect
    found = [Market("hl-io", "NVDA", "io:NVDA"), Market("hl-xyz", "NVDA", "xyz:NVDA"),
             Market("lighter", "NVDA", "NVDA"), Market("hl", "AAVE", "AAVE"),
             Market("arcus", "AAVE", "AAVE-USD")]

    async def discover(_session, _only=None):
        return found
    monkeypatch.setattr(xcollect.venues, "discover", discover)
    monkeypatch.setattr(xcollect, "load_aliases", lambda: ALIASES)
    markets, by_symbol, _ = asyncio.run(xcollect.universe(None, None, frozenset({"hl", "hl-io"})))
    assert sorted(m.id for m in markets) == ["hl-xyz.NVDA", "lighter.NVDA"] and set(by_symbol) == {"NVDA"}
    markets, _, _ = asyncio.run(xcollect.universe(None, record={"hl"}))
    assert sorted(m.id for m in markets) == ["hl-io.NVDA", "hl-xyz.NVDA", "hl.AAVE"]   # paired, then cut


def test_rule_waits_for_the_caller_to_report_fills_and_round_trips_its_state():
    p = sim.Params(**{**P.__dict__, "max_hold": 50})
    rule = sim.Rule(15, 0, p)
    assert rule.decide(100, 30, 28, 32, 0) == -1                # 30 - 4 crossing >= 15
    assert rule.side == 0                                        # no fill reported: still flat
    assert rule.decide(110, 30, 28, 32, 0) == -1
    rule.opened(-1, 120, 30)
    assert rule.decide(110, 30, 28, 32, 0) is None               # decided on a book older than the fill
    assert rule.decide(130, 30, 28, 32, 0) is None               # still away, no stop, not yet max_hold
    assert rule.decide(170, 30, 28, 32, 0) == "time"
    again = sim.Rule(15, 0, p)
    again.restore(rule.state())
    assert again.state() == rule.state() == {"side": -1, "t_in": 120, "mid_in": 30.0, "stopped": 0}


def test_rule_rearms_only_after_the_spread_is_back_at_the_center():
    rule = sim.Rule(15, 0, P)
    rule.opened(-1, 100, 30)
    assert rule.decide(110, 60, 58, 62, 0) == "stop"
    rule.closed("stop")
    assert (rule.side, rule.stopped) == (0, -1)
    assert rule.decide(120, 40, 38, 42, 0) is None               # would enter, but not re-armed
    assert rule.decide(130, 0, -2, 2, 0) is None and rule.stopped == 0
    assert rule.decide(140, 40, 38, 42, 0) == -1


def test_socket_clock_ages_books_by_venue_time_on_their_socket():
    from entropy_arb.cross.venues import SocketClock
    c = SocketClock()
    c.saw(1000.0, None)                                        # no venue stamp yet: arrival time
    assert c.age_ms(1000.5) == 500
    c.saw(1000.0, 992.0)                                       # backlog: arrived now, sent 8s ago
    assert c.age_ms(1000.5) == 8500
    c.saw(1001.0, 991.0)                                       # an older stamp never moves it back
    assert c.age_ms(1001.0) == 9000


def test_arcus_gets_one_socket_per_market():
    from entropy_arb.cross.venues import ArcusFeed
    feed = ArcusFeed([Market("arcus", "ANT", "ANT-USD"), Market("arcus", "QNT", "QNT-USD")])
    assert feed.chunks == [["ANT-USD"], ["QNT-USD"]]


def test_arcus_pong_keeps_a_quiet_socket_fresh():
    # a pong queues behind book frames, so it confirms the socket up to its ping's send time
    from entropy_arb.cross.venues import ArcusFeed
    quiet = Market("arcus", "QNT", "QNT-USD")
    feed = ArcusFeed([quiet])
    book = '{"type":"channel_data","channel":"l2Orderbook","id":"QNT-USD","contents":' \
           '{"bids":[["1","2"]],"asks":[["1.1","3"]],"lastSequenceId":7,"timestamp":990000000}}'
    assert feed.on_raw(0, book, 1000.0)
    assert feed.snapshot(quiet, 1000.0)[0] == 10_000           # last change 10s ago, nothing since
    feed.pinged[0] = 999.5
    assert feed.on_raw(0, '{"type":"pong"}', 1000.0)
    assert feed.snapshot(quiet, 1000.0)[0] == 500 and feed.pinged[0] is None
    assert feed.on_raw(0, '{"type":"pong"}', 1000.25)          # stray pong: nothing to confirm
    assert feed.snapshot(quiet, 1000.25)[0] == 750
    feed.pinged[0] = 1000.0                                    # the venue refuses it instead of ponging
    assert feed.on_raw(0, '{"type":"error","message":"Message rate limit exceeded"}', 1000.25)
    assert feed.snapshot(quiet, 1000.25)[0] == 750 and feed.pinged[0] is None
    assert not feed.on_raw(0, '{"type":"degraded","id":"QNT-USD"}', 1000.0)


def test_arcus_pings_only_the_stalest_quiet_open_socket():
    from entropy_arb.cross.venues import ArcusFeed
    feed = ArcusFeed([Market("arcus", t, f"{t}-USD") for t in ("A", "B", "C", "D")])
    feed.sockets = [object(), object(), object(), None]        # D's socket is reconnecting
    for n, venue in enumerate((999.8, 998.0, 999.0, 990.0)):
        feed.clocks[n].saw(venue, venue)
    assert feed.ping_target(1000.0) == 1                       # 2s behind beats 1s; A is fresh
    feed.pinged[1] = 1000.0                                    # one ping in flight per socket
    assert feed.ping_target(1000.0) == 2
    feed.pinged[2] = 1000.0
    assert feed.ping_target(1000.0) is None


def test_arcus_reconnect_forgets_the_ping_owed_by_the_old_socket(monkeypatch):
    import asyncio
    import contextlib
    import time
    from entropy_arb.cross import venues
    quiet = Market("arcus", "QNT", "QNT-USD")
    feed = venues.ArcusFeed([quiet])
    feed.pinged[0] = 1.0                                       # sent on a socket that then dropped
    feed.latest["QNT-USD"] = (1.0, "{}")                       # the old socket's book

    class WS:                                                  # a pong for some other ping, then closes
        sent = False

        async def send(self, _):
            pass

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.sent:
                raise StopAsyncIteration
            self.sent = True
            return '{"type":"pong"}'

    monkeypatch.setattr(venues, "ws_connect", lambda *a, **k: contextlib.nullcontext(WS()))
    asyncio.run(feed._stream(0))
    assert feed.clocks[0].age_ms(time.time()) < 1000 and feed.sockets[0] is None
    assert feed.snapshot(quiet, time.time()) is None           # a pong can't vouch for a pre-gap book


def test_arcus_ping_loop_paces_and_survives_a_closing_socket(monkeypatch):
    import asyncio
    import pytest
    from entropy_arb.cross import venues
    feed = venues.ArcusFeed([Market("arcus", "QNT", "QNT-USD")])

    class Closing:
        async def send(self, _):
            raise ConnectionError

    class Stop(Exception):
        pass

    slept = []

    async def sleep(d):
        slept.append(d)
        if len(slept) > 1:
            raise Stop

    feed.sockets[0] = Closing()
    monkeypatch.setattr(venues.asyncio, "sleep", sleep)
    with pytest.raises(Stop):
        asyncio.run(feed._ping_loop())
    assert slept == [0.5, 0.5] and feed.pinged[0] is None      # failed send leaves no ping in flight


def test_arcus_and_hl_ages_come_from_the_socket_clock(monkeypatch):
    from entropy_arb.cross.venues import _ARCUS_TIME, _HL_TIME, ArcusFeed, _stamp
    ant, quiet = Market("arcus", "ANT", "ANT-USD"), Market("arcus", "QNT", "QNT-USD")
    monkeypatch.setattr(ArcusFeed, "PER_SOCKET", 2)            # both on one socket
    feed = ArcusFeed([ant, quiet])
    frame = '{"type":"channel_data","channel":"l2Orderbook","id":"%s","contents":' \
            '{"bids":[["1","2"]],"asks":[["1.1","3"]],"lastSequenceId":7,"timestamp":%d}}'
    old, new = frame % ("QNT-USD", 900_000_000), frame % ("ANT-USD", 999_800_000)
    for raw in (old, new):                                     # same socket, in order
        feed.latest[raw.split('"id":"')[1].split('"')[0]] = (1000.0, raw)
        feed.clocks[0].saw(1000.0, _stamp(_ARCUS_TIME, raw, 1e6))
    assert feed.snapshot(quiet, 1000.0)[0] == 200              # quiet book, but the socket is current
    assert feed.snapshot(ant, 1000.0) == (200, [("1", "2")], [("1.1", "3")])
    hl = '{"channel":"l2Book","data":{"coin":"io:SNDK","time":1796099909636,"levels":[[],[]]}}'
    assert _stamp(_HL_TIME, hl, 1e3) == 1796099909.636


def test_discover_asks_only_the_venues_it_is_told_to(monkeypatch):
    import asyncio
    from entropy_arb.cross import venues
    from entropy_arb.cross.symbols import Market
    asked = []

    async def hl(session):
        asked.append("hl")
        return [Market("hl", "ANT", "ANT")]

    async def arcus(session):
        asked.append("arcus")
        return [Market("arcus", "ANT", "ANT-USD")]

    async def lighter(session, venue):
        asked.append(venue)
        return [Market(venue, "ANT", "88")]
    monkeypatch.setattr(venues, "discover_hl", hl)
    monkeypatch.setattr(venues, "discover_arcus", arcus)
    monkeypatch.setattr(venues, "discover_lighter", lighter)
    got = asyncio.run(venues.discover(None, only={"arcus", "lighter"}))
    assert sorted(asked) == ["arcus", "lighter"] and {m.venue for m in got} == {"arcus", "lighter"}
    asked.clear()
    asyncio.run(venues.discover(None))
    assert sorted(asked) == sorted(["hl", "arcus", *venues.LIGHTER_PROFILES])
