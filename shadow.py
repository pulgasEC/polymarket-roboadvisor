"""Paper-trading client: live Polymarket books, no live orders."""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal as D, ROUND_DOWN
from types import SimpleNamespace

STARTING_CASH = D("500")
DEFAULT_DB = "advisor.shadow.sqlite"
LEDGER_KEY = "shadow_ledger"


def public_market_client():
    from polymarket import PublicClient
    return PublicClient()


def seed_bankroll(connection, starting_cash=STARTING_CASH):
    """Set paper cash once, or rebuild it from fills after a restart."""
    starting = D(str(starting_cash))
    spent = D("0")
    for shares, price in connection.execute("SELECT shares, execution_price FROM buy_fills"):
        spent += D(str(shares)) * D(str(price))
    received = D("0")
    for shares, price in connection.execute("SELECT shares, execution_price FROM sell_fills"):
        received += D(str(shares)) * D(str(price))
    cash = (starting - spent + received).quantize(D("0.01"))
    connection.execute(
        "INSERT OR REPLACE INTO runtime_state VALUES ('collateral_balance', ?)",
        (str(cash),),
    )
    connection.commit()
    return cash


def _page(items):
    return SimpleNamespace(iter_items=lambda: iter(list(items)))


def trade_through_shares(fills, limit, best_bid, queue_ahead):
    """Shares a resting BUY at ``limit`` would have got from real fills on its token (conservative).

    fills: (side, price, shares) of resting orders filled while ours rested (token_maker_fills).
    - an ask lifted at or below our limit would have crossed our bid first: counts in full;
    - sellers hitting bids strictly below our limit would have hit ours first: count in full;
    - sellers hitting bids exactly at our limit: all of it when we were alone at the top
      (limit > best bid at post), else only what exceeds the size queued there ahead of us.
    """
    limit, best_bid, queue_ahead = D(str(limit)), D(str(best_bid)), D(str(queue_ahead))
    through = at_limit = D("0")
    for side, price, shares in fills:
        price, shares = D(str(price)), D(str(shares))
        if (side == "SELL" and price <= limit) or (side == "BUY" and price < limit):
            through += shares
        elif side == "BUY" and price == limit:
            at_limit += shares
    if limit > best_bid:
        return through + at_limit
    return through + max(D("0"), at_limit - queue_ahead)


def _retry_dropped_connection(call):
    """Run call, once more if the server had dropped the pooled connection ("Server disconnected").

    A reused HTTP/2 connection the server already closed fails the request outright, and one
    failed book used to abort a whole discovery pass. A retry gets a fresh connection; timeouts
    and other errors are not retried.
    """
    try:
        return call()
    except Exception as error:
        import httpx
        if not isinstance(error.__cause__ or error, httpx.RemoteProtocolError):
            raise
        return call()


class ShadowClient:
    """Market data from a public client; FAK fills and GTD limit BUYs stay in a local paper ledger.

    Thread-safe: the router (main loop) and the copy lane (own thread) share one instance. Only
    the paper cash/ledger is guarded by a lock (never held across a book read); every thread
    uses its own SQLite connection and, given market_factory, its own HTTP client.
    """

    def __init__(self, market_client, connection=None, starting_cash=STARTING_CASH, fill_cfg=None,
                 market_factory=None):
        """fill_cfg: copy_trading config; shadow_trade_fills (default on) also fills a resting BUY
        from real on-chain trades at/below its limit, read once when the order ends.
        market_factory: builds the public client for threads other than the owner (None: share it)."""
        self._owner_market = market_client
        self._market_factory = market_factory
        self._fill_cfg = dict(fill_cfg or {})
        self._connection = connection
        self._owner = threading.get_ident()
        self._local = threading.local()
        self._lock = threading.RLock()
        self._db_path = None
        if connection is not None:
            try:
                self._db_path = connection.execute("PRAGMA database_list").fetchone()[2] or None
            except Exception:
                self._db_path = None
        self.starting_cash = D(str(starting_cash))
        self.cash = self.starting_cash
        self._orders: dict = {}
        self._trades: dict = {}
        self._seq = 1
        if connection is not None:
            self.load(connection)

    def _conn(self):
        """The owner thread's connection, or a per-thread one on the same database file."""
        if self._connection is None or threading.get_ident() == self._owner or not self._db_path:
            return self._connection
        conn = getattr(self._local, "conn", None)
        if conn is None:
            import store
            conn = self._local.conn = store.connect(self._db_path)
        return conn

    @property
    def _market(self):
        """The owner thread's public client, or a per-thread one from market_factory. The copy
        lane and its hot-path pool share one (thread-safe HTTP pool) so venue.keep_warm keeps
        every copy read on a warm connection."""
        if self._market_factory is None or threading.get_ident() == self._owner:
            return self._owner_market
        import venue
        name = threading.current_thread().name
        if name == "copytrade-lane" or name.startswith(venue.HOT_THREAD_PREFIX):
            with self._lock:
                if getattr(self, "_copy_market", None) is None:
                    self._copy_market = self._market_factory()
                return self._copy_market
        market = getattr(self._local, "market", None)
        if market is None:
            market = self._local.market = self._market_factory()
        return market

    def load(self, connection):
        self._connection = connection
        self.cash = seed_bankroll(connection, self.starting_cash)
        raw = connection.execute(
            "SELECT value FROM runtime_state WHERE key = ?", (LEDGER_KEY,)
        ).fetchone()
        if not raw:
            return
        try:
            payload = json.loads(raw[0])
        except Exception:
            return
        self._seq = int(payload.get("seq", 1))
        self._orders = payload.get("orders", {})
        self._trades = payload.get("trades", {})
        # seed_bankroll only sees fills; re-lock notional for live unfilled GTD BUYs.
        reserved = D("0")
        for raw in self._orders.values():
            if raw.get("status") == "LIVE" and raw.get("order_type") == "GTD" and D(str(raw.get("size_matched") or 0)) <= 0:
                cost = self._gtd_notional(raw)
                raw["reserved"] = str(cost)
                reserved += cost
            else:
                raw["reserved"] = "0"
        self.cash = (self.cash - reserved).quantize(D("0.01"))
        self._persist()

    def _persist(self):
        conn = self._conn()
        if conn is None:
            return
        with self._lock, conn:
            conn.execute(
                "INSERT OR REPLACE INTO runtime_state VALUES ('collateral_balance', ?)",
                (str(self.cash.quantize(D("0.01"))),),
            )
            conn.execute(
                "INSERT OR REPLACE INTO runtime_state VALUES (?, ?)",
                (
                    LEDGER_KEY,
                    json.dumps({"seq": self._seq, "orders": self._orders, "trades": self._trades}),
                ),
            )

    def _next_id(self, prefix):
        ident = f"{prefix}-{self._seq}"
        self._seq += 1
        return ident

    def _gtd_notional(self, raw):
        """Limit notional (shares x limit) of a paper GTD BUY, rounded down to a cent."""
        shares = D(str(raw.get("original_size") or 0))
        price = D(str(raw.get("limit_price") or 0))
        if shares <= 0 or price <= 0:
            return D("0")
        return (shares * price).quantize(D("0.01"), rounding=ROUND_DOWN)

    def _reserved_of(self, raw):
        return D(str(raw.get("reserved") or 0))

    def _reserve(self, raw):
        """Lock the limit notional in cash while the order rests. No-op if already reserved."""
        if self._reserved_of(raw) > 0:
            return
        cost = self._gtd_notional(raw)
        self.cash -= cost
        raw["reserved"] = str(cost)

    def _release_reserve(self, raw):
        """Return reserved cash (cancel / expiry with no fill)."""
        reserved = self._reserved_of(raw)
        if reserved > 0:
            self.cash += reserved
        raw["reserved"] = "0"

    def _debit_using_reserve(self, raw, amount):
        """Spend `amount`, converting any reservation on this order instead of a second debit."""
        reserved = self._reserved_of(raw)
        raw["reserved"] = "0"
        self.cash += reserved
        self.cash -= amount

    def get_order_book(self, token_id=None, asset_id=None, **kwargs):
        book = _retry_dropped_connection(lambda: self._market.get_order_book(token_id=token_id, asset_id=asset_id, **kwargs))
        self._local.last_book = (str(token_id or asset_id), book)  # bid queue at post, no extra request
        return book

    def get_order_books(self, token_ids=None, asset_ids=None, **kwargs):
        """Batch /books read (venue.quotes); market data only, nothing is recorded."""
        return _retry_dropped_connection(lambda: self._market.get_order_books(token_ids=token_ids, asset_ids=asset_ids, **kwargs))

    def _trade_fills_on(self):
        return bool(self._fill_cfg.get("shadow_trade_fills", True))

    def _rpc(self, method, params):
        from copytrade import tracker
        endpoints = list(self._fill_cfg.get("rpc_endpoints") or tracker.DEFAULT_RPC_ENDPOINTS)
        return tracker.rpc_call(endpoints, method, params, timeout=float(self._fill_cfg.get("rpc_timeout_seconds", 8)))

    def _queue_at_post(self, token_id, price):
        """(post block, best bid, size resting at our price) for the trade-through check; {} if unknown."""
        try:
            last = getattr(self._local, "last_book", None)
            book = last[1] if last and last[0] == token_id else None
            if book is None:
                return {}
            bids = [lv for lv in (getattr(book, "bids", None) or ()) if lv.size > 0]
            best = max((lv.price for lv in bids), default=D("0"))
            queued = sum((lv.size for lv in bids if lv.price == price), D("0"))
            block = int(self._rpc("eth_blockNumber", []), 16)
        except Exception:
            return {}
        return {"post_block": block, "best_bid": str(best), "queue_ahead": str(queued)}

    def _trade_through_fill(self, raw, chunk=10, max_blocks=120):
        """Once, when a resting paper BUY ends: fill it at its limit if real trades would have."""
        if raw.get("status") != "LIVE" or raw.get("trade_checked") or "post_block" not in raw or not self._trade_fills_on():
            return
        raw["trade_checked"] = True
        from copytrade import tracker
        limit, shares = D(raw["limit_price"]), D(raw["original_size"])
        try:
            start = int(raw["post_block"]) + 1
            end = min(int(self._rpc("eth_blockNumber", []), 16), start + max_blocks - 1)
            logs = []
            for block in range(start, end + 1, chunk):
                logs += self._rpc("eth_getLogs", [{"fromBlock": hex(block), "toBlock": hex(min(end, block + chunk - 1)),
                                                   "address": list(tracker.EXCHANGE_CONTRACTS),
                                                   "topics": [tracker.ORDER_FILLED_TOPIC]}]) or []
            fills = tracker.token_maker_fills(logs, raw["asset_id"])
        except Exception as e:
            print(f"[SHADOW] Trade-through check {raw['id']} skipped: {str(e)[:80]}", flush=True)
            return
        got = trade_through_shares(fills, limit, raw.get("best_bid", "0"), raw.get("queue_ahead", "0"))
        cost = (shares * limit).quantize(D("0.01"), rounding=ROUND_DOWN)
        available = self.cash + self._reserved_of(raw)
        filled = got >= shares and cost <= available
        print(f"[SHADOW] Trade-through check {raw['id']} @ {limit}: {len(fills)} fills in blocks {start}-{end}, "
              f"{got:.2f}/{shares} shares available -> {'FILLED' if filled else 'no fill'}", flush=True)
        if filled:
            self._debit_using_reserve(raw, cost)
            self._record_fill(raw["id"], raw["asset_id"], "BUY", shares, limit, "GTD")
        self._persist()

    def list_markets(self, **kwargs):
        return self._market.list_markets(**kwargs)

    def create_market_order(self, **arguments):
        return arguments

    def create_limit_order(self, **arguments):
        return dict(arguments, order_type="GTD")

    def _record_fill(self, order_id, token_id, side, shares, price, order_type, status="MATCHED"):
        trade_id = self._next_id("shadow-trd")
        order = self._orders.setdefault(order_id, {"id": order_id, "associate_trades": [], "order_type": order_type,
                                                   "original_size": str(shares), "size_matched": "0"})
        order.update(status=status, size_matched=str(shares))
        order["associate_trades"].append(trade_id)
        self._trades[trade_id] = {
            "id": trade_id,
            "asset_id": token_id,
            "side": side,
            "status": "CONFIRMED",
            "size": str(shares),
            "price": str(price),
            "matched_at": datetime.now(timezone.utc).isoformat(),
            "taker_order_id": order_id,
            "maker_orders": [],
        }
        return trade_id

    def _post_limit(self, signed, book):
        """GTD limit BUY: fills at the ask when marketable, else rests at the limit price."""
        token_id = str(signed["token_id"])
        price, shares = D(str(signed["price"])), D(str(signed["size"]))
        notional = (shares * price).quantize(D("0.01"), rounding=ROUND_DOWN)
        if shares <= 0 or notional > self.cash:
            return SimpleNamespace(ok=False, order_id=None, trade_ids=[])
        order_id = self._next_id("shadow-ord")
        self._orders[order_id] = {"id": order_id, "associate_trades": [], "status": "LIVE", "order_type": "GTD",
                                  "original_size": str(shares), "size_matched": "0", "asset_id": token_id,
                                  "limit_price": str(price), "expiration": int(signed["expiration"]),
                                  "reserved": "0"}
        raw = self._orders[order_id]
        trade_ids = []
        if book["ask"] <= price:
            self.cash -= (shares * book["ask"]).quantize(D("0.01"), rounding=ROUND_DOWN)
            trade_ids.append(self._record_fill(order_id, token_id, "BUY", shares, book["ask"], "GTD"))
        else:
            self._reserve(raw)
            if self._trade_fills_on():
                raw.update(self._queue_at_post(token_id, price))
        self._persist()
        return SimpleNamespace(ok=True, order_id=order_id, trade_ids=trade_ids)

    def _refresh_resting(self, raw):
        """A resting paper BUY fills at its limit only when a fresh book shows ask <= limit."""
        if raw.get("status") != "LIVE":
            return
        if time.time() >= int(raw.get("expiration", 0)):
            self._trade_through_fill(raw)
            if raw.get("status") != "LIVE":
                return
            raw["status"] = "EXPIRED"
            self._release_reserve(raw)
            self._persist()
            return
        import venue
        try:
            book = venue.quote(self, raw["asset_id"])
        except Exception:
            return
        price = D(raw["limit_price"])
        if book["ask"] <= price:
            shares = D(raw["original_size"])
            cost = (shares * price).quantize(D("0.01"), rounding=ROUND_DOWN)
            if cost <= self.cash + self._reserved_of(raw):
                self._debit_using_reserve(raw, cost)
                self._record_fill(raw["id"], raw["asset_id"], "BUY", shares, price, "GTD")
                self._persist()

    def cancel_order(self, order_id=None, **kwargs):
        with self._lock:
            raw = self._orders.get(order_id)
            if raw is None:
                return SimpleNamespace(canceled=(), not_canceled={order_id: "order not found"})
            self._refresh_resting(raw)  # a fill that happened before the cancel arrived still counts
            self._trade_through_fill(raw)
            if raw.get("status") != "LIVE":
                return SimpleNamespace(canceled=(), not_canceled={order_id: f"order is {raw.get('status')}"})
            raw["status"] = "CANCELED"
            self._release_reserve(raw)
            self._persist()
            return SimpleNamespace(canceled=(order_id,), not_canceled={})

    def post_order(self, signed):
        import venue
        rejected = SimpleNamespace(ok=False, order_id=None, trade_ids=[])
        try:
            book = venue.quote(self, str(signed["token_id"]))  # network read outside the ledger lock
        except Exception:
            return rejected
        with self._lock:
            if signed.get("order_type") == "GTD":
                try:
                    return self._post_limit(signed, book)
                except Exception:
                    return rejected
            return self._post_fak(signed, book)

    def _post_fak(self, signed, book):
        rejected = SimpleNamespace(ok=False, order_id=None, trade_ids=[])
        try:
            token_id = str(signed["token_id"])
            side = signed["side"]
            bound = D(str(signed["max_price"] if side == "BUY" else signed["min_price"]))
            now = datetime.now(timezone.utc)
            if side == "BUY":
                if book["ask"] > bound:
                    return rejected
                price = book["ask"]
                quantity = D(str(signed["amount"]))
                shares = (quantity / bound).quantize(D(".01"), rounding=ROUND_DOWN)
                cost = (shares * price).quantize(D("0.01"), rounding=ROUND_DOWN)
                if shares <= 0 or cost > self.cash:
                    return rejected
                self.cash -= cost
            elif side == "SELL":
                if book["bid"] < bound:
                    return rejected
                price = book["bid"]
                shares = D(str(signed["shares"]))
                held = self._held(token_id)
                if shares <= 0 or shares > held:
                    return rejected
                self.cash += (shares * price).quantize(D("0.01"), rounding=ROUND_DOWN)
            else:
                return rejected
            order_id = self._next_id("shadow-ord")
            trade_id = self._next_id("shadow-trd")
            self._orders[order_id] = {
                "id": order_id,
                "associate_trades": [trade_id],
                "status": "MATCHED",
                "order_type": "FAK",
                "original_size": str(shares),
                "size_matched": str(shares),
            }
            self._trades[trade_id] = {
                "id": trade_id,
                "asset_id": token_id,
                "side": side,
                "status": "CONFIRMED",
                "size": str(shares),
                "price": str(price),
                "matched_at": now.isoformat(),
                "taker_order_id": order_id,
                "maker_orders": [],
            }
            self._persist()
            return SimpleNamespace(ok=True, order_id=order_id, trade_ids=[trade_id])
        except Exception:
            return rejected

    def _held(self, token_id):
        if self._conn() is not None:
            import queries
            held = queries.holdings(self._conn(), token_id)
            if held:
                return D(str(held[0]["shares"]))
        # Fall back to confirmed paper sells/buys in this process (before sqlite confirm).
        size = D("0")
        for trade in self._trades.values():
            if trade["asset_id"] != token_id:
                continue
            qty = D(str(trade["size"]))
            size += qty if trade["side"] == "BUY" else -qty
        return size

    def _as_order(self, raw):
        return SimpleNamespace(
            id=raw["id"],
            associate_trades=list(raw["associate_trades"]),
            status=raw["status"],
            order_type=raw["order_type"],
            original_size=D(str(raw["original_size"])),
            size_matched=D(str(raw["size_matched"])),
        )

    def _as_trade(self, raw):
        return SimpleNamespace(
            id=raw["id"],
            asset_id=raw["asset_id"],
            side=raw["side"],
            status=raw["status"],
            size=D(str(raw["size"])),
            price=D(str(raw["price"])),
            matched_at=datetime.fromisoformat(raw["matched_at"]),
            taker_order_id=raw["taker_order_id"],
            maker_orders=(),
        )

    def get_order(self, order_id=None, **kwargs):
        with self._lock:
            raw = self._orders.get(order_id)
            if raw is None:
                raise KeyError(order_id)
            self._refresh_resting(raw)
            return self._as_order(raw)

    def list_account_trades(self, id=None, **kwargs):
        if id is not None:
            raw = self._trades.get(id)
            items = [self._as_trade(raw)] if raw else []
        else:
            items = [self._as_trade(t) for t in self._trades.values()]
        return _page(items)

    def list_open_orders(self, **kwargs):
        with self._lock:
            live = [SimpleNamespace(id=o["id"], asset_id=o.get("asset_id")) for o in self._orders.values() if o.get("status") == "LIVE"]
        return _page(live)

    def get_balance_allowance(self, asset_type="COLLATERAL", **kwargs):
        micros = (self.cash.quantize(D("0.01")) * D("1000000")).quantize(D("1"))
        return SimpleNamespace(balance=str(int(micros)))

    def list_positions(self):
        rows = []
        conn = self._conn()
        if conn is not None:
            import queries
            for holding in queries.holdings(conn):
                token = holding["token_id"]
                title, option = token, "YES"
                row = conn.execute(
                    "SELECT question, option FROM candidates WHERE token_id=?", (token,)
                ).fetchone()
                if row:
                    title, option = row[0] or token, row[1] or "YES"
                rows.append(
                    SimpleNamespace(
                        token_id=token,
                        current_size=D(str(holding["shares"])),
                        avg_price=holding["average_purchase_price"] or D("0"),
                        outcome=option,
                        title=title,
                        status="OPEN",
                    )
                )
        return _page(rows)

    def settle_position(self, token_id, shares, payout):
        """Paper redemption of a resolved market: credit payout x shares (the caller closes the lots)."""
        with self._lock:
            self.cash += D(str(shares)) * D(str(payout))
            self._persist()
        return self.cash

    def get_portfolio_value(self, **kwargs):
        mtm = D("0")
        if self._conn() is not None:
            import queries, venue
            from copytrade.executor import token_market_price
            holdings = queries.holdings(self._conn())
            books = venue.quotes(self, [h["token_id"] for h in holdings])  # one batch, not one read per holding
            # No book (closed/resolved market): value at the payout or outcome price, cost only if unknown.
            unbooked = [h for h in holdings if not isinstance(books.get(h["token_id"]), dict)]
            fallback = dict(zip((h["token_id"] for h in unbooked),
                                venue.parallel_map(lambda h: token_market_price(self, h["token_id"])[0], unbooked)))
            for holding in holdings:
                book = books.get(holding["token_id"])
                if isinstance(book, dict):
                    mtm += D(str(holding["shares"])) * book["bid"]
                    continue
                price = fallback.get(holding["token_id"])
                if price is None or isinstance(price, Exception):
                    price = holding["average_purchase_price"] or D("0")
                mtm += D(str(holding["shares"])) * price
        reserved = D("0")
        for raw in self._orders.values():
            if raw.get("status") == "LIVE":
                reserved += self._reserved_of(raw) or self._gtd_notional(raw)
        reserved = reserved.quantize(D("0.01"))
        equity = (self.cash + reserved + mtm).quantize(D("0.01"))
        return SimpleNamespace(value=equity, cash=self.cash.quantize(D("0.01")),
                               holdings_value=mtm.quantize(D("0.01")), reserved=reserved)
