"""模拟盘账本：paper_trade.db（与真实数据文件完全隔离）。

表：settings / base_positions / accounts / positions / orders / equity。
实时与回放账本通过 mode 字段隔离（实时/回放）。
"""

import datetime as dt
import os
import sqlite3
import threading
from contextlib import closing
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

PAPER_DB = Path(
    os.environ.get("AI_STOCK_PAPER_DB", Path(__file__).with_name("paper_trade.db"))
)

MODE_LIVE = "实时"
MODE_REPLAY = "回放"

_DEFAULT_SETTINGS = {
    "initial_cash": 100000.0,
    "buy_qty": 500,
    "sell_qty": 500,
    "sell_mode": "全部可用",
    "sim_running": 0,
    "commission_rate": 0.00025,
    "min_commission": 5.0,
    "stamp_tax_rate": 0.0005,
    "transfer_fee_rate": 0.00001,
    "slippage": 0.001,
}

_LOCK = threading.Lock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    initial_cash REAL NOT NULL,
    buy_qty INTEGER NOT NULL,
    sell_qty INTEGER NOT NULL,
    sell_mode TEXT NOT NULL DEFAULT '全部可用',
    sim_running INTEGER NOT NULL DEFAULT 0,
    commission_rate REAL NOT NULL,
    min_commission REAL NOT NULL,
    stamp_tax_rate REAL NOT NULL,
    transfer_fee_rate REAL NOT NULL,
    slippage REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS base_positions (
    code TEXT PRIMARY KEY,
    stock TEXT,
    cost REAL NOT NULL DEFAULT 0,
    quantity INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,
    strategy TEXT NOT NULL,
    initial_cash REAL NOT NULL,
    initial_asset REAL NOT NULL DEFAULT 0,
    cash REAL NOT NULL,
    realized_pnl REAL NOT NULL DEFAULT 0,
    last_date TEXT,
    updated_at TEXT,
    UNIQUE(mode, strategy)
);
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,
    strategy TEXT NOT NULL,
    code TEXT NOT NULL,
    stock TEXT,
    quantity INTEGER NOT NULL DEFAULT 0,
    available INTEGER NOT NULL DEFAULT 0,
    avg_cost REAL NOT NULL DEFAULT 0,
    last_price REAL NOT NULL DEFAULT 0,
    prev_close REAL NOT NULL DEFAULT 0,
    stop_loss REAL,
    take_profit REAL,
    advice_date TEXT,
    advice_horizon TEXT,
    advice_price REAL,
    updated_at TEXT,
    UNIQUE(mode, strategy, code)
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,
    strategy TEXT NOT NULL,
    code TEXT NOT NULL,
    stock TEXT,
    action TEXT NOT NULL,
    price REAL NOT NULL,
    quantity INTEGER NOT NULL,
    amount REAL NOT NULL,
    commission REAL NOT NULL DEFAULT 0,
    stamp_tax REAL NOT NULL DEFAULT 0,
    transfer_fee REAL NOT NULL DEFAULT 0,
    fee REAL NOT NULL DEFAULT 0,
    realized_pnl REAL NOT NULL DEFAULT 0,
    signal_time TEXT,
    trade_date TEXT NOT NULL,
    created_at TEXT,
    UNIQUE(mode, strategy, code, action, trade_date)
);
CREATE TABLE IF NOT EXISTS equity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,
    strategy TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    total_asset REAL NOT NULL,
    cash REAL NOT NULL,
    market_value REAL NOT NULL,
    UNIQUE(mode, strategy, trade_date)
);
"""


def _open():
    conn = sqlite3.connect(PAPER_DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=3000")
    conn.executescript(_SCHEMA)
    setting_cols = [r[1] for r in conn.execute("PRAGMA table_info(settings)")]
    if "sell_mode" not in setting_cols:
        conn.execute("ALTER TABLE settings ADD COLUMN sell_mode TEXT DEFAULT '全部可用'")
        conn.execute("UPDATE settings SET sell_mode='全部可用' WHERE sell_mode IS NULL OR sell_mode=''")
    if "sim_running" not in setting_cols:
        conn.execute("ALTER TABLE settings ADD COLUMN sim_running INTEGER DEFAULT 0")
        conn.execute("UPDATE settings SET sim_running=0 WHERE sim_running IS NULL")
    pos_cols = [r[1] for r in conn.execute("PRAGMA table_info(positions)")]
    if "prev_close" not in pos_cols:
        conn.execute("ALTER TABLE positions ADD COLUMN prev_close REAL DEFAULT 0")
        conn.execute("UPDATE positions SET prev_close=avg_cost WHERE prev_close IS NULL OR prev_close=0")
    for col_def in (
        "stop_loss REAL",
        "take_profit REAL",
        "advice_date TEXT",
        "advice_horizon TEXT",
        "advice_price REAL",
    ):
        col_name = col_def.split()[0]
        if col_name not in pos_cols:
            conn.execute(f"ALTER TABLE positions ADD COLUMN {col_def}")
    order_cols = [r[1] for r in conn.execute("PRAGMA table_info(orders)")]
    if "realized_pnl" not in order_cols:
        conn.execute("ALTER TABLE orders ADD COLUMN realized_pnl REAL DEFAULT 0")
    cols = [r[1] for r in conn.execute("PRAGMA table_info(accounts)")]
    if "initial_asset" not in cols:
        conn.execute("ALTER TABLE accounts ADD COLUMN initial_asset REAL DEFAULT 0")
        conn.execute("UPDATE accounts SET initial_asset=initial_cash WHERE initial_asset IS NULL OR initial_asset=0")
    row = conn.execute("SELECT COUNT(*) AS n FROM settings").fetchone()
    if row["n"] == 0:
        conn.execute(
            "INSERT INTO settings (id, initial_cash, buy_qty, sell_qty, sell_mode, "
            "sim_running, commission_rate, min_commission, stamp_tax_rate, "
            "transfer_fee_rate, slippage) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                _DEFAULT_SETTINGS["initial_cash"], _DEFAULT_SETTINGS["buy_qty"],
                _DEFAULT_SETTINGS["sell_qty"], _DEFAULT_SETTINGS["sell_mode"],
                _DEFAULT_SETTINGS["sim_running"], _DEFAULT_SETTINGS["commission_rate"],
                _DEFAULT_SETTINGS["min_commission"], _DEFAULT_SETTINGS["stamp_tax_rate"],
                _DEFAULT_SETTINGS["transfer_fee_rate"], _DEFAULT_SETTINGS["slippage"],
            ),
        )
    return conn


def ensure_database() -> None:
    with _LOCK, closing(_open()) as conn:
        conn.commit()


def get_settings() -> dict:
    with closing(_open()) as conn:
        row = conn.execute("SELECT * FROM settings WHERE id=1").fetchone()
    return {k: row[k] for k in row.keys() if k != "id"}


def save_settings(values: dict) -> None:
    current = get_settings()
    current.update({k: v for k, v in values.items() if k in current})
    with _LOCK, closing(_open()) as conn:
        conn.execute(
            "UPDATE settings SET initial_cash=?, buy_qty=?, sell_qty=?, sell_mode=?, "
            "sim_running=?, commission_rate=?, min_commission=?, stamp_tax_rate=?, "
            "transfer_fee_rate=?, slippage=? WHERE id=1",
            (
                float(current["initial_cash"]), int(current["buy_qty"]),
                int(current["sell_qty"]), str(current["sell_mode"]),
                int(current.get("sim_running") or 0), float(current["commission_rate"]),
                float(current["min_commission"]), float(current["stamp_tax_rate"]),
                float(current["transfer_fee_rate"]), float(current["slippage"]),
            ),
        )
        conn.commit()


def get_sim_running() -> bool:
    with closing(_open()) as conn:
        row = conn.execute("SELECT sim_running FROM settings WHERE id=1").fetchone()
    return bool(row["sim_running"]) if row else False


def set_sim_running(value: bool) -> None:
    with _LOCK, closing(_open()) as conn:
        conn.execute(
            "UPDATE settings SET sim_running=? WHERE id=1",
            (1 if value else 0,),
        )
        conn.commit()


def get_base_positions() -> list[dict]:
    with closing(_open()) as conn:
        rows = conn.execute(
            "SELECT code, stock, cost, quantity FROM base_positions ORDER BY code"
        ).fetchall()
    return [dict(r) for r in rows]


def save_base_positions(rows: list[dict]) -> None:
    with _LOCK, closing(_open()) as conn:
        conn.execute("DELETE FROM base_positions")
        conn.executemany(
            "INSERT INTO base_positions (code, stock, cost, quantity) VALUES (?, ?, ?, ?)",
            [
                (str(r["code"]), r.get("stock", ""), float(r.get("cost") or 0),
                 int(r.get("quantity") or 0))
                for r in rows
            ],
        )
        conn.commit()


def _create_account(conn, mode: str, strategy: str, first_date: str,
                    prev_close_map: dict | None = None) -> None:
    settings = {k: conn.execute("SELECT * FROM settings WHERE id=1").fetchone()[k]
                for k in _DEFAULT_SETTINGS}
    initial = float(settings["initial_cash"])
    base = conn.execute("SELECT code, stock, cost, quantity FROM base_positions").fetchall()
    base_market_value = sum(
        int(r["quantity"]) * float(r["cost"] or 0) for r in base
    )
    initial_asset = initial + base_market_value
    conn.execute(
        "INSERT INTO accounts (mode, strategy, initial_cash, initial_asset, cash, "
        "realized_pnl, last_date, updated_at) VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
        (mode, strategy, initial, initial_asset, initial, first_date,
         dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    market_value = 0.0
    for row in base:
        qty = int(row["quantity"])
        if qty <= 0:
            continue
        cost = float(row["cost"] or 0)
        prev = float((prev_close_map or {}).get(row["code"], cost) or cost)
        conn.execute(
            "INSERT INTO positions (mode, strategy, code, stock, quantity, available, "
            "avg_cost, last_price, prev_close, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (mode, strategy, row["code"], row["stock"], qty, qty, cost, cost,
             prev, dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        )
        market_value += qty * cost
    _snapshot_equity(conn, mode, strategy, first_date, initial, market_value)


def create_accounts_for(mode: str, strategies: list[str], trade_date: str,
                        prev_close_map: dict | None = None) -> None:
    with _LOCK, closing(_open()) as conn:
        for strategy in strategies:
            exists = conn.execute(
                "SELECT 1 FROM accounts WHERE mode=? AND strategy=?", (mode, strategy)
            ).fetchone()
            if not exists:
                _create_account(conn, mode, strategy, trade_date, prev_close_map)
        conn.commit()


def list_accounts(mode: str) -> list[dict]:
    with closing(_open()) as conn:
        rows = conn.execute(
            "SELECT mode, strategy, initial_cash, cash, realized_pnl, last_date, updated_at "
            "FROM accounts WHERE mode=? ORDER BY id", (mode,)
        ).fetchall()
    return [dict(r) for r in rows]


def mark_prices(mode: str, price_map: dict, trade_date: str | None = None,
                prev_close_map: dict | None = None) -> None:
    """用最新价刷新持仓；若日期变化，先把昨收滚动为前一交易日最新价。

    同时可用行情「昨收」覆盖持仓昨收，保证今日盈亏与行情软件一致。
    """
    if not price_map and not prev_close_map:
        return
    with _LOCK, closing(_open()) as conn:
        if trade_date:
            accounts = conn.execute(
                "SELECT strategy, last_date FROM accounts WHERE mode=?", (mode,)
            ).fetchall()
            for acc in accounts:
                if trade_date > (acc["last_date"] or ""):
                    conn.execute(
                        "UPDATE positions SET available=quantity, prev_close=last_price "
                        "WHERE mode=? AND strategy=?",
                        (mode, acc["strategy"]),
                    )
                    conn.execute(
                        "UPDATE accounts SET last_date=? WHERE mode=? AND strategy=?",
                        (trade_date, mode, acc["strategy"]),
                    )
        for code, price in (price_map or {}).items():
            if price and price > 0:
                conn.execute(
                    "UPDATE positions SET last_price=? WHERE mode=? AND code=?",
                    (float(price), mode, str(code)),
                )
        for code, prev in (prev_close_map or {}).items():
            if prev and float(prev) > 0:
                conn.execute(
                    "UPDATE positions SET prev_close=? WHERE mode=? AND code=?",
                    (float(prev), mode, str(code)),
                )
        conn.commit()


def get_account(mode: str, strategy: str):
    with closing(_open()) as conn:
        row = conn.execute(
            "SELECT * FROM accounts WHERE mode=? AND strategy=?", (mode, strategy)
        ).fetchone()
    return dict(row) if row else None


def get_positions(mode: str, strategy: str) -> list[dict]:
    with closing(_open()) as conn:
        rows = conn.execute(
            "SELECT code, stock, quantity, available, avg_cost, last_price, prev_close, "
            "stop_loss, take_profit, advice_date, advice_horizon, advice_price "
            "FROM positions WHERE mode=? AND strategy=? ORDER BY code",
            (mode, strategy),
        ).fetchall()
    return [dict(r) for r in rows]


def get_orders(mode: str, strategy: str, limit: int = 200) -> list[dict]:
    with closing(_open()) as conn:
        rows = conn.execute(
            "SELECT strategy, code, stock, action, price, quantity, amount, fee, "
            "realized_pnl, signal_time, trade_date, created_at FROM orders "
            "WHERE mode=? AND strategy=? ORDER BY id DESC LIMIT ?",
            (mode, strategy, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def get_last_order(mode: str, strategy: str, code: str):
    """取某策略某股票最近一笔成交订单（用于反向信号冷却判断）。"""
    with closing(_open()) as conn:
        row = conn.execute(
            "SELECT code, stock, action, price, quantity, signal_time, trade_date, "
            "created_at FROM orders WHERE mode=? AND strategy=? AND code=? "
            "ORDER BY trade_date DESC, signal_time DESC, id DESC LIMIT 1",
            (mode, strategy, str(code)),
        ).fetchone()
    return dict(row) if row else None


def get_equity_history(mode: str, strategy: str) -> list[dict]:
    """账户权益历史（按交易日升序），用于回撤/当日盈亏熔断。"""
    with closing(_open()) as conn:
        rows = conn.execute(
            "SELECT trade_date, total_asset, cash, market_value FROM equity "
            "WHERE mode=? AND strategy=? ORDER BY trade_date ASC, id ASC",
            (mode, strategy),
        ).fetchall()
    return [dict(r) for r in rows]


def get_recent_sell_orders(mode: str, strategy: str, limit: int = 30) -> list[dict]:
    """最近卖出订单（含已实现盈亏，按最新在前），用于连亏冷却判断。"""
    with closing(_open()) as conn:
        rows = conn.execute(
            "SELECT code, stock, action, price, quantity, realized_pnl, signal_time, "
            "trade_date, created_at FROM orders "
            "WHERE mode=? AND strategy=? AND action='卖' "
            "ORDER BY trade_date DESC, signal_time DESC, id DESC LIMIT ?",
            (mode, strategy, int(limit)),
        ).fetchall()
    return [dict(r) for r in rows]


def count_orders(mode: str, strategy: str, trade_date: str | None = None) -> int:
    """某策略账户的成交笔数；指定 trade_date 时只统计该交易日。"""
    with closing(_open()) as conn:
        if trade_date:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM orders "
                "WHERE mode=? AND strategy=? AND trade_date=?",
                (mode, strategy, str(trade_date)),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM orders WHERE mode=? AND strategy=?",
                (mode, strategy),
            ).fetchone()
    return int(row["n"]) if row else 0


def _snapshot_equity(conn, mode: str, strategy: str, trade_date: str,
                     cash: float, market_value: float) -> None:
    total = cash + market_value
    conn.execute(
        "INSERT INTO equity (mode, strategy, trade_date, total_asset, cash, market_value) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(mode, strategy, trade_date) DO UPDATE SET "
        "total_asset=excluded.total_asset, cash=excluded.cash, "
        "market_value=excluded.market_value",
        (mode, strategy, trade_date, total, cash, market_value),
    )


def _position_value(conn, mode: str, strategy: str) -> float:
    row = conn.execute(
        "SELECT COALESCE(SUM(quantity * last_price), 0) AS mv FROM positions "
        "WHERE mode=? AND strategy=?", (mode, strategy),
    ).fetchone()
    return float(row["mv"])


def _fees(settings: dict, action: str, amount: float) -> tuple[float, float, float]:
    commission = max(amount * settings["commission_rate"], settings["min_commission"])
    transfer = amount * settings["transfer_fee_rate"]
    stamp = amount * settings["stamp_tax_rate"] if action == "卖" else 0.0
    return commission, stamp, transfer


def _limit_ratio(code: str, stock: str) -> float:
    """涨跌停幅度：创业板/科创板 20%，北交所 30%，主板 ST 5%，其余 10%。"""
    code = str(code or "")
    if code.startswith(("300", "301", "688", "689")):
        return 0.20
    if code[:1] in ("4", "8") or code.startswith("92"):
        return 0.30
    if "ST" in (stock or "").upper():
        return 0.05
    return 0.10


def _limit_prices(code: str, stock: str, prev_close: float) -> tuple[float, float]:
    """按昨收价推算涨停价/跌停价（四舍五入到分）。"""
    ratio = _limit_ratio(code, stock)
    base = Decimal(str(prev_close))
    up = (base * Decimal(str(1 + ratio))).quantize(Decimal("0.01"), ROUND_HALF_UP)
    down = (base * Decimal(str(1 - ratio))).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return float(up), float(down)


def execute_signals(mode: str, entries: list[dict],
                    price_map: dict | None = None) -> list[dict]:
    """按信号执行模拟买卖（每笔 buy_qty/sell_qty，默认 500 股）。

    entries 需含 strategy/code/stock/action/price/time/date。
    同一 mode+策略+股票+方向+交易日期 只执行一次。
    实时账本遇涨停买单、跌停卖单会跳过（结果含 skip 原因），
    其余成交价钳制在涨跌停价内。
    """
    if not entries:
        return []
    results = []
    settings = get_settings()
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    price_map = price_map or {}
    ordered = sorted(entries, key=lambda e: (str(e.get("date", "")), str(e.get("time", ""))))
    refreshed = set()
    with _LOCK, closing(_open()) as conn:
        for entry in ordered:
            strategy = entry["strategy"]
            code = str(entry.get("code") or "")
            stock = entry.get("stock") or code
            action = entry["action"]
            trade_date = str(entry.get("date") or "")
            if not code or action not in ("买", "卖"):
                continue
            account = conn.execute(
                "SELECT * FROM accounts WHERE mode=? AND strategy=?", (mode, strategy)
            ).fetchone()
            if not account:
                prev_map = {
                    str(e.get("code")): float(e["prev_close"])
                    for e in entries
                    if e.get("code") and e.get("prev_close")
                }
                _create_account(conn, mode, strategy, trade_date, prev_map)
                account = conn.execute(
                    "SELECT * FROM accounts WHERE mode=? AND strategy=?", (mode, strategy)
                ).fetchone()
            # 交易日切换：解锁 T+1 可用数量
            if trade_date > (account["last_date"] or ""):
                conn.execute(
                    "UPDATE positions SET available=quantity, prev_close=last_price "
                    "WHERE mode=? AND strategy=?",
                    (mode, strategy),
                )
                conn.execute(
                    "UPDATE accounts SET last_date=? WHERE mode=? AND strategy=?",
                    (trade_date, mode, strategy),
                )
                account = conn.execute(
                    "SELECT * FROM accounts WHERE mode=? AND strategy=?", (mode, strategy)
                ).fetchone()
            if price_map and strategy not in refreshed:
                for map_code, map_price in price_map.items():
                    if map_price and float(map_price) > 0:
                        conn.execute(
                            "UPDATE positions SET last_price=? "
                            "WHERE mode=? AND strategy=? AND code=?",
                            (float(map_price), mode, strategy, str(map_code)),
                        )
                refreshed.add(strategy)
            duplicate = conn.execute(
                "SELECT 1 FROM orders WHERE mode=? AND strategy=? AND code=? "
                "AND action=? AND trade_date=?",
                (mode, strategy, code, action, trade_date),
            ).fetchone()
            if duplicate:
                results.append({"skip": "重复信号", "strategy": strategy, "code": code})
                continue
            raw_price = price_map.get(code) if mode == MODE_LIVE else None
            raw_price = float(raw_price or entry.get("price") or 0)
            if raw_price <= 0:
                results.append({"skip": "无有效价格", "strategy": strategy, "code": code})
                continue
            # 实时账本：已封涨停无法买入、已封跌停无法卖出，直接跳过；
            # 其余情况成交价钳制在涨跌停价内，避免滑点越过板价。
            limit_up = limit_down = 0.0
            prev_close = float(entry.get("prev_close") or 0)
            if mode == MODE_LIVE and prev_close > 0:
                limit_up, limit_down = _limit_prices(code, stock, prev_close)
                if action == "买" and raw_price >= limit_up - 1e-6:
                    results.append({"skip": "涨停无法买入", "strategy": strategy,
                                    "code": code})
                    continue
                if action == "卖" and raw_price <= limit_down + 1e-6:
                    results.append({"skip": "跌停无法卖出", "strategy": strategy,
                                    "code": code})
                    continue
            slip = float(settings["slippage"])
            if action == "买":
                price = round(raw_price * (1 + slip), 3)
                if limit_up > 0:
                    price = min(price, limit_up)
            else:
                price = round(raw_price * (1 - slip), 3)
                if limit_down > 0:
                    price = max(price, limit_down)
            cash = float(account["cash"])
            pos = conn.execute(
                "SELECT * FROM positions WHERE mode=? AND strategy=? AND code=?",
                (mode, strategy, code),
            ).fetchone()

            realized_delta = 0.0
            if action == "买":
                if entry.get("use_entry_qty"):
                    try:
                        qty = max(int(float(entry.get("quantity") or 0)) // 100 * 100, 0)
                    except Exception:
                        qty = 0
                    if qty < 100:
                        results.append({
                            "skip": "目标仓位不足100股",
                            "strategy": strategy, "code": code,
                        })
                        continue
                else:
                    qty = int(settings["buy_qty"])
                commission = stamp = transfer = 0.0
                amount = 0.0
                while qty >= 100:
                    amount = price * qty
                    commission, stamp, transfer = _fees(settings, "买", amount)
                    if amount + commission + stamp + transfer <= cash + 1e-9:
                        break
                    qty -= 100
                if qty < 100:
                    results.append({"skip": "资金不足", "strategy": strategy, "code": code})
                    continue
                total_fee = commission + stamp + transfer
                cash -= amount + total_fee
                stop_loss_v = entry.get("stop_loss")
                take_profit_v = entry.get("take_profit")
                advice_date_v = entry.get("advice_date")
                advice_horizon_v = entry.get("advice_horizon")
                advice_price_v = (
                    entry.get("advice_price")
                    if entry.get("advice_price") is not None else price
                )
                if pos:
                    new_qty = int(pos["quantity"]) + qty
                    new_cost = (float(pos["avg_cost"]) * int(pos["quantity"])
                                + amount + total_fee) / new_qty
                    conn.execute(
                        "UPDATE positions SET quantity=?, avg_cost=?, last_price=?, "
                        "stop_loss=COALESCE(?, stop_loss), "
                        "take_profit=COALESCE(?, take_profit), "
                        "advice_date=COALESCE(?, advice_date), "
                        "advice_horizon=COALESCE(?, advice_horizon), "
                        "advice_price=COALESCE(?, advice_price), "
                        "updated_at=? WHERE id=?",
                        (new_qty, new_cost, price, stop_loss_v, take_profit_v,
                         advice_date_v, advice_horizon_v, advice_price_v,
                         now, pos["id"]),
                    )
                else:
                    cost = (amount + total_fee) / qty
                    prev_close = float(entry.get("prev_close") or price)
                    conn.execute(
                        "INSERT INTO positions (mode, strategy, code, stock, quantity, "
                        "available, avg_cost, last_price, prev_close, stop_loss, "
                        "take_profit, advice_date, advice_horizon, advice_price, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (mode, strategy, code, stock, qty, cost, price,
                         prev_close, stop_loss_v, take_profit_v, advice_date_v,
                         advice_horizon_v, advice_price_v, now),
                    )
            else:
                if not pos or int(pos["quantity"]) <= 0:
                    results.append({"skip": "无持仓", "strategy": strategy, "code": code})
                    continue
                available = int(pos["available"])
                if entry.get("use_entry_qty"):
                    try:
                        qty = max(int(float(entry.get("quantity") or 0)) // 100 * 100, 0)
                    except Exception:
                        qty = 0
                    qty = min(qty, available)
                elif str(settings.get("sell_mode", "全部可用")) == "全部可用":
                    qty = available
                else:
                    qty = min(int(settings["sell_qty"]), available)
                if qty <= 0:
                    results.append({"skip": "T+1 无可卖数量", "strategy": strategy, "code": code})
                    continue
                amount = price * qty
                commission, stamp, transfer = _fees(settings, "卖", amount)
                total_fee = commission + stamp + transfer
                cash += amount - total_fee
                realized_delta = (price - float(pos["avg_cost"])) * qty - total_fee
                realized = float(account["realized_pnl"]) + realized_delta
                new_qty = max(int(pos["quantity"]) - qty, 0)
                new_available = max(int(pos["available"]) - qty, 0)
                if new_qty <= 0:
                    conn.execute(
                        "UPDATE positions SET quantity=?, available=?, last_price=?, "
                        "stop_loss=NULL, take_profit=NULL, advice_date=NULL, "
                        "advice_horizon=NULL, advice_price=NULL, updated_at=? WHERE id=?",
                        (new_qty, new_available, price, now, pos["id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE positions SET quantity=?, available=?, last_price=?, "
                        "updated_at=? WHERE id=?",
                        (new_qty, new_available, price, now, pos["id"]),
                    )
                conn.execute(
                    "UPDATE accounts SET realized_pnl=? WHERE mode=? AND strategy=?",
                    (realized, mode, strategy),
                )

            conn.execute(
                "INSERT INTO orders (mode, strategy, code, stock, action, price, quantity, "
                "amount, commission, stamp_tax, transfer_fee, fee, realized_pnl, "
                "signal_time, trade_date, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (mode, strategy, code, stock, action, price, qty, amount,
                 commission, stamp, transfer, commission + stamp + transfer,
                 realized_delta if action == "卖" else 0.0,
                 entry.get("time", ""), trade_date, now),
            )
            conn.execute(
                "UPDATE accounts SET cash=?, updated_at=? WHERE mode=? AND strategy=?",
                (cash, now, mode, strategy),
            )
            market_value = _position_value(conn, mode, strategy)
            _snapshot_equity(conn, mode, strategy, trade_date, cash, market_value)
            results.append({
                "strategy": strategy, "code": code, "action": action,
                "price": price, "quantity": qty,
                "realized_pnl": realized_delta if action == "卖" else 0.0,
            })
        conn.commit()
    return results


def after_take_profit(mode: str, strategy: str, code: str) -> None:
    """压力位部分止盈成交后：清除止盈价，并把止损上移到成本价（保本）。"""
    with _LOCK, closing(_open()) as conn:
        row = conn.execute(
            "SELECT id, avg_cost, stop_loss, quantity FROM positions "
            "WHERE mode=? AND strategy=? AND code=?",
            (mode, strategy, str(code)),
        ).fetchone()
        if not row or int(row["quantity"] or 0) <= 0:
            return
        cost = float(row["avg_cost"] or 0)
        cur_stop = row["stop_loss"]
        new_stop = cost if cur_stop is None else max(float(cur_stop), cost)
        conn.execute(
            "UPDATE positions SET stop_loss=?, take_profit=NULL, updated_at=? WHERE id=?",
            (new_stop, dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), row["id"]),
        )
        conn.commit()


def reset_account(mode: str, strategy: str, trade_date: str,
                  prev_close_map: dict | None = None) -> None:
    """恢复初始资金 + 基础持仓（清空该账户成交与权益历史）。"""
    with _LOCK, closing(_open()) as conn:
        for table in ("orders", "equity", "positions", "accounts"):
            if table == "accounts":
                conn.execute("DELETE FROM accounts WHERE mode=? AND strategy=?", (mode, strategy))
            else:
                conn.execute(f"DELETE FROM {table} WHERE mode=? AND strategy=?", (mode, strategy))
        _create_account(conn, mode, strategy, trade_date, prev_close_map)
        conn.commit()


def reset_all_accounts(trade_date: str, prev_close_map: dict | None = None) -> int:
    """复位所有策略账户到初始资金+基础持仓（实时与回放账本）。"""
    with closing(_open()) as conn:
        accounts = conn.execute(
            "SELECT mode, strategy FROM accounts ORDER BY id"
        ).fetchall()
    for acc in accounts:
        reset_account(
            acc["mode"], acc["strategy"], trade_date,
            prev_close_map if acc["mode"] == MODE_LIVE else None,
        )
    return len(accounts)


def clear_account(mode: str, strategy: str) -> None:
    with _LOCK, closing(_open()) as conn:
        for table in ("orders", "equity", "positions", "accounts"):
            conn.execute(f"DELETE FROM {table} WHERE mode=? AND strategy=?", (mode, strategy))
        conn.commit()


def clear_mode(mode: str) -> None:
    with _LOCK, closing(_open()) as conn:
        for table in ("orders", "equity", "positions", "accounts"):
            conn.execute(f"DELETE FROM {table} WHERE mode=?", (mode,))
        conn.commit()
