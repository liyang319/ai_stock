"""交易日志 SQLite 存储：主库 + 盘点归档 + merge 表。"""

import os
import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

MAIN_DB = Path(
    os.environ.get("AI_STOCK_DB", Path(__file__).with_name("ai_stock.db"))
)
INVENTORY_DB = Path(
    os.environ.get(
        "AI_STOCK_INVENTORY_DB", MAIN_DB.parent / "ai_stock_inventory.db"
    )
)
DB_FILE = MAIN_DB  # 兼容旧引用

TABLE_TRADES = "trades"
TABLE_MERGE = "merge"
SOURCE_LIVE = "实时"
SOURCE_REPLAY = "盘点"

_LOCK = threading.Lock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy TEXT NOT NULL,
    stock TEXT NOT NULL,
    action TEXT NOT NULL,
    price REAL NOT NULL,
    quantity INTEGER NOT NULL,
    trade_time TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '实时'
)
"""

_MERGE_SCHEMA = _SCHEMA.replace("trades", "merge")

# 每日全市场总成交额历史（用于计算「较前日」增减量）
_TURNOVER_SCHEMA = """
CREATE TABLE IF NOT EXISTS market_turnover (
    trade_date TEXT PRIMARY KEY,
    total_amount REAL NOT NULL
)
"""

# 每日大盘指标快照（情绪分/涨跌家数/涨跌停/成交额/资金/指数收盘）
_MARKET_SNAPSHOT_SCHEMA = """
CREATE TABLE IF NOT EXISTS market_snapshot (
    trade_date TEXT PRIMARY KEY,
    updated_at TEXT,
    sentiment_score REAL,
    sentiment_label TEXT,
    up INTEGER,
    down INTEGER,
    flat INTEGER,
    total INTEGER,
    market_amount REAL,
    market_amount_delta REAL,
    market_amount_vs_ma5 REAL,
    market_amount_vs_ma20 REAL,
    market_amount_pct20 REAL,
    limit_up INTEGER,
    limit_down INTEGER,
    broken INTEGER,
    broken_rate REAL,
    max_board INTEGER,
    promote_ratio REAL,
    prev_limit_up_avg_chg REAL,
    main_flow_net REAL,
    north_net REAL,
    south_net REAL,
    sh_close REAL,
    sz_close REAL,
    cyb_close REAL,
    hs300_close REAL,
    index_closes_json TEXT
)
"""

# 每日行业板块快照（涨跌幅/净流入/成交额/净占比）
_SECTOR_SNAPSHOT_SCHEMA = """
CREATE TABLE IF NOT EXISTS sector_snapshot (
    trade_date TEXT NOT NULL,
    sector TEXT NOT NULL,
    pct_chg REAL,
    net_inflow REAL,
    amount REAL,
    net_ratio REAL,
    updated_at TEXT,
    PRIMARY KEY (trade_date, sector)
)
"""

_MARKET_SNAPSHOT_COLS = (
    "updated_at", "sentiment_score", "sentiment_label",
    "up", "down", "flat", "total",
    "market_amount", "market_amount_delta",
    "market_amount_vs_ma5", "market_amount_vs_ma20", "market_amount_pct20",
    "limit_up", "limit_down", "broken", "broken_rate",
    "max_board", "promote_ratio", "prev_limit_up_avg_chg",
    "main_flow_net", "north_net", "south_net",
    "sh_close", "sz_close", "cyb_close", "hs300_close",
    "index_closes_json",
)
_MARKET_SNAPSHOT_INT_COLS = {"up", "down", "flat", "total", "limit_up",
                             "limit_down", "broken", "max_board"}


def _num(v):
    try:
        f = float(v)
        return f if f == f else None
    except Exception:
        return None


def _int_or_none(v):
    try:
        f = float(v)
        return int(f) if f == f else None
    except Exception:
        return None

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_trades_date_time ON trades(trade_date, trade_time)",
    "CREATE INDEX IF NOT EXISTS idx_trades_strategy ON trades(strategy)",
)


def _open(path: Path):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA busy_timeout=3000")
    conn.execute(_SCHEMA)
    conn.execute(_TURNOVER_SCHEMA)
    conn.execute(_MARKET_SNAPSHOT_SCHEMA)
    conn.execute(_SECTOR_SNAPSHOT_SCHEMA)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sector_snapshot_date "
        "ON sector_snapshot(trade_date, sector)"
    )
    cols = [row[1] for row in conn.execute("PRAGMA table_info(trades)")]
    if "source" not in cols:
        conn.execute("ALTER TABLE trades ADD COLUMN source TEXT DEFAULT '实时'")
    conn.execute("UPDATE trades SET source='实时' WHERE source IS NULL OR source=''")
    for stmt in _INDEXES:
        conn.execute(stmt)
    return conn


def save_market_turnover(trade_date: str, total_amount: float) -> None:
    """记录某交易日全市场总成交额（同日多次调用取最新值）。"""
    if not trade_date or not total_amount or total_amount <= 0:
        return
    with _LOCK, closing(_open(MAIN_DB)) as conn:
        conn.execute(
            "INSERT INTO market_turnover (trade_date, total_amount) VALUES (?, ?) "
            "ON CONFLICT(trade_date) DO UPDATE SET total_amount=excluded.total_amount",
            (str(trade_date), float(total_amount)),
        )
        conn.commit()


def get_prev_market_turnover(trade_date: str) -> float | None:
    """取早于指定日期、最近一个记录日的总成交额；无则返回 None。"""
    with closing(_open(MAIN_DB)) as conn:
        row = conn.execute(
            "SELECT total_amount FROM market_turnover WHERE trade_date < ? "
            "ORDER BY trade_date DESC LIMIT 1",
            (str(trade_date),),
        ).fetchone()
    return float(row[0]) if row else None


def get_recent_market_turnover(trade_date: str, limit: int = 20) -> list[float]:
    """取早于指定日期、最近的若干个记录日总成交额（新 -> 旧）。"""
    with closing(_open(MAIN_DB)) as conn:
        rows = conn.execute(
            "SELECT total_amount FROM market_turnover WHERE trade_date < ? "
            "ORDER BY trade_date DESC LIMIT ?",
            (str(trade_date), int(limit)),
        ).fetchall()
    return [float(r[0]) for r in rows]


def save_market_snapshot(trade_date: str, market: dict,
                         sectors: list[dict] | None = None) -> None:
    """保存/更新某交易日大盘指标快照，并可选保存当日行业板块快照。"""
    if not trade_date:
        return
    market = market or {}
    vals = []
    for col in _MARKET_SNAPSHOT_COLS:
        raw = market.get(col)
        if col == "sentiment_label":
            vals.append(None if raw is None else str(raw))
        elif col == "index_closes_json":
            if isinstance(raw, (dict, list)):
                vals.append(json.dumps(raw, ensure_ascii=False))
            else:
                vals.append(None if raw is None else str(raw))
        elif col == "updated_at":
            vals.append(None if raw is None else str(raw))
        elif col in _MARKET_SNAPSHOT_INT_COLS:
            vals.append(_int_or_none(raw))
        else:
            vals.append(_num(raw))
    cols = ("trade_date",) + _MARKET_SNAPSHOT_COLS
    placeholders = ",".join("?" for _ in cols)
    updates = ",".join(f"{c}=excluded.{c}" for c in _MARKET_SNAPSHOT_COLS)
    with _LOCK, closing(_open(MAIN_DB)) as conn:
        conn.execute(
            f"INSERT INTO market_snapshot ({','.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT(trade_date) DO UPDATE SET {updates}",
            [str(trade_date)] + vals,
        )
        if sectors is not None:
            conn.execute(
                "DELETE FROM sector_snapshot WHERE trade_date=?",
                (str(trade_date),),
            )
            rows = []
            for s in sectors:
                name = str(s.get("sector") or s.get("板块") or "").strip()
                if not name:
                    continue
                rows.append((
                    str(trade_date), name,
                    _num(s.get("pct_chg", s.get("涨跌幅"))),
                    _num(s.get("net_inflow", s.get("净流入"))),
                    _num(s.get("amount", s.get("成交额"))),
                    _num(s.get("net_ratio", s.get("净占比"))),
                    market.get("updated_at"),
                ))
            if rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO sector_snapshot "
                    "(trade_date, sector, pct_chg, net_inflow, amount, net_ratio, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
        conn.commit()


def get_market_snapshots(limit: int = 120) -> list[dict]:
    """取最近的每日大盘快照，按交易日升序（旧 -> 新）。"""
    with closing(_open(MAIN_DB)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM market_snapshot ORDER BY trade_date DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


def get_latest_sector_snapshots(trade_date: str | None = None) -> list[dict]:
    """取指定交易日（默认最新快照日）的行业板块快照。"""
    with closing(_open(MAIN_DB)) as conn:
        conn.row_factory = sqlite3.Row
        if not trade_date:
            row = conn.execute(
                "SELECT MAX(trade_date) AS d FROM sector_snapshot"
            ).fetchone()
            trade_date = row["d"] if row and row["d"] else None
        if not trade_date:
            return []
        rows = conn.execute(
            "SELECT * FROM sector_snapshot WHERE trade_date=? "
            "ORDER BY net_inflow DESC",
            (str(trade_date),),
        ).fetchall()
    return [dict(r) for r in rows]


def get_sector_streak(sector: str) -> dict:
    """某行业板块连续净流入天数（从最近快照日向前连续 net_inflow>0）。"""
    if not sector:
        return {"days": 0, "latest_date": "", "latest_net": None}
    with closing(_open(MAIN_DB)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT trade_date, net_inflow FROM sector_snapshot "
            "WHERE sector=? ORDER BY trade_date DESC LIMIT 60",
            (str(sector),),
        ).fetchall()
    if not rows:
        return {"days": 0, "latest_date": "", "latest_net": None}
    latest_date = str(rows[0]["trade_date"] or "")
    latest_net = _num(rows[0]["net_inflow"])
    days = 0
    for r in rows:
        net = _num(r["net_inflow"])
        if net is not None and net > 0:
            days += 1
        else:
            break
    return {"days": days, "latest_date": latest_date, "latest_net": latest_net}


def ensure_database(path: Path | None = None) -> None:
    target = path or MAIN_DB
    with _LOCK, closing(_open(target)) as conn:
        conn.commit()


def append_trade_logs(entries: list[dict], dedupe: bool = False,
                      path: Path | None = None) -> int:
    """批量写入 trades；dedupe 时按「策略+股票+买卖+交易日期」跳过。"""
    if not entries:
        return 0
    target = path or MAIN_DB
    rows = [
        (
            entry["strategy"], entry["stock"], entry["action"],
            float(entry["price"]), int(entry["quantity"]),
            entry["time"], entry["date"],
            entry.get("source", SOURCE_LIVE),
        )
        for entry in entries
    ]
    with _LOCK, closing(_open(target)) as conn:
        if dedupe:
            dates = sorted({row[6] for row in rows})
            placeholders = ",".join("?" for _ in dates)
            existing = set(conn.execute(
                "SELECT strategy, stock, action, trade_date FROM trades "
                f"WHERE trade_date IN ({placeholders})",
                dates,
            ).fetchall())
            rows = [r for r in rows if (r[0], r[1], r[2], r[6]) not in existing]
        if rows:
            conn.executemany(
                "INSERT INTO trades "
                "(strategy, stock, action, price, quantity, trade_time, trade_date, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
        return len(rows)


def read_trades(path: Path | None = None) -> list[dict]:
    target = path or MAIN_DB
    if not target.exists():
        return []
    with closing(_open(target)) as conn:
        rows = conn.execute(
            "SELECT strategy, stock, action, price, quantity, trade_time, "
            "trade_date, source FROM trades ORDER BY trade_date, trade_time, id"
        ).fetchall()
    return [
        {
            "strategy": r[0], "stock": r[1], "action": r[2], "price": r[3],
            "quantity": r[4], "time": r[5], "date": r[6],
            "source": r[7] or SOURCE_LIVE,
        }
        for r in rows
    ]


def rebuild_merge(main_path: Path | None = None,
                  inventory_path: Path | None = None) -> int:
    """重建 merge 表：实时优先去重合并实时 + 盘点全部数据。"""
    main = main_path or MAIN_DB
    inventory = inventory_path or INVENTORY_DB
    merged = {}
    for row in read_trades(inventory):
        merged[(row["strategy"], row["stock"], row["action"], row["date"])] = row
    for row in read_trades(main):
        merged[(row["strategy"], row["stock"], row["action"], row["date"])] = row
    rows = sorted(merged.values(), key=lambda r: (r["date"], r["time"], r["strategy"]))
    with _LOCK, closing(_open(main)) as conn:
        conn.execute(f"DROP TABLE IF EXISTS {TABLE_MERGE}")
        conn.execute(_MERGE_SCHEMA)
        conn.executemany(
            "INSERT INTO merge "
            "(strategy, stock, action, price, quantity, trade_time, trade_date, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (r["strategy"], r["stock"], r["action"], float(r["price"]),
                 int(r["quantity"]), r["time"], r["date"],
                 r.get("source", SOURCE_LIVE))
                for r in rows
            ],
        )
        conn.commit()
    return len(rows)


def drop_merge(path: Path | None = None) -> None:
    target = path or MAIN_DB
    with _LOCK, closing(_open(target)) as conn:
        conn.execute(f"DROP TABLE IF EXISTS {TABLE_MERGE}")
        conn.commit()


def clear_data(path: Path | None = None) -> None:
    """清空 trades 表与 merge 表（保留结构）。"""
    target = path or MAIN_DB
    with _LOCK, closing(_open(target)) as conn:
        conn.execute("DELETE FROM trades")
        conn.execute(f"DROP TABLE IF EXISTS {TABLE_MERGE}")
        conn.commit()
