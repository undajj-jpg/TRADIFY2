"""The paper fill model is the credibility of every backtest number.

Key invariant: a resting maker limit fills ONLY when the market trades
THROUGH the price — a print AT the limit price is a touch, not a fill.
"""

from tradify.paper import PaperBroker
from tradify.types import BookTop, OrderStatus, Side, Trade


def make_broker(**kw):
    args = dict(tick_size=1.0, maker_fee=0.0, taker_fee=0.0005,
                taker_slippage_ticks=1, require_trade_through=True)
    args.update(kw)
    return PaperBroker(**args)


def book(bid, ask, ts=0.0):
    return BookTop(bid=bid, ask=ask, bid_size=1, ask_size=1, ts=ts)


class TestMakerFills:
    def test_touch_does_not_fill(self):
        b = make_broker()
        b.on_book(book(99.0, 101.0))
        b.place_limit_maker(Side.BUY, 100.0, 1.0, role="entry")
        b.on_trade(Trade(price=100.0, amount=5.0, ts=1.0))  # touch only
        assert b.poll_fills() == []

    def test_trade_through_fills_at_limit_price(self):
        b = make_broker()
        b.on_book(book(99.0, 101.0))
        o = b.place_limit_maker(Side.BUY, 100.0, 1.0, role="entry")
        b.on_trade(Trade(price=99.5, amount=5.0, ts=1.0))
        fills = b.poll_fills()
        assert len(fills) == 1
        f = fills[0]
        assert f.price == 100.0  # filled at OUR price, not the print's
        assert f.qty == 1.0
        assert f.liquidity == "maker" and f.fee == 0.0
        assert o.status is OrderStatus.FILLED

    def test_sell_side_symmetry(self):
        b = make_broker()
        b.on_book(book(99.0, 101.0))
        b.place_limit_maker(Side.SELL, 102.0, 1.0, role="tp")
        b.on_trade(Trade(price=102.0, amount=5.0, ts=1.0))  # touch
        assert b.poll_fills() == []
        b.on_trade(Trade(price=102.5, amount=5.0, ts=2.0))  # through
        assert len(b.poll_fills()) == 1

    def test_fill_capped_by_print_size(self):
        b = make_broker()
        b.on_book(book(99.0, 101.0))
        o = b.place_limit_maker(Side.BUY, 100.0, 1.0, role="entry")
        b.on_trade(Trade(price=99.0, amount=0.25, ts=1.0))
        (f1,) = b.poll_fills()
        assert f1.qty == 0.25 and o.status is OrderStatus.OPEN
        b.on_trade(Trade(price=99.0, amount=10.0, ts=2.0))
        (f2,) = b.poll_fills()
        assert f2.qty == 0.75 and o.status is OrderStatus.FILLED

    def test_touch_fills_when_trade_through_disabled(self):
        b = make_broker(require_trade_through=False)
        b.on_book(book(99.0, 101.0))
        b.place_limit_maker(Side.BUY, 100.0, 1.0, role="entry")
        b.on_trade(Trade(price=100.0, amount=5.0, ts=1.0))
        assert len(b.poll_fills()) == 1


class TestPostOnly:
    def test_crossing_buy_rejected(self):
        b = make_broker()
        b.on_book(book(99.0, 101.0))
        o = b.place_limit_maker(Side.BUY, 101.0, 1.0, role="entry")  # >= ask
        assert o.status is OrderStatus.REJECTED
        assert len(b.poll_rejections()) == 1
        assert b.open_orders() == []

    def test_crossing_sell_rejected(self):
        b = make_broker()
        b.on_book(book(99.0, 101.0))
        o = b.place_limit_maker(Side.SELL, 99.0, 1.0, role="tp")  # <= bid
        assert o.status is OrderStatus.REJECTED


class TestMarketOrders:
    def test_taker_fill_with_slippage_and_fee(self):
        b = make_broker()
        b.on_book(book(99.0, 101.0))
        b.place_market(Side.SELL, 1.0, role="stop")
        (f,) = b.poll_fills()
        assert f.price == 98.0  # bid - 1 tick slippage
        assert f.liquidity == "taker"
        assert f.fee == 98.0 * 1.0 * 0.0005

    def test_market_without_book_rejected(self):
        b = make_broker()
        o = b.place_market(Side.SELL, 1.0, role="stop")
        assert o.status is OrderStatus.REJECTED


class TestCancel:
    def test_cancel_and_cancel_all(self):
        b = make_broker()
        b.on_book(book(99.0, 101.0))
        o1 = b.place_limit_maker(Side.BUY, 98.0, 1.0, role="entry")
        o2 = b.place_limit_maker(Side.BUY, 97.0, 1.0, role="entry")
        assert b.cancel(o1) is True
        assert b.cancel(o1) is False  # already canceled
        b.cancel_all()
        assert o2.status is OrderStatus.CANCELED
        assert b.open_orders() == []

    def test_canceled_order_never_fills(self):
        b = make_broker()
        b.on_book(book(99.0, 101.0))
        o = b.place_limit_maker(Side.BUY, 100.0, 1.0, role="entry")
        b.cancel(o)
        b.on_trade(Trade(price=90.0, amount=5.0, ts=1.0))
        assert b.poll_fills() == []
