"""New hardening + tooling: risk rehydration, exchange minimums, condition
buckets, alerts/supasync gating, and a deterministic tape replay."""

import json

import pytest

from tradify.alerts import Alerter
from tradify.analytics import expectancy_by_conditions, format_report
from tradify.replay import replay
from tradify.risk import DailyLossShutdown, RiskManager, build_limits
from tradify.storage import TradeStore
from tradify.supasync import SupabaseSync
from tradify.types import Outcome
from tests.conftest import Harness
from tests.test_analytics import record


class TestRiskRehydration:
    def _rm(self, tmp_path):
        return RiskManager(build_limits(25.0, 3, 15.0), 1000.0, halt_dir=tmp_path)

    def test_seed_restores_pnl_and_streak(self, tmp_path):
        rm = self._rm(tmp_path)
        rm.seed_daily_state("2026-08-02", -12.5, ["sl", "sl", "tp", "sl"])
        assert rm.daily_pnl == -12.5
        assert rm.consecutive_stops == 2  # streak broken by the tp
        # -12.5 - 13 breaches the -25 limit exactly through the normal path
        rm.on_position_opened()
        with pytest.raises(DailyLossShutdown):
            rm.on_trade_closed(-13.0, was_stop=True, now=0.0, day="2026-08-02")

    def test_seed_with_breached_day_halts_immediately(self, tmp_path):
        rm = self._rm(tmp_path)
        with pytest.raises(DailyLossShutdown):
            rm.seed_daily_state("2026-08-02", -30.0, [])
        assert rm.halt_sentinel_present()

    def test_seed_full_streak_triggers_cooldown(self, tmp_path):
        rm = self._rm(tmp_path)
        rm.seed_daily_state("2026-08-02", -5.0, ["sl", "sl", "sl"])
        ok, why = rm.can_open()
        assert not ok and "cooldown" in why

    def test_storage_rehydration_queries(self, tmp_path):
        store = TradeStore(tmp_path / "r.db", mode="paper")
        for i, (pnl, outcome) in enumerate([(0.75, Outcome.TP), (-2.4, Outcome.SL), (-2.4, Outcome.SL)]):
            r = record(pnl, outcome, 1785650000.0 + i)
            store.log_trade(r)
        day = "2026-08-02"
        assert store.daily_net_pnl(day) == pytest.approx(0.75 - 4.8)
        assert store.recent_outcomes(day) == ["sl", "sl", "tp"]
        # other mode is isolated
        other = TradeStore(tmp_path / "r.db", mode="live")
        assert other.daily_net_pnl(day) == 0.0
        store.close(); other.close()


class TestExchangeMinimums:
    def test_qty_snaps_down_to_lot_step(self, tmp_path):
        h = Harness(tmp_path, qty_step=0.1)
        c = h.open_position()
        assert c.entry_qty == pytest.approx(1.0)  # 1.0002 floored to 0.1 grid

    def test_below_min_notional_refuses_to_quote(self, tmp_path):
        h = Harness(tmp_path, min_notional=50_000.0)
        h.feed_book(9999.0, 10000.0)
        h.feed_trade(10000.0)
        h.tick()
        assert h.strategy.cycle.entry_order is None
        assert "minimums" in h.strategy.paused_reason


class TestConditionBuckets:
    def test_bucketed_expectancy(self, tmp_path):
        db = tmp_path / "b.db"
        store = TradeStore(db, mode="paper")
        # spread_at_entry_ticks is 1.5 for all rows (from the helper); vol 0.
        for i in range(30):
            store.log_trade(record(0.5 if i % 2 else -0.25, Outcome.TP, 1785650000.0 + i))
        store.close()
        rows = expectancy_by_conditions(db, mode="paper")
        spread_rows = [r for r in rows if r["dimension"] == "spread_ticks"]
        assert len(spread_rows) == 1
        assert spread_rows[0]["bucket"] == "[1, 2)"
        assert spread_rows[0]["n"] == 30
        assert "Expectancy by conditions" in format_report(db, mode="paper")


class TestAlertGating:
    def test_disabled_without_env(self, monkeypatch):
        for var in ("TRADIFY_TELEGRAM_TOKEN", "TRADIFY_TELEGRAM_CHAT_ID", "TRADIFY_DISCORD_WEBHOOK"):
            monkeypatch.delenv(var, raising=False)
        a = Alerter()
        assert not a.enabled and a.targets() == []
        a.send("no-op")  # must not raise

    def test_enabled_with_discord(self):
        a = Alerter(telegram_token="", telegram_chat="", discord_webhook="https://example.invalid/hook")
        assert a.enabled and a.targets() == ["discord"]

    def test_supasync_disabled_without_env(self, monkeypatch):
        monkeypatch.delenv("SUPABASE_URL", raising=False)
        monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
        s = SupabaseSync("paper", url="", key="")
        assert not s.enabled
        s.push(record(1.0, Outcome.TP, 1785650000.0), day="2026-08-02")  # no-op


class TestReplay:
    def _write_tape(self, path):
        """45s of warmup oscillation, a fill print, then a slow grind to TP."""
        T = 1_754_000_000.0
        events = []

        def book(t, mid):
            events.append({"k": "b", "t": T + t, "bid": round(mid - 0.01, 2),
                           "ask": round(mid + 0.01, 2), "bs": 5, "asz": 5})

        def trade(t, p):
            events.append({"k": "t", "t": T + t, "p": round(p, 2), "v": 1.0})

        # Warmup: book mid oscillates ±0.75 (1-min vol ~12 bps, inside the
        # [4, 25] band) while every PRINT is exactly 10000, so the 45s VWAP is
        # constant and the resting entry (~9999.98) is never requoted away.
        for i in range(40):
            book(i, 10_000.0 + (0.75 if i % 2 else -0.75))
            trade(i, 10_000.0)
        # One decisive print trades THROUGH the resting entry -> maker fill.
        book(40, 10_000.75)
        trade(40, 9_999.0)
        # Grind +0.15/s crosses the TP (~entry + 3.0) near the end.
        for i in range(41, 71):
            mid = 9_999.0 + 0.15 * (i - 40)
            book(i, mid)
            trade(i, mid)
        with open(path, "w") as f:
            for ev in events:
                f.write(json.dumps(ev) + "\n")

    def test_tape_replays_to_a_closed_trade(self, tmp_path, capsys):
        tape = tmp_path / "tape.jsonl"
        db = tmp_path / "replay.db"
        self._write_tape(tape)
        rc = replay("config.yaml", str(tape), str(db), append=False)
        assert rc == 0
        out = capsys.readouterr().out
        assert "replayed" in out and "daily summary" in out
        import sqlite3
        conn = sqlite3.connect(db)
        rows = list(conn.execute("SELECT outcome, net_pnl, mode FROM trades"))
        conn.close()
        assert len(rows) >= 1
        assert all(r[2] == "replay" for r in rows)
        # the engineered tape ends in a take-profit
        assert rows[0][0] == "tp"
        assert rows[0][1] == pytest.approx(0.75, abs=0.02)

    def test_replay_is_deterministic(self, tmp_path):
        tape = tmp_path / "tape.jsonl"
        self._write_tape(tape)
        import sqlite3
        results = []
        for run in range(2):
            db = tmp_path / f"replay{run}.db"
            replay("config.yaml", str(tape), str(db), append=False)
            conn = sqlite3.connect(db)
            results.append(list(conn.execute("SELECT outcome, net_pnl FROM trades")))
            conn.close()
        assert results[0] == results[1]
