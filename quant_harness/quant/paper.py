"""Transactional daily paper execution. No network, broker, model or real funds."""
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Context, Decimal, ROUND_FLOOR, ROUND_HALF_EVEN, localcontext
import hashlib
import json
from pathlib import Path
import sqlite3

from quant_harness.quant.backtest import (
    BPS, BacktestConfig, StrategySpec, _affordable, _fee,
)
from quant_harness.quant.market import (
    Bar, Instrument, MarketSnapshot, MAX_BARS, canonical_json, decimal_text, decimal_value,
)
from quant_harness.quant.paper_risk import RiskLimits, check_order, drawdown_exceeded

PAPER_VERSION = "daily-paper-v1"
MAX_ORDER_SHARES = 10**12


def _hash(payload):
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class PaperPlan:
    instrument: Instrument
    source: str
    strategy: StrategySpec
    config: BacktestConfig
    target_pct: Decimal
    limits: RiskLimits

    def __post_init__(self):
        if (not isinstance(self.instrument, Instrument) or not isinstance(self.strategy, StrategySpec)
                or not isinstance(self.config, BacktestConfig) or not isinstance(self.limits, RiskLimits)
                or not isinstance(self.source, str) or not self.source.strip() or len(self.source) > 256):
            raise ValueError("validated paper plan required")
        object.__setattr__(self, "source", self.source.strip())
        object.__setattr__(self, "target_pct", decimal_value(self.target_pct,
            minimum=Decimal("0.0001"), maximum=Decimal("100"), places=4, label="target_pct"))
        if self.target_pct > self.limits.max_position_pct:
            raise ValueError("target allocation must not exceed risk limit")

    def payload(self):
        return {"version": PAPER_VERSION, "instrument": {"symbol": self.instrument.symbol,
                "currency": self.instrument.currency}, "source": self.source,
                "strategy": self.strategy.payload(), "config": self.config.payload(),
                "target_pct": decimal_text(self.target_pct), "limits": self.limits.payload()}

    @property
    def plan_id(self):
        return _hash(self.payload())

    @classmethod
    def from_payload(cls, value):
        if (not isinstance(value, dict) or set(value) != {
            "version", "instrument", "source", "strategy", "config", "target_pct", "limits"}
                or value["version"] != PAPER_VERSION):
            raise ValueError("invalid paper plan schema")
        instrument = value["instrument"]
        if not isinstance(instrument, dict) or set(instrument) != {"symbol", "currency"}:
            raise ValueError("invalid paper instrument")
        return cls(Instrument(**instrument), value["source"], StrategySpec.from_payload(value["strategy"]),
                   BacktestConfig.from_payload(value["config"]), value["target_pct"],
                   RiskLimits.from_payload(value["limits"]))


class PaperStore:
    """One account per persistent SQLite file. All control methods are trusted-host-only."""

    def __init__(self, path: str | Path, plan: PaperPlan | None = None):
        self.path = str(path)
        if self.path == ":memory:":
            raise ValueError("paper store requires persistent file")
        if plan is not None and not isinstance(plan, PaperPlan):
            raise ValueError("validated plan required")
        if plan is None and not Path(self.path).is_file():
            raise FileNotFoundError(self.path)
        with self._transaction() as db:
            # Each DDL statement is executed inside the transaction; executescript
            # would implicitly commit before running the schema.
            for ddl in (
                """CREATE TABLE IF NOT EXISTS account (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    plan TEXT NOT NULL, plan_id TEXT NOT NULL, mode TEXT NOT NULL,
                    halt_reason TEXT, cash TEXT NOT NULL, shares INTEGER NOT NULL,
                    peak TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS bars (
                    session TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY, signal_date TEXT NOT NULL UNIQUE REFERENCES bars(session),
                    side TEXT NOT NULL, quantity INTEGER NOT NULL, status TEXT NOT NULL,
                    filled_qty INTEGER NOT NULL DEFAULT 0, resolved_date TEXT, reason TEXT
                )""",
                """CREATE TABLE IF NOT EXISTS fills (
                    order_id TEXT PRIMARY KEY REFERENCES orders(order_id),
                    signal_date TEXT NOT NULL, fill_date TEXT NOT NULL REFERENCES bars(session),
                    side TEXT NOT NULL, quantity INTEGER NOT NULL, reference_open TEXT NOT NULL,
                    price TEXT NOT NULL, fee TEXT NOT NULL, slippage TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS equity (
                    session TEXT PRIMARY KEY REFERENCES bars(session), cash TEXT NOT NULL,
                    shares INTEGER NOT NULL, equity TEXT NOT NULL, peak TEXT NOT NULL, drawdown TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT NOT NULL,
                    session TEXT, order_id TEXT, reason TEXT, at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )""",
            ):
                db.execute(ddl)
            row = db.execute("SELECT * FROM account WHERE singleton=1").fetchone()
            if row is None:
                if plan is None:
                    raise ValueError("initialize a paper account with an explicit plan")
                cash = decimal_text(plan.config.initial_cash)
                db.execute("INSERT INTO account VALUES(1,?,?,'paused',NULL,?,0,?)",
                           (canonical_json(plan.payload()), plan.plan_id, cash, cash))
                self._event(db, "initialized")
            else:
                existing = self._plan(row)
                if plan is not None and existing.plan_id != plan.plan_id:
                    raise ValueError("paper plan is immutable; create a separate account")

    @contextmanager
    def _transaction(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            db.execute("BEGIN IMMEDIATE")
            with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
                yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _account(db):
        row = db.execute("SELECT * FROM account WHERE singleton=1").fetchone()
        if row is None:
            raise ValueError("paper account missing")
        return row

    @staticmethod
    def _plan(row):
        plan = PaperPlan.from_payload(json.loads(row["plan"]))
        if plan.plan_id != row["plan_id"]:
            raise ValueError("paper plan fingerprint mismatch")
        return plan

    @property
    def plan(self):
        with self._transaction() as db:
            return self._plan(self._account(db))

    @staticmethod
    def _event(db, event, session=None, order_id=None, reason=None):
        db.execute("INSERT INTO events(event,session,order_id,reason) VALUES(?,?,?,?)",
                   (event, session, order_id, reason))

    @staticmethod
    def _last_session(db):
        return db.execute("SELECT MAX(session) FROM bars").fetchone()[0]

    def _resolve(self, db, order, status, session, reason=None, filled_qty=0):
        db.execute("UPDATE orders SET status=?,filled_qty=?,resolved_date=?,reason=? WHERE order_id=?",
                   (status, filled_qty, session, reason, order["order_id"]))
        self._event(db, status, session, order["order_id"], reason)

    def _cancel_pending(self, db, session, reason):
        for order in db.execute("SELECT * FROM orders WHERE status='pending'").fetchall():
            self._resolve(db, order, "cancelled", session, reason)

    def enable(self):
        with self._transaction() as db:
            row = self._account(db)
            self._ensure_reconciled(db)
            if row["mode"] == "halted":
                raise PermissionError("halt is sticky; investigate and open a separately approved account")
            if row["mode"] != "enabled":
                db.execute("UPDATE account SET mode='enabled' WHERE singleton=1")
                self._event(db, "enabled", self._last_session(db))

    def pause(self):
        with self._transaction() as db:
            row = self._account(db)
            self._plan(row)
            if row["mode"] == "enabled":
                session = self._last_session(db)
                self._cancel_pending(db, session, "operator_pause")
                db.execute("UPDATE account SET mode='paused' WHERE singleton=1")
                self._event(db, "paused", session)

    def _halt(self, db, session):
        db.execute("UPDATE account SET mode='halted',halt_reason='max_drawdown' WHERE singleton=1")
        self._cancel_pending(db, session, "max_drawdown")
        self._event(db, "halted", session, reason="max_drawdown")

    @staticmethod
    def _price(reference, side, cfg):
        return reference * (1 + cfg.slippage_bps / BPS if side == "buy"
                            else 1 - cfg.slippage_bps / BPS)

    def _fill_at_open(self, db, plan, bar, previous, cash, shares, peak):
        session = bar.session.isoformat()
        row = self._account(db)
        if row["mode"] == "enabled" and drawdown_exceeded(cash + shares * bar.open, peak, plan.limits):
            self._halt(db, session)
        if self._account(db)["mode"] != "enabled":
            return cash, shares
        order = db.execute("SELECT * FROM orders WHERE status='pending'").fetchone()
        if order is None:
            return cash, shares
        if previous is None or order["signal_date"] != previous.session.isoformat():
            raise RuntimeError("pending order is not from the immediately prior observed session")
        side = order["side"]
        cfg = plan.config
        cap = int((Decimal(previous.volume) * cfg.max_participation_pct / 100)
                  .to_integral_value(rounding=ROUND_FLOOR))
        price = self._price(bar.open, side, cfg)
        qty = min(order["quantity"], cap)
        if side == "buy":
            qty = _affordable(cash, price, qty, cfg.commission_bps)
        else:
            qty = min(qty, shares)
        if not qty:
            self._resolve(db, order, "cancelled", session, "no_executable_quantity")
            return cash, shares
        fee = _fee(price, qty, cfg.commission_bps)
        reason = check_order(side=side, quantity=qty, execution_price=price, mark=bar.open,
                             fee=fee, cash=cash, shares=shares, limits=plan.limits)
        if reason:
            self._resolve(db, order, "rejected", session, reason)
            return cash, shares
        notional = price * qty
        cash += -notional - fee if side == "buy" else notional - fee
        shares += qty if side == "buy" else -qty
        db.execute("INSERT INTO fills VALUES(?,?,?,?,?,?,?,?,?)",
            (order["order_id"], order["signal_date"], session, side, qty,
             decimal_text(bar.open), decimal_text(price), decimal_text(fee),
             decimal_text(abs(price - bar.open) * qty)))
        status = "filled" if qty == order["quantity"] else "partial_cancelled"
        self._resolve(db, order, status, session,
                      None if status == "filled" else "unfilled_remainder_expired", qty)
        return cash, shares

    def _signal_at_close(self, db, plan, bar, history, cash, shares, equity):
        if self._account(db)["mode"] != "enabled":
            return
        desired = int((equity * plan.target_pct / 100 / bar.close)
                      .to_integral_value(rounding=ROUND_FLOOR)) if plan.strategy.target(history) else 0
        delta = desired - shares
        if not delta:
            return
        qty, side = min(abs(delta), MAX_ORDER_SHARES), "buy" if delta > 0 else "sell"
        cfg = plan.config
        price = self._price(bar.close, side, cfg)
        # Sizing uses available cash at the signal; order is independently
        # rechecked at actual opening price and capacity.
        if side == "buy":
            qty = _affordable(cash, price, qty, cfg.commission_bps)
        if not qty:
            return
        reason = check_order(side=side, quantity=qty, execution_price=price, mark=bar.close,
            fee=_fee(price, qty, cfg.commission_bps), cash=cash, shares=shares, limits=plan.limits)
        session = bar.session.isoformat()
        order_id = _hash({"plan_id": plan.plan_id, "signal_date": session})
        status = "rejected" if reason else "pending"
        db.execute("INSERT INTO orders(order_id,signal_date,side,quantity,status,resolved_date,reason) "
                   "VALUES(?,?,?,?,?,?,?)", (order_id, session, side, qty, status,
                                              session if reason else None, reason))
        self._event(db, status, session, order_id, reason)

    def sync(self, snapshot: MarketSnapshot, *, limit=100):
        """Process a cumulative authorized snapshot; each bounded batch is atomic."""
        if not isinstance(snapshot, MarketSnapshot) or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("validated snapshot and batch limit 1 to 100 required")
        with self._transaction() as db:
            self._ensure_reconciled(db)
            row = self._account(db)
            plan = self._plan(row)
            if snapshot.instrument != plan.instrument or snapshot.source != plan.source:
                raise ValueError("snapshot instrument/source does not match the paper plan")
            archived = db.execute("SELECT * FROM bars ORDER BY session").fetchall()
            if len(snapshot.bars) < len(archived):
                raise ValueError("snapshot is truncated; cumulative history required")
            for saved, incoming in zip(archived, snapshot.bars):
                if saved["digest"] != _hash(incoming.payload()):
                    raise ValueError("snapshot replaces or omits an already processed bar")
            cash, shares, peak = Decimal(row["cash"]), row["shares"], Decimal(row["peak"])
            count = min(limit, len(snapshot.bars) - len(archived))
            for i in range(len(archived), len(archived) + count):
                bar = snapshot.bars[i]
                session = bar.session.isoformat()
                payload = bar.payload()
                db.execute("INSERT INTO bars VALUES(?,?,?)", (session, canonical_json(payload), _hash(payload)))
                cash, shares = self._fill_at_open(db, plan, bar,
                    snapshot.bars[i - 1] if i else None, cash, shares, peak)
                equity = cash + shares * bar.close
                if self._account(db)["mode"] == "enabled" and drawdown_exceeded(equity, peak, plan.limits):
                    self._halt(db, session)
                peak = max(peak, equity)
                dd = (peak - equity) / peak
                db.execute("INSERT INTO equity VALUES(?,?,?,?,?,?)", (session, decimal_text(cash),
                           shares, decimal_text(equity), decimal_text(peak), decimal_text(dd)))
                self._signal_at_close(db, plan, bar, snapshot.bars[max(0, i - 999):i + 1],
                                      cash, shares, equity)
                db.execute("UPDATE account SET cash=?,shares=?,peak=? WHERE singleton=1",
                           (decimal_text(cash), shares, decimal_text(peak)))
                self._event(db, "bar_processed", session)
            self._ensure_reconciled(db)
            return count

    def _reconcile(self, db):
        """Reconstruct cash, holdings, daily equity and fill links from immutable ledger rows."""
        row = self._account(db)
        plan = self._plan(row)
        cfg = plan.config
        problems = []
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            problems.append("orphan_ledger")
        cash, shares, peak = cfg.initial_cash, 0, cfg.initial_cash
        bars = db.execute("SELECT * FROM bars ORDER BY session").fetchall()
        orders = {o["order_id"]: o for o in db.execute("SELECT * FROM orders")}
        fills = {f["order_id"]: f for f in db.execute("SELECT * FROM fills")}
        by_session = {}
        for f in fills.values():
            by_session.setdefault(f["fill_date"], []).append(f)
        prev = None
        for saved in bars:
            bar = Bar.from_payload(json.loads(saved["payload"]))
            session = saved["session"]
            if _hash(bar.payload()) != saved["digest"] or bar.session.isoformat() != session:
                problems.append("bar_digest:" + session)
            batch = by_session.get(session, [])
            if len(batch) > 1:
                problems.append("multiple_fills:" + session)
            for f in batch:
                order = orders.get(f["order_id"])
                qty, side = f["quantity"], f["side"]
                price, fee = Decimal(f["price"]), Decimal(f["fee"])
                cap = int(Decimal(prev.volume) * cfg.max_participation_pct / 100) if prev else 0
                if (order is None or prev is None or f["signal_date"] != prev.session.isoformat()
                        or order["signal_date"] != f["signal_date"] or order["side"] != side
                        or order["resolved_date"] != session or order["filled_qty"] != qty
                        or order["status"] != ("filled" if qty == order["quantity"] else "partial_cancelled")
                        or not 0 < qty <= min(order["quantity"], cap)
                        or side not in {"buy", "sell"} or Decimal(f["reference_open"]) != bar.open
                        or price != self._price(bar.open, side, cfg)
                        or fee != _fee(price, qty, cfg.commission_bps)
                        or Decimal(f["slippage"]) != abs(price - bar.open) * qty):
                    problems.append("fill_link:" + f["order_id"])
                cash += -price * qty - fee if side == "buy" else price * qty - fee
                shares += qty if side == "buy" else -qty
                if cash < 0 or shares < 0:
                    problems.append("negative_balance:" + session)
            equity = cash + shares * bar.close
            peak = max(peak, equity)
            point = db.execute("SELECT * FROM equity WHERE session=?", (session,)).fetchone()
            if (point is None or Decimal(point["cash"]) != cash or point["shares"] != shares
                    or Decimal(point["equity"]) != equity or Decimal(point["peak"]) != peak
                    or Decimal(point["drawdown"]) != (peak - equity) / peak):
                problems.append("equity:" + session)
            prev = bar
        if (Decimal(row["cash"]) != cash or row["shares"] != shares or Decimal(row["peak"]) != peak):
            problems.append("account_balance")
        if len(bars) != db.execute("SELECT COUNT(*) FROM equity").fetchone()[0]:
            problems.append("equity_count")
        if len(bars) > MAX_BARS:
            problems.append("history_limit")
        last = bars[-1]["session"] if bars else None
        pending = [o for o in orders.values() if o["status"] == "pending"]
        if (len(pending) > 1 or any(o["signal_date"] != last for o in pending)
                or (pending and row["mode"] != "enabled")):
            problems.append("pending_order")
        for o in orders.values():
            status, qty = o["status"], o["filled_qty"]
            if (status not in {"pending", "filled", "partial_cancelled", "cancelled", "rejected"}
                    or o["side"] not in {"buy", "sell"} or not 0 < o["quantity"] <= MAX_ORDER_SHARES
                    or (status in {"filled", "partial_cancelled"}) != (o["order_id"] in fills)
                    or (status not in {"filled", "partial_cancelled"} and qty != 0)
                    or (status == "pending") != (o["resolved_date"] is None)
                    or o["order_id"] != _hash({"plan_id": plan.plan_id, "signal_date": o["signal_date"]})):
                problems.append("order:" + o["order_id"])
        if row["mode"] not in {"enabled", "paused", "halted"}:
            problems.append("mode")
        return {"ok": not problems, "problems": problems, "observations": len(bars)}

    def _ensure_reconciled(self, db):
        if not self._reconcile(db)["ok"]:
            raise RuntimeError("paper reconciliation failed; processing blocked")

    def reconcile(self):
        with self._transaction() as db:
            return self._reconcile(db)

    def record_poll(self, *, success: bool, reason: str):
        """Host-only heartbeat; separate from atomic trade/batch state."""
        if type(success) is not bool or not isinstance(reason, str) or len(reason) > 100:
            raise ValueError("invalid poll record")
        with self._transaction() as db:
            self._event(db, "poll_succeeded" if success else "poll_failed",
                        self._last_session(db), reason=reason)

    def report(self):
        with self._transaction() as db:
            row = self._account(db)
            plan = self._plan(row)
            orders = [dict(o) for o in db.execute("SELECT * FROM orders ORDER BY signal_date")]
            fills = [dict(f) for f in db.execute("SELECT * FROM fills ORDER BY fill_date")]
            equity = [dict(e) for e in db.execute("SELECT * FROM equity ORDER BY session")]
            value = Decimal(equity[-1]["equity"]) if equity else plan.config.initial_cash
            poll = db.execute("SELECT * FROM events WHERE event IN ('poll_succeeded','poll_failed') "
                              "ORDER BY sequence DESC LIMIT 1").fetchone()
            return {"plan_id": plan.plan_id, "plan": plan.payload(), "mode": row["mode"],
                    "halt_reason": row["halt_reason"], "last_poll": dict(poll) if poll else None, "cash": row["cash"], "shares": row["shares"],
                    "equity": decimal_text(value), "observations": len(equity),
                    "last_session": equity[-1]["session"] if equity else None,
                    "total_fees": decimal_text(sum((Decimal(f["fee"]) for f in fills), Decimal(0))),
                    "total_slippage": decimal_text(sum((Decimal(f["slippage"]) for f in fills), Decimal(0))),
                    "total_return": float(value / plan.config.initial_cash - 1),
                    "max_drawdown": max((float(e["drawdown"]) for e in equity), default=0.0),
                    "orders": orders, "fills": fills, "equity_curve": equity,
                    "events": [dict(e) for e in db.execute("SELECT * FROM events ORDER BY sequence")],
                    "reconciliation": self._reconcile(db)}
