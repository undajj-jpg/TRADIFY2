"""Analytics: the expectancy verdict and daily summary math."""

import time

import pytest

from tradify.analytics import cumulative_pnl_curve, daily_summary, expectancy, format_report
from tradify.storage import TradeStore
from tradify.strategy import TradeRecord
from tradify.types import Outcome


def record(net, outcome, closed_ts, fees=0.0):
    return TradeRecord(
        opened_ts=closed_ts - 30.0,
        closed_ts=closed_ts,
        entry_price=10_000.0,
        exit_price=10_000.0 + net,
        qty=1.0,
        outcome=outcome,
        gross_pnl=net + fees,
        fees_paid=fees,
        net_pnl=net,
        spread_at_entry_ticks=1.5,
        dist_from_vwap_ticks=2.0,
        time_in_trade_s=30.0,
        breakeven_amended=outcome is Outcome.BREAKEVEN,
    )


@pytest.fixture
def db(tmp_path):
    return tmp_path / "t.db"


def fill_db(db, records):
    store = TradeStore(db, mode="paper")
    for r in records:
        store.log_trade(r)
    store.close()


BASE_TS = time.mktime((2026, 8, 2, 12, 0, 0, 0, 0, 0))


class TestExpectancy:
    def test_no_data(self, db):
        fill_db(db, [])
        rep = expectancy(db, last_n=1000)
        assert rep.n_trades == 0 and "NO DATA" in rep.verdict

    def test_insufficient_sample(self, db):
        fill_db(db, [record(1.0, Outcome.TP, BASE_TS + i) for i in range(10)])
        rep = expectancy(db, last_n=1000)
        assert "INSUFFICIENT SAMPLE" in rep.verdict

    def test_clearly_positive(self, db):
        fill_db(db, [record(0.75, Outcome.TP, BASE_TS + i) for i in range(100)])
        rep = expectancy(db, last_n=100)
        assert rep.net_expectancy_usd == pytest.approx(0.75)
        assert rep.verdict.split("-> ")[1].startswith("YES")

    def test_negative(self, db):
        fill_db(db, [record(-0.5, Outcome.SL, BASE_TS + i) for i in range(100)])
        rep = expectancy(db, last_n=100)
        assert "NO — " in rep.verdict

    def test_positive_but_noisy(self, db):
        # alternating +5 / -4.9: mean +0.05 but stderr swamps it
        recs = [record(5.0 if i % 2 else -4.9, Outcome.TP, BASE_TS + i) for i in range(100)]
        fill_db(db, recs)
        rep = expectancy(db, last_n=100)
        assert rep.net_expectancy_usd > 0
        assert "MAYBE" in rep.verdict

    def test_last_n_takes_most_recent(self, db):
        old = [record(-10.0, Outcome.SL, BASE_TS + i) for i in range(50)]
        new = [record(1.0, Outcome.TP, BASE_TS + 100 + i) for i in range(50)]
        fill_db(db, old + new)
        rep = expectancy(db, last_n=50)
        assert rep.net_expectancy_usd == pytest.approx(1.0)


class TestDailySummary:
    def test_rates_and_totals(self, db):
        recs = (
            [record(0.75, Outcome.TP, BASE_TS + i) for i in range(6)]
            + [record(-2.4, Outcome.SL, BASE_TS + 10 + i, fees=1.25) for i in range(2)]
            + [record(-1.3, Outcome.BREAKEVEN, BASE_TS + 20, fees=1.25)]
            + [record(-0.2, Outcome.SCRATCH, BASE_TS + 21, fees=1.25)]
        )
        fill_db(db, recs)
        s = daily_summary(db, day="2026-08-02")
        assert s.n_trades == 10
        assert s.win_rate == pytest.approx(0.6)
        assert s.tp_rate == pytest.approx(0.6)
        assert s.stop_out_rate == pytest.approx(0.2)
        assert s.scratch_rate == pytest.approx(0.2)  # breakeven + scratch
        assert s.breakeven_rate == pytest.approx(0.1)
        assert s.total_fees == pytest.approx(1.25 * 4)
        assert s.total_net_pnl == pytest.approx(6 * 0.75 - 2 * 2.4 - 1.3 - 0.2)
        assert s.avg_spread_at_entry_ticks == pytest.approx(1.5)
        assert s.outcome_counts == {"tp": 6, "sl": 2, "breakeven": 1, "scratch": 1}

    def test_missing_day_returns_none(self, db):
        fill_db(db, [])
        assert daily_summary(db, day="1999-01-01") is None

    def test_curve_is_cumulative(self, db):
        fill_db(db, [record(1.0, Outcome.TP, BASE_TS + i) for i in range(3)])
        assert cumulative_pnl_curve(db) == pytest.approx([1.0, 2.0, 3.0])


class TestFormatReport:
    def test_report_renders_and_answers_the_question(self, db):
        fill_db(db, [record(0.75, Outcome.TP, BASE_TS + i) for i in range(20)])
        text = format_report(db, last_n=1000)
        assert "is net expectancy positive over the last 1000+ trades?" in text
        assert "INSUFFICIENT SAMPLE" in text
        assert "Win rate" in text and "Scratch rate" in text

    def test_report_no_trades(self, db):
        fill_db(db, [])
        text = format_report(db)
        assert "No trades recorded" in text
