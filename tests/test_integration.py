"""Offline end-to-end: strategy -> LoggingBroker -> SQLite -> analytics.

Simulates many round-trips against the paper broker and verifies the whole
pipeline produces a coherent report, without touching the network.
"""

import pytest

from tradify.analytics import daily_summary, expectancy, format_report
from tradify.engine import LoggingBroker
from tradify.storage import TradeStore
from tests.conftest import Harness


@pytest.fixture
def wired(tmp_path):
    h = Harness(tmp_path)
    store = TradeStore(tmp_path / "e2e.db", mode="paper")
    h.strategy.broker = LoggingBroker(h.broker, store)
    h.strategy.on_trade_closed = lambda rec: (h.closed.append(rec), store.log_trade(rec))
    return h, store, tmp_path / "e2e.db"


def run_tp_cycle(h):
    c = h.open_position()
    tp_price = c.tp_order.price
    h.feed_trade(tp_price + 1.0, amount=5.0)
    h.tick()


def run_sl_cycle(h):
    c = h.open_position()
    h.feed_book(c.stop_price, c.stop_price + 1.0)
    h.tick()
    h.tick()


def test_many_cycles_produce_consistent_analytics(wired):
    h, store, db = wired
    # 2 wins, 1 stop, repeated — third stop in a row would trigger cooldown,
    # so interleave to keep quoting alive.
    for _ in range(6):
        run_tp_cycle(h)
        run_tp_cycle(h)
        run_sl_cycle(h)

    assert len(h.closed) == 18
    s = daily_summary(db, mode="paper")
    assert s is not None and s.n_trades == 18
    assert s.tp_rate == pytest.approx(12 / 18)
    assert s.stop_out_rate == pytest.approx(6 / 18)
    # every stop paid a taker fee; every TP was free
    assert s.total_fees > 0
    rep = expectancy(db, last_n=18, mode="paper")
    assert rep.n_trades == 18
    total_net = sum(r.net_pnl for r in h.closed)
    assert rep.total_net_pnl == pytest.approx(total_net)

    text = format_report(db, last_n=18, mode="paper")
    assert "Outcome distribution" in text

    # the orders/fills tables were populated by the LoggingBroker
    n_orders = store.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    n_fills = store.conn.execute("SELECT COUNT(*) FROM fills").fetchone()[0]
    # per cycle: entry + tp (+ stop market on SL cycles)
    assert n_orders == 18 * 2 + 6
    assert n_fills == 18 * 2  # every trade has an entry fill and an exit fill
    store.close()
