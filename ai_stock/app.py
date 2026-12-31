"""股票行情助手：大盘指数 + 自选看板（K线/分时，点击放大，持久化）。

运行方式：
    streamlit run app.py

数据来源：AKShare（新浪财经接口，避免东方财富限流）。
"""

import datetime as dt
import hashlib
import html
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path

import akshare as ak
import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots
from pypinyin import Style, lazy_pinyin
from streamlit_sortables import sort_items

import db_log
import excel_log
import news_context
import paper_db
import storage_backup
import strategies
import strategy_ai
import strategy_bollinger
import strategy_dual_ma
import strategy_grid
import strategy_macd
import strategy_mean_reversion
import strategy_momentum
import strategy_multifactor
import strategy_pairs
import strategy_pv_divergence
import strategy_rsi
import strategy_trend
import strategy_turtle

# 定时 fragment 在整页重跑后会被新实例替换，旧定时器偶尔触发会产生一条无影响的
# INFO 日志（"does not exist anymore ..."）。降为 WARNING，避免刷屏。
logging.getLogger("streamlit.runtime.app_session").setLevel(logging.WARNING)

st.set_page_config(page_title="老李股票行情助手", page_icon="📈", layout="wide")

UP_COLOR = "#e5333c"      # 中国习惯：红涨
DOWN_COLOR = "#1aa260"    # 绿跌
FLAT_COLOR = "#666666"
FLAT_BAR_COLOR = "#9e9e9e"   # 涨跌条中的平盘段，加深的灰色

INDEXES = [
    ("000001", "上证指数"),
    ("399001", "深证成指"),
    ("399006", "创业板指"),
    ("000300", "沪深300"),
    ("000688", "科创50"),
]

QUANT_STRATEGIES = strategies.STRATEGY_NAMES
SIGNAL_QUANTITY = 1000

# 已实现的策略：名称 -> 信号函数；勾选后按此注册表计算
STRATEGY_RUNNERS = {
    "双均线交叉": strategy_dual_ma.dual_ma_signal,
    "MACD 金叉死叉": strategy_macd.macd_signal,
    "RSI 超买超卖": strategy_rsi.rsi_signal,
    "布林带突破": strategy_bollinger.bollinger_signal,
    "动量轮动": strategy_momentum.momentum_signal,
    "均值回归": strategy_mean_reversion.mean_reversion_signal,
    "网格交易": strategy_grid.grid_signal,
    "海龟交易法则": strategy_turtle.turtle_signal,
    "量价背离": strategy_pv_divergence.pv_divergence_signal,
    "多因子选股": strategy_multifactor.multifactor_signal,
    "趋势跟踪": strategy_trend.trend_signal,
    "配对交易": strategy_pairs.pairs_signal,
    "AI建议": strategy_ai.ai_signal,
}

AI_STRATEGY_NAME = "AI建议"

# (外盘代码, 名称关键字, 显示名称)
COMMODITIES = [
    ("GC", "黄金", "黄金"),
    ("SI", "白银", "白银"),
    ("CL", "原油", "原油"),
    ("NG", "天然气", "天然气"),
    ("HG", "铜", "铜"),
]

# (接口类型, AKShare 代码, 显示代码, 显示名称)
GLOBAL_INDEXES = [
    ("us", ".DJI", "DJI", "道琼斯"),
    ("us", ".IXIC", "IXIC", "纳斯达克"),
    ("us", ".INX", "SPX", "标普500"),
    ("us", ".NDX", "NDX", "纳斯达克100"),
    ("us", ".NDXT", "NDXT", "纳斯达克100科技"),
    ("us", ".SOX", "SOX", "费城半导体"),
    ("sina", "日经225指数", "N225", "日经225"),
    ("sina", "首尔综合指数", "KOSPI", "韩国综合"),
    ("sina", "中国台湾加权指数", "TWII", "台湾加权"),
]

# 港股主要指数（新浪代码 -> 显示名称）
HK_INDEXES = [
    ("HSI", "恒生指数"),
    ("HSTECH", "恒生科技"),
    ("HSCEI", "恒生国企"),
]

# 科技主要板块（同花顺行业板块名称，用于科技专区展示）
TECH_SECTORS = [
    "软件开发", "半导体", "通信设备", "计算机设备", "IT服务",
    "消费电子", "光学光电子", "元件", "其他电子", "电子化学品",
    "通信服务", "自动化设备", "游戏", "文化传媒",
]

PERIODS = {"日K": "daily", "周K": "weekly", "月K": "monthly"}
RANGES = {"3个月": 90, "6个月": 180, "1年": 365, "3年": 1095, "全部": None}
REFRESH_OPTIONS = {"关闭": 0, "15秒": 15, "30秒": 30, "60秒": 60}

MA_PERIODS = (5, 10, 20, 30)
# 通达信/同花顺习惯：5日白、10日黄、20日紫、30日绿（白底上 5日 用灰色替代）
MA_COLORS = {5: "#9e9e9e", 10: "#e6a700", 20: "#d000d0", 30: "#00a651"}
# 成交量均量线（MAVOL）
VOL_MA_PERIODS = (5, 10, 20)
VOL_MA_COLORS = {5: "#f97316", 10: "#3b82f6", 20: "#a855f7"}
PERIOD_UNITS = {"日K": "日", "周K": "周", "月K": "月"}

LOG_COLORS = {"info": "#111111", "debug": "#1e3a8a", "trade": "#111111"}
LOG_MAX_ENTRIES = 100
SOURCE_LIVE = excel_log.SOURCE_LIVE
SOURCE_REPLAY = excel_log.SOURCE_REPLAY
BTN_WIDTH = 170
STORE_BUTTON_CSS = (
    "<style>"
    ".st-key-merge_temp_btn button{background-color:#dbeafe;color:#1e3a8a;border:1px solid #93c5fd;}"
    ".st-key-merge_all_btn button{background-color:#dcfce7;color:#166534;border:1px solid #86efac;}"
    ".st-key-backup_data_btn button{background-color:#fef9c3;color:#854d0e;border:1px solid #fde047;}"
    ".st-key-clear_rt_btn button{background-color:#ffedd5;color:#9a3412;border:1px solid #fdba74;}"
    ".st-key-clear_inv_btn button{background-color:#fee2e2;color:#991b1b;border:1px solid #fca5a5;}"
    ".st-key-clear_all_btn button{background-color:#ede9fe;color:#5b21b6;border:1px solid #c4b5fd;}"
    ".st-key-merge_temp_btn button:hover{background-color:#bfdbfe;}"
    ".st-key-merge_all_btn button:hover{background-color:#bbf7d0;}"
    ".st-key-backup_data_btn button:hover{background-color:#fef08a;}"
    ".st-key-clear_rt_btn button:hover{background-color:#fed7aa;}"
    ".st-key-clear_inv_btn button:hover{background-color:#fecaca;}"
    ".st-key-clear_all_btn button:hover{background-color:#ddd6fe;}"
    "</style>"
)

WATCHLIST_FILE = Path(
    os.environ.get("WATCHLIST_FILE", Path(__file__).with_name("watchlist.json"))
)
AI_CONFIG_FILE = Path(
    os.environ.get("AI_CONFIG_FILE", Path(__file__).with_name("ai_config.json"))
)
AI_JOB_FILE = Path(
    os.environ.get("AI_JOB_FILE", Path(__file__).with_name("ai_job.json"))
)
AI_HISTORY_FILE = Path(
    os.environ.get(
        "AI_SIGNALS_HISTORY_FILE", Path(__file__).with_name("ai_signals_history.jsonl")
    )
)
AI_PROMPT_VERSION = "v5-structured-risk"
AI_REVIEW_PROMPT_VERSION = "risk-v1"
AI_MODEL_NAME = "deepseek-chat"
AI_RISK_EVENTS_FILE = Path(
    os.environ.get(
        "AI_RISK_EVENTS_FILE", Path(__file__).with_name("ai_risk_events.jsonl")
    )
)
AI_USAGE_LOG_FILE = Path(
    os.environ.get(
        "AI_USAGE_LOG_FILE", Path(__file__).with_name("ai_usage_log.jsonl")
    )
)


def normalize_code(raw: str) -> str:
    m = re.search(r"\d{6}", str(raw))
    return m.group(0) if m else ""


def with_prefix(code: str) -> str:
    if code.startswith(("6", "9")):
        return "sh" + code
    if code.startswith(("0", "2", "3")):
        return "sz" + code
    return "bj" + code


def to_float(value):
    try:
        if value is None or pd.isna(value):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def color_of(value) -> str:
    if value is None:
        return FLAT_COLOR
    return UP_COLOR if value > 0 else DOWN_COLOR if value < 0 else FLAT_COLOR


def contrast_text_color(hex_color: str) -> str:
    rgb = hex_color.lstrip("#")
    try:
        r, g, b = int(rgb[0:2], 16), int(rgb[2:4], 16), int(rgb[4:6], 16)
    except (ValueError, IndexError):
        return "#111111"
    luminance = 0.299 * r + 0.587 * g + 0.114 * b
    return "#ffffff" if luminance < 150 else "#111111"


def is_trading_time(now: dt.datetime | None = None) -> bool:
    """A 股交易时段（工作日 09:30-11:30、13:00-15:00）。"""
    now = now or dt.datetime.now()
    if not _is_trade_day(now.date()):
        return False
    clock = now.time()
    return (
        (dt.time(9, 30) <= clock <= dt.time(11, 30))
        or (dt.time(13, 0) <= clock <= dt.time(15, 0))
    )


def parse_cn_amount(value):
    """解析「1.15亿」「9945.84万」「-3094.94万」这类中文金额为元。"""
    text = str(value).strip()
    if text in ("", "--", "nan", "None"):
        return None
    mult = 1.0
    if text.endswith("亿"):
        mult, text = 1e8, text[:-1]
    elif text.endswith("万"):
        mult, text = 1e4, text[:-1]
    try:
        return float(text) * mult
    except ValueError:
        return None


def fmt_amount(value, signed: bool = False) -> str:
    if value is None:
        return "--"
    prefix = "-" if value < 0 else ("+" if signed and value > 0 else "")
    amount = abs(value)
    if amount >= 1e8:
        body = f"{amount / 1e8:.2f}亿"
    elif amount >= 1e4:
        body = f"{amount / 1e4:.0f}万"
    else:
        body = f"{amount:.0f}"
    return prefix + body


def fmt_market_cap(value_yi) -> str:
    """总市值格式化：输入亿元，输出「X.XX万亿 / XXXX亿」。"""
    if value_yi is None or value_yi <= 0:
        return "--"
    if value_yi >= 1e4:
        return f"{value_yi / 1e4:.2f}万亿"
    return f"{value_yi:.0f}亿"


def _call_with_timeout(fn, timeout: float, default=None, ctx=None,
                       source: str | None = None):
    """在带超时的守护子线程中执行 fn；超时或异常返回 default。

    用于防止某些网络/第三方接口无超时导致后台任务永久卡住；
    可选 source 记录该数据源的成功/失败/超时次数。
    """
    result = {"done": False, "value": default, "error": False, "err": ""}

    def target():
        if ctx is not None:
            try:
                from streamlit.runtime.scriptrunner import add_script_run_ctx
                add_script_run_ctx(ctx=ctx)
            except Exception:
                pass
        try:
            result["value"] = fn()
        except Exception as exc:
            result["value"] = default
            result["error"] = True
            result["err"] = str(exc)[:120]
        result["done"] = True

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout)
    if source:
        try:
            if not result["done"]:
                news_context.record_source_stat(source, "timeout")
            elif result["error"]:
                news_context.record_source_stat(source, "fail", result.get("err", ""))
            else:
                news_context.record_source_stat(source, "ok")
        except Exception:
            pass
    return result["value"] if result["done"] else default


@st.cache_data(ttl=86400, show_spinner=False)
def _trade_calendar_dates() -> list:
    """A股交易日历（sina），失败时按工作日兜底。"""
    try:
        df = _call_with_timeout(
            lambda: ak.tool_trade_date_hist_sina(), 15, None,
            source="trade_calendar",
        )
        if df is not None and not df.empty:
            col = "trade_date" if "trade_date" in df.columns else df.columns[0]
            vals = pd.to_datetime(df[col], errors="coerce").dropna().dt.strftime("%Y-%m-%d").tolist()
            if vals:
                return vals
    except Exception:
        pass
    today = dt.date.today()
    start = today - dt.timedelta(days=3 * 365)
    end = today + dt.timedelta(days=365)
    return [d.strftime("%Y-%m-%d") for d in pd.bdate_range(start, end)]


@st.cache_data(ttl=86400, show_spinner=False)
def _trade_calendar_set() -> set:
    return set(_trade_calendar_dates())


def _to_date(value):
    if value is None:
        return dt.date.today()
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return dt.datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except Exception:
        return dt.date.today()


def _is_trade_day(day=None) -> bool:
    d = _to_date(day)
    return d.strftime("%Y-%m-%d") in _trade_calendar_set()


def _trade_days_between(start_day, end_day=None) -> int:
    """start_day 之后到 end_day（含）之间的交易日数量；用于持有周期/到期止损。"""
    start_s = _to_date(start_day).strftime("%Y-%m-%d")
    end_s = _to_date(end_day).strftime("%Y-%m-%d")
    if end_s <= start_s:
        return 0
    cal = _trade_calendar_dates()
    return sum(1 for d in cal if start_s < d <= end_s)


def _prev_trade_day(day=None) -> str:
    d = _to_date(day)
    ds = d.strftime("%Y-%m-%d")
    cal = _trade_calendar_dates()
    prev = [x for x in cal if x < ds]
    return prev[-1] if prev else ds


def name_initials(name: str) -> str:
    py = "".join(lazy_pinyin(str(name), style=Style.FIRST_LETTER)).lower()
    return re.sub(r"[^a-z0-9]", "", py)


# ---------------------------------------------------------------- 自选持久化

def load_watchlist() -> list[str]:
    try:
        data = json.loads(WATCHLIST_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []
    codes = []
    for raw in data:
        code = normalize_code(raw)
        if code and code not in codes:
            codes.append(code)
    return codes


def save_watchlist(codes: list[str]) -> None:
    try:
        WATCHLIST_FILE.write_text(
            json.dumps(codes, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception as exc:
        st.warning(f"自选列表保存失败：{exc}")


def load_ai_config() -> dict:
    try:
        data = json.loads(AI_CONFIG_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_ai_config(values: dict) -> None:
    cfg = load_ai_config()
    cfg.update(values)
    AI_CONFIG_FILE.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )


_KEYRING_SERVICE = "ai_stock_assistant"
_KEYRING_USER = "deepseek_api_key"


def _keyring_get_secret() -> str:
    try:
        import keyring
        return str(keyring.get_password(_KEYRING_SERVICE, _KEYRING_USER) or "")
    except Exception:
        return ""


def _keyring_set_secret(key: str) -> bool:
    try:
        import keyring
        if key:
            keyring.set_password(_KEYRING_SERVICE, _KEYRING_USER, key)
        else:
            try:
                keyring.delete_password(_KEYRING_SERVICE, _KEYRING_USER)
            except Exception:
                pass
        return True
    except Exception:
        return False


def _get_stored_deepseek_key() -> tuple[str, str]:
    """读取 DeepSeek API Key：环境变量 > 系统钥匙串(keyring) > ai_config.json。"""
    env_key = str(os.environ.get("DEEPSEEK_API_KEY", "") or "").strip()
    if env_key:
        return env_key, "环境变量 DEEPSEEK_API_KEY"
    kr_key = _keyring_get_secret().strip()
    if kr_key:
        return kr_key, "系统钥匙串"
    cfg_key = str(load_ai_config().get("deepseek_api_key", "") or "").strip()
    if cfg_key:
        return cfg_key, "ai_config.json"
    return "", ""


def add_log(message: str, level: str = "info", color: str | None = None,
            when: str | None = None) -> None:
    """记录系统日志。量化信号可直接调用；when 指定时间戳（默认当前时钟）。"""
    logs = st.session_state.setdefault("system_logs", [])
    entry = {
        "time": when or dt.datetime.now().strftime("%H:%M:%S"),
        "level": level,
        "message": message,
    }
    if color:
        entry["color"] = color
    logs.append(entry)
    del logs[:-LOG_MAX_ENTRIES]


def _backfill_today_trade_logs() -> None:
    """把当天已落盘的交易记录回填进系统日志，沿用原始交易时间。

    合并盘点归档与实时库（实时优先、同键去重），仅取当天记录，使系统日志
    与「交易数据」一致；并记录去重键，避免实时重识别时重复打印。
    """
    today = dt.date.today().strftime("%Y-%m-%d")
    try:
        inventory = db_log.read_trades(db_log.INVENTORY_DB)
    except Exception:
        inventory = []
    try:
        realtime = db_log.read_trades(db_log.MAIN_DB)
    except Exception:
        realtime = []
    merged: dict[tuple, dict] = {}
    for row in inventory:
        if str(row.get("date")) == today:
            key = (row["strategy"], row["stock"], row["action"], row["date"])
            merged[key] = row
    for row in realtime:  # 实时优先覆盖盘点
        if str(row.get("date")) == today:
            key = (row["strategy"], row["stock"], row["action"], row["date"])
            merged[key] = row
    # 模拟盘真实成交覆盖信号：成交价/数量/时间以实时账本订单为准
    try:
        live_accounts = paper_db.list_accounts(paper_db.MODE_LIVE)
    except Exception:
        live_accounts = []
    for acc in live_accounts:
        try:
            orders = paper_db.get_orders(paper_db.MODE_LIVE, acc["strategy"], 10000)
        except Exception:
            continue
        for o in orders:
            if str(o.get("trade_date")) != today:
                continue
            stock = o.get("stock") or o.get("code")
            merged[(o["strategy"], stock, o["action"], o["trade_date"])] = {
                "strategy": o["strategy"], "stock": stock, "action": o["action"],
                "price": o["price"], "quantity": o["quantity"],
                "time": o.get("signal_time") or "", "date": o["trade_date"],
                "source": SOURCE_LIVE,
            }
    logged_keys: set = set()
    for row in sorted(merged.values(), key=lambda r: (str(r["date"]), str(r["time"]))):
        price = to_float(row.get("price"))
        price_txt = f"{price:.2f}" if price is not None else "--"
        source = row.get("source", SOURCE_LIVE)
        add_log(
            strategies.format_signal_log(
                row["strategy"], row["stock"], row["action"], price_txt,
                int(row.get("quantity") or 0), row["time"], row["date"], source,
            ),
            level="trade",
            color=strategies.STRATEGY_COLORS.get(row["strategy"]),
            when=str(row["time"]),
        )
        logged_keys.add(
            (row["strategy"], row["stock"], row["action"], str(row["date"]), source)
        )
    st.session_state["logged_trade_keys"] = logged_keys


def add_to_watchlist(code: str) -> None:
    if code not in st.session_state.watchlist:
        st.session_state.watchlist.append(code)
        save_watchlist(st.session_state.watchlist)
        add_log(f"添加自选 {code}", "info")


def remove_from_watchlist(code: str) -> None:
    st.session_state.watchlist = [
        c for c in st.session_state.watchlist if c != code
    ]
    save_watchlist(st.session_state.watchlist)
    add_log(f"移除自选 {code}", "info")


# ---------------------------------------------------------------- 数据接口

@st.cache_data(ttl=10, show_spinner=False)
def get_index_spot() -> pd.DataFrame:
    """大盘指数实时行情，优先新浪，失败则回退东方财富。"""
    try:
        df = ak.stock_zh_index_spot_sina().copy()
        df["代码"] = df["代码"].map(normalize_code)
    except Exception:
        frames = []
        for series in ("上证系列指数", "深证系列指数", "中证系列指数"):
            try:
                frames.append(ak.stock_zh_index_spot_em(symbol=series))
            except Exception:
                continue
        if not frames:
            raise
        df = pd.concat(frames, ignore_index=True)
        df["代码"] = df["代码"].astype(str).map(normalize_code)

    for col in ("最新价", "涨跌额", "涨跌幅", "成交量", "成交额"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


@st.cache_data(ttl=60, show_spinner=False)
def get_a_spot() -> pd.DataFrame:
    """沪深京 A 股实时快照（含名称、最新价、昨收、涨跌幅）。"""
    df = ak.stock_zh_a_spot().copy()
    df["代码"] = df["代码"].astype(str).map(normalize_code)
    for col in ("最新价", "涨跌额", "涨跌幅", "昨收", "今开", "最高", "最低"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


@st.cache_data(ttl=180, show_spinner=False)
def get_fund_flow() -> pd.DataFrame:
    """同花顺个股资金流（即时）：换手率、流入/流出/净额，单位统一为元。"""
    df = ak.stock_fund_flow_individual(symbol="即时").copy()
    df = df.rename(columns={"股票代码": "代码"})
    df["代码"] = df["代码"].astype(str).str.zfill(6).map(normalize_code)
    df["换手率"] = pd.to_numeric(
        df["换手率"].astype(str).str.rstrip("%"), errors="coerce"
    )
    df["涨跌幅"] = pd.to_numeric(
        df["涨跌幅"].astype(str).str.rstrip("%"), errors="coerce"
    )
    for col in ("流入资金", "流出资金", "净额", "成交额"):
        df[col] = df[col].map(parse_cn_amount)
    return df[["代码", "换手率", "涨跌幅", "流入资金", "流出资金", "净额", "成交额"]]


@st.cache_data(ttl=120, show_spinner=False)
def get_tencent_metrics() -> tuple[dict, dict, dict]:
    """腾讯行情：总市值（亿元）、主力净流入（元）与估值（PE/PB），按 6 位代码索引。

    字段：zsz=总市值(亿元)，zljlr=主力净流入(万元)=zllr(主力流入)-zllc(主力流出)，
    pe_ttm=市盈率TTM，pn=市净率。
    """
    try:
        df = ak.stock_zh_a_spot_tx()
    except Exception:
        return {}, {}, {}
    caps, mains, vals = {}, {}, {}
    n = len(df)
    zszs = (
        pd.to_numeric(df["zsz"], errors="coerce").tolist()
        if "zsz" in df.columns else [None] * n
    )
    mains_raw = (
        pd.to_numeric(df["zljlr"], errors="coerce").tolist()
        if "zljlr" in df.columns else [None] * n
    )
    pes = (
        pd.to_numeric(df["pe_ttm"], errors="coerce").tolist()
        if "pe_ttm" in df.columns else [None] * n
    )
    pbs = (
        pd.to_numeric(df["pn"], errors="coerce").tolist()
        if "pn" in df.columns else [None] * n
    )
    for code, cap, mnet, pe, pb in zip(
        df["code"].astype(str), zszs, mains_raw, pes, pbs
    ):
        m = re.search(r"\d{6}", code)
        if not m:
            continue
        c = m.group(0)
        if pd.notna(cap) and cap > 0:
            caps[c] = float(cap)
        if pd.notna(mnet):
            mains[c] = float(mnet) * 1e4  # 万元 -> 元
        pe_v = float(pe) if pd.notna(pe) else None
        pb_v = float(pb) if pd.notna(pb) else None
        if pe_v is not None or pb_v is not None:
            vals[c] = {"pe": pe_v, "pb": pb_v}
    return caps, mains, vals


@st.cache_data(ttl=180, show_spinner=False)
def get_hsgt_summary() -> pd.DataFrame:
    """沪深港通资金流汇总（东财 datacenter）：南北向净买额与涨跌家数。"""
    df = ak.stock_hsgt_fund_flow_summary_em().copy()
    for col in ("成交净买额", "资金净流入", "上涨数", "持平数", "下跌数", "指数涨跌幅"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def collect_main_fund_tiers():
    """东方财富大盘分级资金流（主力/超大单/大单/中单/小单），限流时静默降级。"""
    try:
        last_fail = float(st.session_state.get("em_flow_fail_ts", 0.0) or 0.0)
    except Exception:
        last_fail = 0.0
    if time.time() - last_fail < 600:
        return None
    try:
        df = ak.stock_market_fund_flow()
        last = df.iloc[-1]
        mapping = {
            "主力净流入-净额": "主力",
            "超大单净流入-净额": "超大单",
            "大单净流入-净额": "大单",
            "中单净流入-净额": "中单",
            "小单净流入-净额": "小单",
        }
        tiers = {label: float(last[col]) for col, label in mapping.items() if col in df.columns}
        return tiers or None
    except Exception:
        try:
            st.session_state["em_flow_fail_ts"] = time.time()
        except Exception:
            pass
        return None


@st.cache_data(ttl=60, show_spinner=False)
def get_global_index_spot() -> pd.DataFrame:
    """美股/日韩台主要指数，按最新两根日线计算涨跌。"""
    rows = []
    for kind, symbol, code, label in GLOBAL_INDEXES:
        try:
            if kind == "us":
                df = ak.index_us_stock_sina(symbol=symbol)
            else:
                df = ak.index_global_hist_sina(symbol=symbol)
            if df is None or len(df) < 2:
                continue
            close = float(df["close"].iloc[-1])
            prev_close = float(df["close"].iloc[-2])
            change = close - prev_close
            pct = change / prev_close * 100 if prev_close else float("nan")
            rows.append({
                "代码": code, "名称": label,
                "最新价": close, "涨跌额": change, "涨跌幅": pct,
            })
        except Exception:
            continue
    return pd.DataFrame(rows)


@st.cache_data(ttl=60, show_spinner=False)
def get_commodity_spot() -> pd.DataFrame:
    """COMEX/NYMEX 主要物资实时行情（黄金、白银、原油、天然气、铜）。"""
    df = ak.futures_foreign_commodity_realtime(
        symbol=[symbol for symbol, _, _ in COMMODITIES]
    )
    if df is None or df.empty:
        return pd.DataFrame()
    for col in ("最新价", "涨跌额", "涨跌幅"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    rows = []
    for symbol, keyword, label in COMMODITIES:
        match = df[df["名称"].astype(str).str.contains(keyword, regex=False)]
        if match.empty:
            continue
        r = match.iloc[0]
        rows.append({
            "代码": symbol, "名称": label,
            "最新价": to_float(r.get("最新价")),
            "涨跌额": to_float(r.get("涨跌额")),
            "涨跌幅": to_float(r.get("涨跌幅")),
        })
    return pd.DataFrame(rows)


@st.cache_data(ttl=30, show_spinner=False)
def get_hk_index_spot() -> pd.DataFrame:
    """港股主要指数实时行情（新浪）：恒生指数/恒生科技/恒生国企。"""
    df = ak.stock_hk_index_spot_sina().copy()
    for col in ("最新价", "涨跌额", "涨跌幅"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    order = {code: i for i, (code, _) in enumerate(HK_INDEXES)}
    names = dict(HK_INDEXES)
    df["代码"] = df["代码"].astype(str)
    df = df[df["代码"].isin(order)].copy()
    df["名称"] = df["代码"].map(names)
    df["_order"] = df["代码"].map(order)
    df = df.sort_values("_order").drop(columns="_order")
    return df[["代码", "名称", "最新价", "涨跌额", "涨跌幅"]]


@st.cache_data(ttl=30, show_spinner=False)
def get_sector_rank() -> pd.DataFrame:
    """同花顺行业板块（即时）：涨跌幅、资金净额与成交额（单位：亿元）。"""
    df = ak.stock_fund_flow_industry(symbol="即时").copy()
    df["板块"] = df["行业"].astype(str)
    df["涨跌幅"] = pd.to_numeric(df["行业-涨跌幅"], errors="coerce")
    inflow = pd.to_numeric(df["流入资金"], errors="coerce")
    outflow = pd.to_numeric(df["流出资金"], errors="coerce")
    df["净流入"] = pd.to_numeric(df["净额"], errors="coerce")
    df["成交额"] = inflow + outflow
    df["净占比"] = df["净流入"] / df["成交额"] * 100
    df = df.dropna(subset=["涨跌幅"])
    return df[["板块", "涨跌幅", "净流入", "成交额", "净占比"]]


@st.cache_data(ttl=60, show_spinner=False)
def get_limit_stats() -> dict | None:
    """涨跌停/炸板/连板高度/晋级率（东财涨停、跌停、炸板、昨日涨停池）。"""
    trade_date = dt.date.today().strftime("%Y%m%d")
    zt = _call_with_timeout(lambda: ak.stock_zt_pool_em(date=trade_date), 12, None, source="limit_up_pool")
    dt_pool = _call_with_timeout(lambda: ak.stock_zt_pool_dtgc_em(date=trade_date), 12, None, source="limit_down_pool")
    zb = _call_with_timeout(lambda: ak.stock_zt_pool_zbgc_em(date=trade_date), 12, None, source="limit_broken_pool")
    prev_pool = _call_with_timeout(
        lambda: ak.stock_zt_pool_previous_em(date=trade_date), 12, None,
        source="limit_prev_pool",
    )
    limit_up = 0 if zt is None else len(zt)
    limit_down = 0 if dt_pool is None else len(dt_pool)
    broken = 0 if zb is None else len(zb)
    if limit_up == 0 and limit_down == 0 and broken == 0:
        return None
    attempted = limit_up + broken
    broken_rate = broken / attempted * 100 if attempted > 0 else None

    max_board = 0
    try:
        if zt is not None and not zt.empty and "连板数" in zt.columns:
            board_vals = pd.to_numeric(zt["连板数"], errors="coerce").dropna()
            if not board_vals.empty:
                max_board = int(board_vals.max())
    except Exception:
        max_board = 0

    promote_ratio = None
    prev_avg_chg = None
    prev_count = 0
    try:
        if prev_pool is not None and not prev_pool.empty:
            prev_count = len(prev_pool)
            if "涨跌幅" in prev_pool.columns:
                chg_vals = pd.to_numeric(prev_pool["涨跌幅"], errors="coerce").dropna()
                if not chg_vals.empty:
                    prev_avg_chg = float(chg_vals.mean())
            if "最新价" in prev_pool.columns and "涨停价" in prev_pool.columns:
                prices = pd.to_numeric(prev_pool["最新价"], errors="coerce")
                limits = pd.to_numeric(prev_pool["涨停价"], errors="coerce")
                ok = prices.notna() & limits.notna()
                if ok.any():
                    promoted = int((prices[ok] >= limits[ok] - 0.001).sum())
                    promote_ratio = promoted / prev_count * 100 if prev_count else None
    except Exception:
        pass

    def _pool_detail(df):
        out = {}
        if df is None or df.empty:
            return out
        for _, r in df.iterrows():
            c = str(r.get("代码") or "").strip().zfill(6)
            if not c or c == "000000":
                continue
            detail = {}

            def _num(*keys):
                for k in keys:
                    if k in r.index:
                        val = r.get(k)
                        if val is not None and str(val) not in ("", "nan", "None"):
                            try:
                                return float(val)
                            except Exception:
                                pass
                return None

            board = _num("连板数", "昨日连板数")
            seal = _num("封板资金")
            bt = _num("炸板次数")
            pct_v = _num("涨跌幅")
            if board is not None:
                detail["board"] = int(board)
            if seal is not None:
                detail["seal"] = seal
            if bt is not None:
                detail["broken_times"] = int(bt)
            if pct_v is not None:
                detail["pct"] = pct_v
            stats_v = r.get("涨停统计") if "涨停统计" in r.index else None
            if stats_v is not None and str(stats_v) not in ("", "nan", "None"):
                detail["stats"] = str(stats_v)
            ind_v = r.get("所属行业") if "所属行业" in r.index else None
            if ind_v is not None and str(ind_v) not in ("", "nan", "None"):
                detail["industry"] = str(ind_v)
            out[c] = detail
        return out

    return {
        "limit_up": limit_up,
        "limit_down": limit_down,
        "broken": broken,
        "broken_rate": broken_rate,
        "max_board": max_board,
        "promote_ratio": promote_ratio,
        "prev_limit_up_count": prev_count,
        "prev_limit_up_avg_chg": prev_avg_chg,
        "zt_detail": _pool_detail(zt),
        "zb_detail": _pool_detail(zb),
        "dt_detail": _pool_detail(dt_pool),
    }


@st.cache_data(ttl=86400, show_spinner=False)
def get_stock_index() -> pd.DataFrame:
    """代码 / 名称 / 名称拼音首字母，用于自选搜索。"""
    spot = get_a_spot()[["代码", "名称"]].copy()
    spot["首字母"] = spot["名称"].map(name_initials)
    return spot


@st.cache_data(ttl=60, show_spinner=False)
def get_daily(symbol: str, start_date: str, end_date: str) -> pd.DataFrame:
    df = ak.stock_zh_a_daily(
        symbol=with_prefix(symbol),
        start_date=start_date,
        end_date=end_date,
        adjust="qfq",
    )
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.rename(columns={
        "date": "日期", "open": "开盘", "high": "最高",
        "low": "最低", "close": "收盘", "volume": "成交量", "amount": "成交额",
    })
    df["日期"] = pd.to_datetime(df["日期"])
    for col in ("开盘", "收盘", "最高", "最低", "成交量", "成交额"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df[["日期", "开盘", "收盘", "最高", "最低", "成交量", "成交额"]]


def _resample(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    agg = {"开盘": "first", "最高": "max", "最低": "min",
           "收盘": "last", "成交量": "sum", "成交额": "sum"}
    indexed = df.set_index("日期").sort_index()
    grouped = indexed.resample(rule)
    out = grouped.agg(agg).dropna(subset=["开盘", "收盘"])
    last_day = grouped["收盘"].apply(lambda s: s.index.max() if len(s) else pd.NaT)
    out.index = pd.DatetimeIndex(last_day.reindex(out.index).values, name="日期")
    return out.reset_index()


@st.cache_data(ttl=60, show_spinner=False)
def get_kline(symbol: str, period: str, start_date: str, end_date: str) -> pd.DataFrame:
    daily = get_daily(symbol, start_date, end_date)
    if daily.empty or period == "daily":
        return daily
    return _resample(daily, "W-FRI" if period == "weekly" else "ME")


@st.cache_data(ttl=15, show_spinner=False)
def get_intraday(symbol: str) -> pd.DataFrame:
    """最近一个交易日的 1 分钟分时数据。"""
    df = _call_with_timeout(
        lambda: ak.stock_zh_a_minute(symbol=with_prefix(symbol), period="1", adjust=""),
        10,
        None,
        source="intraday_minute",
    )
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.rename(columns={"day": "时间", "open": "开盘", "high": "最高",
                            "low": "最低", "close": "收盘", "volume": "成交量",
                            "amount": "成交额"})
    df["时间"] = pd.to_datetime(df["时间"])
    df = df[df["时间"].dt.date == df["时间"].dt.date.max()].reset_index(drop=True)
    for col in ("开盘", "收盘", "最高", "最低", "成交量", "成交额"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


@st.cache_data(ttl=30, show_spinner=False)
def _intraday_features(code: str) -> dict:
    """分时特征：VWAP位置、5/15/30分钟动量、开盘30分钟强弱、量价背离。"""
    try:
        df = get_intraday(code)
        if df is None or df.empty:
            return {}
        need = [c for c in ("时间", "收盘") if c in df.columns]
        if len(need) < 2:
            return {}
        df = df.dropna(subset=["收盘"]).sort_values("时间").reset_index(drop=True)
        if df.empty:
            return {}
        close = pd.to_numeric(df["收盘"], errors="coerce")
        vol = (
            pd.to_numeric(df["成交量"], errors="coerce")
            if "成交量" in df.columns else pd.Series(dtype=float)
        )
        amt = (
            pd.to_numeric(df["成交额"], errors="coerce")
            if "成交额" in df.columns else pd.Series(dtype=float)
        )
        last_price = float(close.iloc[-1])
        vwap = None
        try:
            if len(amt) and len(vol):
                tot_vol = float(vol.fillna(0).sum())
                tot_amt = float(amt.fillna(0).sum())
                if tot_vol > 0 and tot_amt > 0:
                    vwap = tot_amt / tot_vol
            if vwap is not None and not (0.2 * last_price <= vwap <= 5 * last_price):
                vwap = None
            if vwap is None and len(vol) and float(vol.fillna(0).sum()) > 0:
                hi = pd.to_numeric(df.get("最高"), errors="coerce")
                lo = pd.to_numeric(df.get("最低"), errors="coerce")
                if hi is None or lo is None:
                    tp = close
                else:
                    tp = (hi + lo + close) / 3
                tp = tp.fillna(close)
                vwap = float((tp * vol.fillna(0)).sum() / vol.fillna(0).sum())
        except Exception:
            vwap = None
        vwap_dev = (
            (last_price / vwap - 1) * 100 if (vwap and vwap > 0) else None
        )

        def chg_min(n):
            if len(close) > n and close.iloc[-1 - n]:
                return float((close.iloc[-1] / close.iloc[-1 - n] - 1) * 100)
            return None

        open30_ret = None
        open30_share = None
        try:
            first_open = to_float(df.iloc[0].get("开盘")) or float(close.iloc[0])
            n30 = min(30, len(df))
            c30 = float(close.iloc[n30 - 1])
            if first_open:
                open30_ret = (c30 / first_open - 1) * 100
            if len(amt) and amt.notna().any():
                tot_amt = float(amt.fillna(0).sum())
                a30 = float(amt.iloc[:n30].fillna(0).sum())
                if tot_amt > 0:
                    open30_share = a30 / tot_amt * 100
        except Exception:
            pass

        vol_price_note = None
        try:
            if len(close) >= 40 and len(vol) >= 40:
                base30 = float(close.iloc[-31])
                p30 = (float(close.iloc[-1]) / base30 - 1) * 100 if base30 else None
                v_recent = float(vol.iloc[-30:].mean())
                v_prev = (
                    float(vol.iloc[-60:-30].mean())
                    if len(vol) >= 60
                    else float(vol.iloc[:-30].mean())
                )
                if p30 is not None and v_prev > 0:
                    vr = v_recent / v_prev
                    if p30 > 0 and vr < 0.8:
                        vol_price_note = "价涨量缩(量价背离)"
                    elif p30 > 0 and vr > 1.2:
                        vol_price_note = "价涨量增"
                    elif p30 < 0 and vr > 1.2:
                        vol_price_note = "价跌量增"
                    elif p30 < 0 and vr < 0.8:
                        vol_price_note = "价跌量缩"
                    else:
                        vol_price_note = "量价平稳"
        except Exception:
            pass
        last_time = None
        try:
            last_time = pd.to_datetime(df["时间"].iloc[-1])
        except Exception:
            last_time = None
        return {
            "date": last_time.strftime("%Y-%m-%d") if last_time is not None else "",
            "last_time": last_time.strftime("%H:%M") if last_time is not None else "",
            "vwap": vwap,
            "vwap_dev": vwap_dev,
            "chg5": chg_min(5),
            "chg15": chg_min(15),
            "chg30": chg_min(30),
            "open30_ret": open30_ret,
            "open30_share": open30_share,
            "vol_price_note": vol_price_note,
            "bars": len(df),
        }
    except Exception:
        return {}


@st.cache_data(ttl=300, show_spinner=False)
def get_minute_bars_for_date(code: str, day: str) -> pd.DataFrame:
    """指定交易日的 1 分钟数据（新浪仅保留最近约 5 个交易日）。"""
    df = ak.stock_zh_a_minute(symbol=with_prefix(code), period="1", adjust="")
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.rename(columns={"day": "时间", "open": "开盘", "high": "最高",
                            "low": "最低", "close": "收盘", "volume": "成交量",
                            "amount": "成交额"})
    df["时间"] = pd.to_datetime(df["时间"])
    df = df[df["时间"].dt.strftime("%Y-%m-%d") == day].reset_index(drop=True)
    for col in ("开盘", "收盘", "最高", "最低", "成交量", "成交额"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def load_kline(code: str, period_label: str, range_label: str) -> pd.DataFrame:
    days = RANGES[range_label]
    today = dt.date.today()
    start = "19900101" if days is None else (today - dt.timedelta(days=days)).strftime("%Y%m%d")
    end = today.strftime("%Y%m%d")
    return get_kline(code, PERIODS[period_label], start, end)


def resolve_stocks(query: str, index_df: pd.DataFrame) -> list[tuple[str, str]]:
    """按 6 位代码、名称首字母或名称片段匹配股票。"""
    q = query.strip()
    if not q:
        return []
    if re.fullmatch(r"\d{6}", q):
        if index_df.empty:
            return [(q, "")]
        row = index_df[index_df["代码"] == q]
        return [(q, str(row.iloc[0]["名称"]))] if not row.empty else []
    if index_df.empty:
        return []
    letters = re.sub(r"[^a-z]", "", q.lower())
    if letters:
        exact = index_df[index_df["首字母"] == letters]
        if not exact.empty:
            return list(zip(exact["代码"], exact["名称"].astype(str)))
        prefix = index_df[index_df["首字母"].str.startswith(letters)]
        if not prefix.empty:
            return list(zip(prefix["代码"], prefix["名称"].astype(str)))
    hit = index_df[index_df["名称"].astype(str).str.contains(q, regex=False)]
    return list(zip(hit["代码"], hit["名称"].astype(str)))


# ---------------------------------------------------------------- 图表

def make_kline_fig(df: pd.DataFrame, title: str = "", height: int = 620,
                   compact: bool = False, unit: str = "日") -> go.Figure:
    df = df.copy()
    for n in MA_PERIODS:
        df[f"MA{n}"] = df["收盘"].rolling(n).mean()
    for n in VOL_MA_PERIODS:
        df[f"MAVOL{n}"] = df["成交量"].rolling(n).mean()

    vol_colors = np.where(df["收盘"] >= df["开盘"], UP_COLOR, DOWN_COLOR)
    fig = make_subplots(
        rows=2, cols=1, shared_xaxes=True,
        row_heights=[0.75, 0.25], vertical_spacing=0.03,
    )
    fig.add_trace(
        go.Candlestick(
            x=df["日期"], open=df["开盘"], high=df["最高"],
            low=df["最低"], close=df["收盘"], name="K线",
            increasing_line_color=UP_COLOR, increasing_fillcolor=UP_COLOR,
            decreasing_line_color=DOWN_COLOR, decreasing_fillcolor=DOWN_COLOR,
        ),
        row=1, col=1,
    )
    for n in MA_PERIODS:
        fig.add_trace(
            go.Scatter(
                x=df["日期"], y=df[f"MA{n}"], name=f"{n}{unit}",
                mode="lines", line=dict(color=MA_COLORS[n], width=1.1),
            ),
            row=1, col=1,
        )
    fig.add_trace(
        go.Bar(x=df["日期"], y=df["成交量"], name="成交量", marker_color=vol_colors),
        row=2, col=1,
    )
    for n in VOL_MA_PERIODS:
        fig.add_trace(
            go.Scatter(
                x=df["日期"], y=df[f"MAVOL{n}"], name=f"MAVOL{n}",
                mode="lines", line=dict(color=VOL_MA_COLORS[n], width=1.0),
            ),
            row=2, col=1,
        )
    fig.update_layout(
        template="plotly_white",
        height=height,
        margin=dict(l=4, r=4, t=10, b=4) if compact else dict(l=10, r=10, t=50, b=10),
        xaxis_rangeslider_visible=False,
        hovermode="x unified",
    )
    fig.update_xaxes(rangebreaks=[dict(bounds=["sat", "mon"])])
    if compact:
        fig.update_layout(showlegend=False)
        fig.update_xaxes(nticks=4)
        fig.update_yaxes(showticklabels=False, row=1, col=1)
        fig.update_yaxes(showticklabels=False, row=2, col=1)
    else:
        fig.update_layout(
            title=dict(text=title, x=0, xanchor="left"),
            legend=dict(orientation="h", yanchor="bottom", y=1.0, xanchor="right", x=1),
        )
        fig.update_yaxes(title_text="价格", row=1, col=1)
        fig.update_yaxes(title_text="成交量", row=2, col=1)
    return fig


def make_intraday_fig(df: pd.DataFrame, prev_close, title: str = "",
                      height: int = 620, compact: bool = False) -> go.Figure:
    price = df["收盘"]
    volume = df["成交量"].fillna(0)
    cum_vol = volume.cumsum().replace(0, np.nan)
    avg = (price * volume).cumsum() / cum_vol
    if avg.isna().all():
        avg = price.expanding().mean()

    bar_colors = np.where(
        price >= price.shift(1).fillna(price.iloc[0]), UP_COLOR, DOWN_COLOR
    )
    labels = df["时间"].dt.strftime("%H:%M")

    fig = make_subplots(
        rows=2, cols=1, shared_xaxes=True,
        row_heights=[0.72, 0.28], vertical_spacing=0.04,
    )
    fig.add_trace(
        go.Scatter(x=labels, y=price, name="价格", line=dict(color="#1f77b4", width=1.6)),
        row=1, col=1,
    )
    fig.add_trace(
        go.Scatter(x=labels, y=avg, name="均价", line=dict(color="#ff9800", width=1.2)),
        row=1, col=1,
    )
    if prev_close:
        fig.add_hline(
            y=prev_close, line=dict(color="#999", width=1, dash="dash"),
            annotation_text=f"昨收 {prev_close:.2f}" if not compact else None,
            annotation_position="top left",
            row=1, col=1,
        )
    fig.add_trace(
        go.Bar(x=labels, y=volume, name="成交量", marker_color=bar_colors),
        row=2, col=1,
    )
    fig.update_layout(
        template="plotly_white",
        height=height,
        margin=dict(l=4, r=4, t=10, b=4) if compact else dict(l=10, r=10, t=50, b=10),
        hovermode="x unified",
    )
    fig.update_xaxes(type="category", nticks=6 if compact else 12, row=2, col=1)
    if compact:
        fig.update_layout(showlegend=False)
        fig.update_yaxes(showticklabels=False, row=1, col=1)
        fig.update_yaxes(showticklabels=False, row=2, col=1)
    else:
        fig.update_layout(
            title=dict(text=title, x=0, xanchor="left"),
            legend=dict(orientation="h", yanchor="bottom", y=1.0, xanchor="right", x=1),
        )
        fig.update_yaxes(title_text="价格", row=1, col=1)
        fig.update_yaxes(title_text="成交量", row=2, col=1)
    return fig


@st.dialog("图表放大", width="large")
def show_enlarged(code: str, name: str, chart_type: str,
                  period_label: str, range_label: str, prev_close=None) -> None:
    heading = f"{name}（{code}）" if name else code
    try:
        if chart_type == "分时":
            df = get_intraday(code)
            if df.empty:
                st.info("暂无分时数据（可能为非交易日或停牌）。")
                return
            day = df["时间"].dt.strftime("%Y-%m-%d").iloc[-1]
            fig = make_intraday_fig(df, prev_close, f"{heading}　分时 {day}", height=640)
        else:
            df = load_kline(code, period_label, range_label)
            if df.empty:
                st.info("暂无 K 线数据。")
                return
            fig = make_kline_fig(
                df, f"{heading}　{period_label}", height=640,
                unit=PERIOD_UNITS[period_label],
            )
    except Exception as exc:
        st.error(f"图表数据获取失败：{exc}")
        return
    st.plotly_chart(fig, width="stretch", key=f"big_{chart_type}_{code}")


# ---------------------------------------------------------------- 页面

def _index_daily_source(code: str):
    """按展示代码返回 (kind, source_symbol)，用于弹窗取历史日K。"""
    for idx_code, _label in INDEXES:
        if code == idx_code:
            return ("a_index", ("sz" if code.startswith("399") else "sh") + code)
    for kind, symbol, disp_code, _label in GLOBAL_INDEXES:
        if code == disp_code:
            return ("us_index" if kind == "us" else "global_index", symbol)
    for hk_code, _label in HK_INDEXES:
        if code == hk_code:
            return ("hk_index", hk_code)
    for symbol, _kw, _label in COMMODITIES:
        if code == symbol:
            return ("commodity", symbol)
    return None


@st.cache_data(ttl=300, show_spinner=False)
def get_index_kline(kind: str, symbol: str, days: int = 240) -> pd.DataFrame:
    """获取指数/物资历史日K，统一为 K线绘制所需的列。"""
    def _fetch():
        if kind == "a_index":
            return ak.stock_zh_index_daily(symbol=symbol)
        if kind == "us_index":
            return ak.index_us_stock_sina(symbol=symbol)
        if kind == "global_index":
            return ak.index_global_hist_sina(symbol=symbol)
        if kind == "hk_index":
            return ak.stock_hk_index_daily_sina(symbol=symbol)
        if kind == "commodity":
            return ak.futures_foreign_hist(symbol=symbol)
        return None

    try:
        df = _call_with_timeout(_fetch, 20, None, source="index_kline")
    except Exception:
        return pd.DataFrame()
    if df is None or (hasattr(df, "empty") and df.empty):
        return pd.DataFrame()
    df = df.rename(columns={
        "date": "日期", "open": "开盘", "high": "最高", "low": "最低",
        "close": "收盘", "volume": "成交量", "amount": "成交额",
    }).copy()
    if "日期" not in df.columns:
        return pd.DataFrame()
    df["日期"] = pd.to_datetime(df["日期"])
    for col in ("开盘", "最高", "最低", "收盘"):
        if col not in df.columns:
            return pd.DataFrame()
        df[col] = pd.to_numeric(df[col], errors="coerce")
    if "成交量" not in df.columns:
        df["成交量"] = 0.0
    else:
        df["成交量"] = pd.to_numeric(df["成交量"], errors="coerce").fillna(0.0)
    if "成交额" not in df.columns:
        df["成交额"] = 0.0
    else:
        df["成交额"] = pd.to_numeric(df["成交额"], errors="coerce").fillna(0.0)
    df = df.dropna(subset=["开盘", "最高", "最低", "收盘"]).sort_values("日期")
    if days:
        df = df.tail(days)
    return df[["日期", "开盘", "最高", "最低", "收盘", "成交量", "成交额"]]


try:
    from streamlit.runtime.scriptrunner_utils.script_run_context import (
        ThreadState as _ThreadState,
    )
except Exception:  # pragma: no cover - Streamlit 内部 API 变化时降级
    _ThreadState = None


def _open_index_kline(kind: str, symbol: str, code: str, label: str) -> None:
    """点击卡片：在当前 fragment 内直接打开弹窗。

    用 ThreadState.scoped(fragment_id=None) 临时去掉 fragment 标签，避免弹窗消息
    被当作 fragment 内部更新而延迟/丢失；因此点击后弹窗立即出现（先显示加载中）。
    """
    if _ThreadState is not None:
        with _ThreadState.scoped(fragment_id=None):
            show_index_kline_dialog(kind, symbol, code, label)
    else:
        show_index_kline_dialog(kind, symbol, code, label)


@st.dialog("K线图", width="large")
def show_index_kline_dialog(kind: str, symbol: str, code: str, label: str) -> None:
    st.markdown(f"#### {label}（{code}）")
    status_box = st.empty()
    status_box.info("⏳ 数据加载中，请稍候…")
    df = get_index_kline(kind, symbol)
    status_box.empty()
    if df is None or df.empty:
        st.info("暂无该标的的日K数据。")
        return
    fig = make_kline_fig(df, f"{label} 日K", height=620, unit="日")
    st.plotly_chart(fig, width="stretch", key=f"idx_kline_{code}")


def _index_card_css() -> str:
    """让卡片整体可点击：用 CSS Grid 把透明按钮与卡片叠在同一格、完全等尺寸。"""
    codes = (
        [c for c, _ in INDEXES]
        + [d for _, _, d, _ in GLOBAL_INDEXES]
        + [c for c, _ in HK_INDEXES]
        + [s for s, _, _ in COMMODITIES]
    )
    parts = ["<style>"]
    for c in codes:
        k = f".st-key-idx_card_{c}"
        parts.append(
            f"{k}{{position:relative;display:grid !important;grid-template-columns:1fr;"
            "gap:0 !important;align-items:stretch !important;cursor:pointer;"
            "transition:transform .08s ease;}"
            f"{k} > *{{grid-area:1/1;}}"
            f"{k} [data-testid='stMarkdownContainer']{{margin-bottom:0 !important;}}"
            f"{k} [data-testid='stMarkdownContainer'] > div"
            "{transition:border-color .15s ease,box-shadow .15s ease,background .15s ease;}"
            f"{k} div[data-testid='stElementContainer']:has(button)"
            "{z-index:20;width:100% !important;margin:0 !important;padding:0 !important;}"
            f"{k} div[data-testid='stElementContainer']:has(button) .stButton"
            "{width:100% !important;height:100% !important;}"
            f"{k} div[data-testid='stElementContainer']:has(button) button"
            "{width:100% !important;height:100% !important;min-height:0 !important;"
            "opacity:0 !important;padding:0 !important;margin:0 !important;"
            "border:none !important;background:transparent !important;cursor:pointer;}"
            f"{k}:hover [data-testid='stMarkdownContainer'] > div"
            "{border-color:#3b82f6 !important;"
            "box-shadow:0 0 0 2px rgba(59,130,246,.35) !important;}"
            f"{k}:active, {k}:has(button:active){{transform:scale(0.97);}}"
            f"{k}:active [data-testid='stMarkdownContainer'] > div, "
            f"{k}:has(button:active) [data-testid='stMarkdownContainer'] > div"
            "{border-color:#2563eb !important;background:#eff6ff !important;"
            "box-shadow:0 0 0 3px rgba(37,99,235,.55) !important;}"
        )
    parts.append("</style>")
    return "".join(parts)


def render_index_cards(spot: pd.DataFrame, indexes, per_row: int = 5) -> None:
    items = list(indexes)
    for start in range(0, len(items), per_row):
        chunk = items[start:start + per_row]
        cols = st.columns(len(chunk))
        for col, (code, label) in zip(cols, chunk):
            row = spot[spot["代码"] == code]
            with col:
                with st.container(key=f"idx_card_{code}"):
                    if row.empty:
                        st.markdown(f"**{label}**\n\n暂无数据")
                    else:
                        r = row.iloc[0]
                        price = to_float(r.get("最新价"))
                        chg = to_float(r.get("涨跌额"))
                        pct = to_float(r.get("涨跌幅"))
                        color = color_of(chg)
                        price_txt = f"{price:,.2f}" if price is not None else "--"
                        chg_txt = f"{chg:+.2f}" if chg is not None else "--"
                        pct_txt = f"{pct:+.2f}%" if pct is not None else "--"
                        st.markdown(
                            f"""<div style="border:1px solid #e6e6e6;border-radius:12px;padding:12px 14px;background:#fff">
<div style="color:#555;font-size:0.92rem">{label} <span style="color:#999">{code}</span></div>
<div style="color:{color};font-size:1.55rem;font-weight:700;line-height:1.4">{price_txt}</div>
<div style="color:{color};font-size:0.92rem">{chg_txt}　{pct_txt}</div>
</div>""",
                            unsafe_allow_html=True,
                        )
                    source = _index_daily_source(code)
                    if source:
                        kind, symbol = source
                        if st.button(f"{label} K线", key=f"idx_k_{code}", width="stretch"):
                            _open_index_kline(kind, symbol, code, label)


def ma_legend_html(unit: str) -> str:
    items = "".join(
        f"<span style='color:{MA_COLORS[n]}'>●</span>"
        f"<span style='color:#666;margin:0 10px 0 3px'>{n}{unit}</span>"
        for n in MA_PERIODS
    )
    return f"<div style='font-size:0.72rem;line-height:1.4;margin-left:2px'>{items}</div>"


def render_watch_card(col, code: str, spot: pd.DataFrame, flow: pd.DataFrame,
                      chart_df: pd.DataFrame, chart_type: str,
                      period_label: str, range_label: str,
                      prev5_avg_volume: float | None = None,
                      market_cap_yi: float | None = None,
                      main_net_yuan: float | None = None,
                      prev_day_volume: float | None = None) -> None:
    row = spot[spot["代码"] == code] if not spot.empty else spot.iloc[0:0]
    name = str(row.iloc[0]["名称"]) if not row.empty else ""
    price = to_float(row.iloc[0].get("最新价")) if not row.empty else None
    chg = to_float(row.iloc[0].get("涨跌额")) if not row.empty else None
    pct = to_float(row.iloc[0].get("涨跌幅")) if not row.empty else None
    prev_close = to_float(row.iloc[0].get("昨收")) if not row.empty else None
    high = to_float(row.iloc[0].get("最高")) if not row.empty else None
    low = to_float(row.iloc[0].get("最低")) if not row.empty else None

    flow_row = flow[flow["代码"] == code] if not flow.empty else flow.iloc[0:0]
    turnover = to_float(flow_row.iloc[0].get("换手率")) if not flow_row.empty else None
    inflow = to_float(flow_row.iloc[0].get("流入资金")) if not flow_row.empty else None
    outflow = to_float(flow_row.iloc[0].get("流出资金")) if not flow_row.empty else None
    net = to_float(flow_row.iloc[0].get("净额")) if not flow_row.empty else None
    amount_turnover = to_float(flow_row.iloc[0].get("成交额")) if not flow_row.empty else None
    today_volume = to_float(row.iloc[0].get("成交量")) if not row.empty else None
    vr = _volume_ratio(today_volume, prev5_avg_volume, _trading_minutes_elapsed())

    with col:
        with st.container(border=True):
            color = color_of(chg)
            price_txt = f"{price:.2f}" if price is not None else "--"
            pct_txt = f"{pct:+.2f}%" if pct is not None else "--"
            turnover_txt = f"{turnover:.2f}%" if turnover is not None else "--"
            net_color = color_of(net)
            main_color = color_of(main_net_yuan)
            main_ratio = (
                main_net_yuan / amount_turnover * 100
                if main_net_yuan is not None and amount_turnover and amount_turnover > 0
                else None
            )
            main_ratio_txt = (
                f"（占成交额 {main_ratio:+.1f}%）" if main_ratio is not None else ""
            )
            vol_vs_ma5 = (
                today_volume / prev5_avg_volume
                if today_volume and prev5_avg_volume and prev5_avg_volume > 0
                else None
            )
            vol_vs_prev = (
                (today_volume - prev_day_volume) / prev_day_volume * 100
                if today_volume is not None and prev_day_volume and prev_day_volume > 0
                else None
            )
            vol_ma5_txt = f"{vol_vs_ma5:.2f}x" if vol_vs_ma5 is not None else "--"
            vol_ma5_color = (
                UP_COLOR if (vol_vs_ma5 is not None and vol_vs_ma5 > 1)
                else DOWN_COLOR if (vol_vs_ma5 is not None and vol_vs_ma5 < 1) else FLAT_COLOR
            )
            vol_prev_txt = f"{vol_vs_prev:+.1f}%" if vol_vs_prev is not None else "--"
            vol_prev_color = color_of(vol_vs_prev)
            vr_txt = f"{vr:.2f}" if vr is not None else "--"
            vr_color = (
                UP_COLOR if (vr is not None and vr > 1)
                else DOWN_COLOR if (vr is not None and vr < 1) else FLAT_COLOR
            )
            cap_txt = fmt_market_cap(market_cap_yi)
            high_txt = f"{high:.2f}" if high is not None else "--"
            low_txt = f"{low:.2f}" if low is not None else "--"
            st.markdown(
                f"<div style='display:flex;justify-content:space-between;align-items:baseline'>"
                f"<span style='font-weight:600'>{name or '未知股票'}</span>"
                f"<span style='color:#999;font-size:0.8rem'>{code}</span></div>"
                f"<div style='color:{color};font-size:1.1rem;font-weight:600'>"
                f"{price_txt}　{pct_txt}</div>"
                f"<div style='font-size:0.75rem;color:#666;margin-top:2px'>"
                f"市值 <span style='color:#333'>{cap_txt}</span>"
                f"<span style='margin:0 8px;color:#ddd'>|</span>"
                f"换手率 <span style='color:#333'>{turnover_txt}</span>"
                f"<span style='margin:0 8px;color:#ddd'>|</span>"
                f"量比 <span style='color:{vr_color};font-weight:600'>{vr_txt}</span>"
                f"<span style='margin:0 8px;color:#ddd'>|</span>"
                f"最高 <span style='color:{UP_COLOR}'>{high_txt}</span>"
                f"　最低 <span style='color:{DOWN_COLOR}'>{low_txt}</span></div>"
                f"<div style='font-size:0.72rem;color:#888;margin-top:1px'>"
                f"今日量/5日均量 <span style='color:{vol_ma5_color};font-weight:600'>{vol_ma5_txt}</span>"
                f"　较前日 <span style='color:{vol_prev_color};font-weight:600'>{vol_prev_txt}</span></div>"
                f"<div style='font-size:0.72rem;color:#888;margin-top:1px'>"
                f"净流入(全部) <span style='color:{net_color};font-weight:600'>{fmt_amount(net, signed=True)}</span>"
                f"　主力净流入 <span style='color:{main_color};font-weight:600'>{fmt_amount(main_net_yuan, signed=True)}</span>"
                f"<span style='color:{main_color}'>{main_ratio_txt}</span></div>"
                f"<div style='font-size:0.72rem;color:#888;margin-top:1px'>"
                f"成交额 <span style='color:#333'>{fmt_amount(amount_turnover)}</span>"
                f"　流入 <span style='color:{UP_COLOR}'>{fmt_amount(inflow)}</span>"
                f"　流出 <span style='color:{DOWN_COLOR}'>{fmt_amount(outflow)}</span></div>",
                unsafe_allow_html=True,
            )
            fig = None
            try:
                if chart_df is not None and not chart_df.empty:
                    if chart_type == "分时":
                        fig = make_intraday_fig(chart_df, prev_close, height=280, compact=True)
                    else:
                        fig = make_kline_fig(
                            chart_df, height=280, compact=True,
                            unit=PERIOD_UNITS[period_label],
                        )
            except Exception as exc:
                st.caption(f"图表绘制失败：{exc}")
            if fig is None:
                st.caption("暂无数据")
            else:
                st.plotly_chart(
                    fig, width="stretch", key=f"mini_{code}",
                    config={"displayModeBar": False},
                )
                if chart_type == "K线":
                    st.markdown(
                        ma_legend_html(PERIOD_UNITS[period_label]),
                        unsafe_allow_html=True,
                    )

            b1, b2 = st.columns(2)
            if b1.button("放大", key=f"zoom_{code}", width="stretch"):
                show_enlarged(code, name, chart_type, period_label, range_label, prev_close)
            if b2.button("删除", key=f"del_{code}", width="stretch"):
                remove_from_watchlist(code)
                st.rerun()


def reorder_codes(sorted_labels, labels, label_to_code, current_codes):
    """应用拖拽结果：只有标签集合完全一致时才生效，避免增删股票时误覆盖。"""
    if not sorted_labels or set(sorted_labels) != set(labels):
        return current_codes
    try:
        return [label_to_code[lab] for lab in sorted_labels]
    except KeyError:
        return current_codes


def apply_sort_order(stock_index: pd.DataFrame) -> None:
    codes = st.session_state.watchlist
    if len(codes) < 2:
        return
    name_of = dict(zip(stock_index["代码"], stock_index["名称"])) if not stock_index.empty else {}
    label_of = {c: f"{name_of.get(c) or c}　{c}" for c in codes}
    label_to_code = {lab: c for c, lab in label_of.items()}
    labels = [label_of[c] for c in codes]
    sorted_labels = sort_items(
        labels,
        direction="horizontal",
        custom_style=(
            ".sortable-container-body{display:flex;flex-wrap:wrap;gap:8px;"
            "background:transparent;padding:0;min-height:auto}"
            ".sortable-item,.sortable-item:hover,.sortable-item:active{"
            "border-radius:10px;padding:6px 10px;margin:0;"
            "width:calc((100% - 16px)/3);box-sizing:border-box;text-align:center;"
            "font-size:0.9rem;background:#eef1f6;color:#333;white-space:nowrap;"
            "box-shadow:none}"
        ),
        key="watch_sort_" + hashlib.md5(
            ",".join(sorted(codes)).encode("utf-8")
        ).hexdigest()[:10],
    )
    new_codes = reorder_codes(sorted_labels, labels, label_to_code, codes)
    if new_codes != codes:
        st.session_state.watchlist = new_codes
        save_watchlist(new_codes)
        add_log("调整自选看板顺序", "info")


def compute_market_breadth(spot: pd.DataFrame):
    """统计 A 股上涨/下跌/平盘家数（剔除停牌，即成交量为 0 的股票）。"""
    if spot is None or spot.empty or "涨跌幅" not in spot.columns:
        return None
    pct = pd.to_numeric(spot["涨跌幅"], errors="coerce")
    mask = pct.notna()
    if "成交量" in spot.columns:
        mask &= pd.to_numeric(spot["成交量"], errors="coerce").fillna(0) > 0
    pct = pct[mask]
    if pct.empty:
        return None
    return {
        "up": int((pct > 0).sum()),
        "down": int((pct < 0).sum()),
        "flat": int((pct == 0).sum()),
        "total": int(pct.size),
    }


def compute_breadth_from_flow(flow: pd.DataFrame):
    """按同花顺沪深 A 股列表统计涨跌家数（口径与同花顺等软件一致，不含北交所）。"""
    if flow is None or flow.empty or "涨跌幅" not in flow.columns:
        return None
    pct = pd.to_numeric(flow["涨跌幅"], errors="coerce").dropna()
    if pct.empty:
        return None
    return {
        "up": int((pct > 0).sum()),
        "down": int((pct < 0).sum()),
        "flat": int((pct == 0).sum()),
        "total": int(pct.size),
    }


@st.cache_data(ttl=30, show_spinner=False)
def get_hs_breadth_legu():
    """乐咕乐股-沪深 A 股涨跌家数（软件常用口径），停牌计入平盘。

    该接口依赖网页表格抓取，站点变化/反爬时易失效（如 No tables found），
    失败时静默返回 None，由同花顺资金流、新浪快照口径兜底，不向用户报错。
    """
    try:
        df = ak.stock_market_activity_legu()
        data = {str(row["item"]).strip(): to_float(row["value"]) for _, row in df.iterrows()}
    except Exception:
        return None
    up = int(data.get("上涨") or 0)
    down = int(data.get("下跌") or 0)
    flat = int(data.get("平盘") or 0)
    suspended = int(data.get("停牌") or 0)
    total = up + down + flat + suspended
    if total <= 0:
        return None
    return {
        "up": up, "down": down, "flat": flat + suspended,
        "suspended": suspended, "total": total,
    }


def get_bj_breadth():
    """新浪快照中的北交所涨跌家数与成交额。"""
    spot = get_a_spot()
    if spot is None or spot.empty:
        return None
    codes = spot["代码"].astype(str)
    bj = spot[codes.str.startswith(("4", "8", "920"))]
    if bj.empty:
        return None
    pct = pd.to_numeric(bj["涨跌幅"], errors="coerce")
    amount = pd.to_numeric(
        bj.get("成交额", pd.Series(dtype=float)), errors="coerce"
    )
    valid = pct.notna()
    if not valid.any():
        return None
    return {
        "up": int((pct > 0).sum()),
        "down": int((pct < 0).sum()),
        "flat": int((pct == 0).sum()),
        "total": int(valid.sum()),
        "amount": float(amount[valid].fillna(0).sum()),
    }


@st.cache_data(ttl=60, show_spinner=False)
def get_market_amount_same_time() -> dict | None:
    """沪深京成交额与昨日同一时刻对比（分钟成交额：上证指数+深证综指+北证50）。"""
    import warnings

    today_str = dt.date.today().strftime("%Y-%m-%d")
    symbols = ("sh000001", "sz399106", "bj899050")
    symbol_num = {
        "sh000001": "000001", "sz399106": "399106", "bj899050": "899050"
    }

    def _norm_minute_df(df, time_cols, amount_cols):
        if df is None or df.empty:
            return None
        try:
            tcol = next((c for c in time_cols if c in df.columns), None)
            acol = next((c for c in amount_cols if c in df.columns), None)
            if not tcol or not acol:
                return None
            d = df.copy()
            d["_dt"] = pd.to_datetime(d[tcol], errors="coerce")
            d = d.dropna(subset=["_dt"])
            if d.empty:
                return None
            d["_date"] = d["_dt"].dt.strftime("%Y-%m-%d")
            d["_hm"] = d["_dt"].dt.strftime("%H:%M")
            d["_amt"] = pd.to_numeric(d[acol], errors="coerce").fillna(0.0)
            return d[["_date", "_hm", "_amt"]]
        except Exception:
            return None

    def _fetch_sina(s):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ak.stock_zh_a_minute(symbol=s, period="1", adjust="")

    def _fetch_em(sym):
        try:
            end_dt = dt.datetime.now()
            start_dt = end_dt - dt.timedelta(days=7)
            df = _call_with_timeout(
                lambda: ak.index_zh_a_hist_min_em(
                    symbol=symbol_num[sym], period="1",
                    start_date=start_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    end_date=end_dt.strftime("%Y-%m-%d %H:%M:%S"),
                ),
                10, None, source="index_minute_em",
            )
            return _norm_minute_df(df, ("时间", "day"), ("成交额", "amount"))
        except Exception:
            return None

    frames = {}
    for sym in symbols:
        df = _call_with_timeout(
            lambda s=sym: _fetch_sina(s),
            8,
            None,
            source="index_minute",
        )
        d = _norm_minute_df(df, ("day", "时间"), ("amount", "成交额"))
        if d is None:
            d = _fetch_em(sym)
        if d is None:
            if sym in ("sh000001", "sz399106"):
                return None
            continue
        frames[sym] = d
    if "sh000001" not in frames or "sz399106" not in frames:
        return None

    # 以各指数今日最新分钟的最早值作为统一截止时刻（如 11:30 午间 / 15:00 收盘）
    cutoffs = []
    for d in frames.values():
        t = d[d["_date"] == today_str]
        if not t.empty:
            cutoffs.append(str(t["_hm"].max()))
    if not cutoffs:
        return None
    cutoff = min(cutoffs)

    total_today = 0.0
    total_prev = 0.0
    prev_dates = []
    ok_count = 0
    for sym, d in frames.items():
        days = sorted(d["_date"].unique())
        prev_days = [x for x in days if x < today_str]
        if not prev_days:
            continue
        prev_date = prev_days[-1]
        today_sub = d[(d["_date"] == today_str) & (d["_hm"] <= cutoff)]
        prev_sub = d[(d["_date"] == prev_date) & (d["_hm"] <= cutoff)]
        if today_sub.empty or prev_sub.empty:
            continue
        total_today += float(today_sub["_amt"].sum())
        total_prev += float(prev_sub["_amt"].sum())
        prev_dates.append(prev_date)
        ok_count += 1
    if ok_count < 2 or total_prev <= 0 or total_today <= 0:
        return None
    diff = total_today - total_prev
    return {
        "today_amount": total_today,
        "prev_amount": total_prev,
        "diff": diff,
        "pct": diff / total_prev * 100,
        "cutoff": cutoff,
        "prev_date": (
            max(set(prev_dates), key=prev_dates.count) if prev_dates else ""
        ),
    }


@st.cache_data(ttl=1800, show_spinner=False)
def get_macro_snapshot() -> dict:
    """宏观补充：中美10年期国债收益率、美元/人民币中间价、股指期货主连收盘。"""
    out = {
        "cn10y": None, "us10y": None, "term_spread": None,
        "usdcny": None, "futures": {},
    }
    today = dt.date.today()
    try:
        start = (today - dt.timedelta(days=15)).strftime("%Y%m%d")
        bdf = _call_with_timeout(
            lambda: ak.bond_zh_us_rate(start_date=start), 15, None,
            source="macro_bond_yield",
        )
        if bdf is not None and not bdf.empty:
            last = bdf.sort_values("日期").iloc[-1]
            out["cn10y"] = to_float(last.get("中国国债收益率10年"))
            out["us10y"] = to_float(last.get("美国国债收益率10年"))
            out["term_spread"] = to_float(last.get("中国国债收益率10年-2年"))
    except Exception:
        pass
    try:
        s_d = (today - dt.timedelta(days=10)).strftime("%Y%m%d")
        e_d = today.strftime("%Y%m%d")
        fx = _call_with_timeout(
            lambda: ak.currency_boc_sina(
                symbol="美元", start_date=s_d, end_date=e_d
            ),
            10, None, source="macro_fx",
        )
        if fx is not None and not fx.empty:
            last = fx.sort_values("日期").iloc[-1]
            mid = to_float(last.get("央行中间价")) or to_float(last.get("中行折算价"))
            if mid:
                out["usdcny"] = round(mid / 100.0, 4)
    except Exception:
        pass
    for fcode in ("IF0", "IC0", "IH0"):
        try:
            fdf = _call_with_timeout(
                lambda fcode=fcode: ak.futures_main_sina(symbol=fcode),
                10, None, source=f"macro_futures_{fcode}",
            )
            if fdf is not None and not fdf.empty:
                last = fdf.sort_values("日期").iloc[-1]
                p = to_float(last.get("收盘价"))
                if p:
                    out["futures"][fcode] = p
        except Exception:
            pass
    return out


def collect_index_snapshot() -> dict:
    errors = []
    try:
        index_spot = get_index_spot()
    except Exception as exc:
        index_spot = pd.DataFrame()
        errors.append(f"大盘指数获取失败：{exc}")
    try:
        global_spot = get_global_index_spot()
    except Exception as exc:
        global_spot = pd.DataFrame()
        errors.append(f"全球指数获取失败：{exc}")
    try:
        commodity_spot = get_commodity_spot()
    except Exception as exc:
        commodity_spot = pd.DataFrame()
        errors.append(f"主要物资行情获取失败：{exc}")
    try:
        hk_index_spot = get_hk_index_spot()
    except Exception as exc:
        hk_index_spot = pd.DataFrame()
        errors.append(f"港股指数获取失败：{exc}")
    try:
        sector_rank = get_sector_rank()
    except Exception as exc:
        sector_rank = pd.DataFrame()
        errors.append(f"板块排行获取失败：{exc}")
    try:
        limit_stats = get_limit_stats()
    except Exception:
        limit_stats = None

    # 两市成交额优先取指数口径（上证指数 + 深证综指），与交易软件一致
    market_amount = None
    market_amount_sh = None
    market_amount_sz = None

    def _index_amount(code: str):
        if index_spot is None or index_spot.empty or "成交额" not in index_spot.columns:
            return None
        row = index_spot[index_spot["代码"] == code]
        if row.empty:
            return None
        value = to_float(row.iloc[0].get("成交额"))
        return value if value and value > 0 else None

    market_amount_sh = _index_amount("000001")
    market_amount_sz = _index_amount("399106") or _index_amount("399001")
    if market_amount_sh and market_amount_sz:
        market_amount = market_amount_sh + market_amount_sz

    bj_breadth = None
    try:
        bj_breadth = get_bj_breadth()
    except Exception as exc:
        errors.append(f"北交所涨跌家数获取失败：{exc}")
    market_amount_bj = bj_breadth["amount"] if bj_breadth else None
    if market_amount is not None and market_amount_bj:
        market_amount += market_amount_bj

    breadth = None
    flow_agg = None
    breadth_source = "沪深A股"

    def _combine_bj(base: dict) -> dict:
        if not bj_breadth:
            return base
        return {
            "up": base["up"] + bj_breadth["up"],
            "down": base["down"] + bj_breadth["down"],
            "flat": base["flat"] + bj_breadth["flat"],
            "total": base["total"] + bj_breadth["total"],
        }

    hs_breadth = None
    try:
        hs_breadth = get_hs_breadth_legu()
    except Exception as exc:
        errors.append(f"沪深涨跌家数获取失败：{exc}")
    if hs_breadth:
        breadth = _combine_bj(hs_breadth)
        breadth_source = "沪深京·含北交所" if bj_breadth else "沪深A股"

    # 乐咕失效时优先用新浪全市场快照（沪深京全覆盖、含北交所，口径最接近行情软件）；
    # 同花顺个股接口仅约 3700 家且不含北交所，降为最后兜底。
    if breadth is None:
        try:
            spot_breadth = compute_market_breadth(get_a_spot())
            if spot_breadth:
                breadth = spot_breadth
                breadth_source = "沪深京·新浪"
        except Exception as exc:
            errors.append(f"A股涨跌家数获取失败：{exc}")

    try:
        fund_flow = get_fund_flow()
        if not fund_flow.empty:
            flow_agg = {
                "inflow": float(pd.to_numeric(fund_flow["流入资金"], errors="coerce").fillna(0).sum()),
                "outflow": float(pd.to_numeric(fund_flow["流出资金"], errors="coerce").fillna(0).sum()),
                "net": float(pd.to_numeric(fund_flow["净额"], errors="coerce").fillna(0).sum()),
            }
            if breadth is None:
                ths_breadth = compute_breadth_from_flow(fund_flow)
                if ths_breadth:
                    breadth = _combine_bj(ths_breadth)
                    breadth_source = (
                        "沪深京·同花顺+北交所" if bj_breadth else "沪深A股·同花顺"
                    )
            if market_amount is None:  # 指数成交额不可用时回退为个股成交额加总
                amounts = pd.to_numeric(fund_flow["成交额"], errors="coerce").fillna(0)
                amount_sum = float(amounts.sum())
                market_amount = amount_sum if amount_sum > 0 else None
                flow_codes = fund_flow["代码"].astype(str)
                sh_amount = float(amounts[flow_codes.str.startswith("6")].sum())
                if sh_amount > 0:
                    market_amount_sh = sh_amount
                    sz_amount = amount_sum - sh_amount
                    market_amount_sz = sz_amount if sz_amount > 0 else None
                if market_amount is not None and market_amount_bj:
                    market_amount += market_amount_bj
    except Exception as exc:
        errors.append(f"市场资金流获取失败：{exc}")

    # 较昨日此时：用指数分钟成交额对比昨日同一时刻
    market_amount_same_time = None
    if market_amount is not None:
        try:
            market_amount_same_time = get_market_amount_same_time()
        except Exception:
            market_amount_same_time = None

    hsgt = None
    try:
        summary = get_hsgt_summary()
        if not summary.empty:
            north = summary[summary["资金方向"] == "北向"]
            south = summary[summary["资金方向"] == "南向"]
            # 汇总接口的净买额单位为亿元，统一换算为元
            north_net = float(north["成交净买额"].fillna(0).sum()) * 1e8
            south_net = float(south["成交净买额"].fillna(0).sum()) * 1e8

            def _sum_col(df_part, col):
                if df_part.empty or col not in df_part.columns:
                    return None
                vals = pd.to_numeric(df_part[col], errors="coerce").fillna(0)
                total = int(vals.sum())
                return total

            north_up = _sum_col(north, "上涨数")
            north_flat = _sum_col(north, "持平数")
            north_down = _sum_col(north, "下跌数")
            north_total = sum(
                x for x in (north_up, north_flat, north_down) if x is not None
            )
            if north_total <= 0:
                north_up = north_flat = north_down = None
            hsgt = {
                "north_net": north_net,
                "north_disclosed": north_net != 0,
                "north_up": north_up,
                "north_flat": north_flat,
                "north_down": north_down,
                "south_net": south_net,
            }
    except Exception as exc:
        errors.append(f"沪深港通资金流获取失败：{exc}")

    main_flow = collect_main_fund_tiers()

    # 全市场总成交额较前日/近5日/近20日对比：记录今日总量，取历史记录计算
    market_amount_delta = None
    market_amount_vs_ma5 = None
    market_amount_vs_ma20 = None
    market_amount_pct20 = None
    if market_amount and market_amount > 0:
        today = dt.date.today().strftime("%Y-%m-%d")
        try:
            hist = db_log.get_recent_market_turnover(today, 20)
            db_log.save_market_turnover(today, market_amount)
            prev_amount = hist[0] if hist else None
            if prev_amount and prev_amount > 0:
                market_amount_delta = float(market_amount) - prev_amount
            if len(hist) >= 5:
                ma5 = sum(hist[:5]) / 5
                if ma5 > 0:
                    market_amount_vs_ma5 = (float(market_amount) / ma5 - 1) * 100
            if len(hist) >= 20:
                ma20 = sum(hist[:20]) / 20
                if ma20 > 0:
                    market_amount_vs_ma20 = (float(market_amount) / ma20 - 1) * 100
            if len(hist) >= 5:
                below = sum(1 for v in hist if float(v) < float(market_amount))
                market_amount_pct20 = below / len(hist) * 100
        except Exception as exc:
            errors.append(f"成交额历史记录失败：{exc}")

    # 市场情绪综合分 + 每日大盘/板块快照落盘 + 历史分位
    sentiment_snap = None
    if breadth:
        try:
            sentiment_snap = _sentiment_score(
                breadth, market_amount_vs_ma5, market_amount_vs_ma20,
                limit_stats, main_flow, market_amount,
            )
        except Exception:
            sentiment_snap = None
    dimension_history = {}
    sector_streaks = {}
    try:
        today_s = dt.date.today().strftime("%Y-%m-%d")
        now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        index_closes = {}
        if index_spot is not None and not index_spot.empty:
            for ic_code in ("000001", "399001", "399106", "399006", "000300", "000688"):
                irow = index_spot[index_spot["代码"] == ic_code]
                if not irow.empty:
                    iv = to_float(irow.iloc[0].get("最新价"))
                    if iv is not None:
                        index_closes[ic_code] = iv
        market_doc = {
            "updated_at": now_str,
            "sentiment_score": sentiment_snap["score"] if sentiment_snap else None,
            "sentiment_label": sentiment_snap["label"] if sentiment_snap else None,
            "up": breadth["up"] if breadth else None,
            "down": breadth["down"] if breadth else None,
            "flat": breadth["flat"] if breadth else None,
            "total": breadth["total"] if breadth else None,
            "market_amount": market_amount,
            "market_amount_delta": market_amount_delta,
            "market_amount_vs_ma5": market_amount_vs_ma5,
            "market_amount_vs_ma20": market_amount_vs_ma20,
            "market_amount_pct20": market_amount_pct20,
            "limit_up": limit_stats.get("limit_up") if limit_stats else None,
            "limit_down": limit_stats.get("limit_down") if limit_stats else None,
            "broken": limit_stats.get("broken") if limit_stats else None,
            "broken_rate": limit_stats.get("broken_rate") if limit_stats else None,
            "max_board": limit_stats.get("max_board") if limit_stats else None,
            "promote_ratio": limit_stats.get("promote_ratio") if limit_stats else None,
            "prev_limit_up_avg_chg": limit_stats.get("prev_limit_up_avg_chg") if limit_stats else None,
            "main_flow_net": main_flow.get("主力") if main_flow else None,
            "north_net": hsgt.get("north_net") if hsgt else None,
            "south_net": hsgt.get("south_net") if hsgt else None,
            "sh_close": index_closes.get("000001"),
            "sz_close": index_closes.get("399001") or index_closes.get("399106"),
            "cyb_close": index_closes.get("399006"),
            "hs300_close": index_closes.get("000300"),
            "index_closes_json": index_closes,
        }
        sector_rows = []
        if sector_rank is not None and not sector_rank.empty:
            for _, sr in sector_rank.iterrows():
                sector_rows.append({
                    "sector": sr.get("板块"),
                    "pct_chg": sr.get("涨跌幅"),
                    "net_inflow": sr.get("净流入"),
                    "amount": sr.get("成交额"),
                    "net_ratio": sr.get("净占比"),
                })
        if _is_trade_day(dt.date.today()):
            db_log.save_market_snapshot(today_s, market_doc, sector_rows)

        hist_rows = [
            row for row in db_log.get_market_snapshots(180)
            if str(row.get("trade_date") or "") < today_s
        ]

        def _pct_rank(cur_val, vals):
            try:
                cur = float(cur_val)
            except Exception:
                return None
            clean = []
            for v in vals:
                try:
                    fv = float(v)
                    if fv == fv:
                        clean.append(fv)
                except Exception:
                    pass
            if len(clean) < 3:
                return None
            below = sum(1 for x in clean if x < cur)
            return below / len(clean) * 100

        def _last_vals(key, n):
            return [r.get(key) for r in hist_rows[-n:] if r.get(key) is not None]

        cur_sent = sentiment_snap["score"] if sentiment_snap else None
        cur_board = limit_stats.get("max_board") if limit_stats else None
        dimension_history = {
            "sentiment_pct20": _pct_rank(cur_sent, _last_vals("sentiment_score", 20)),
            "sentiment_pct60": _pct_rank(cur_sent, _last_vals("sentiment_score", 60)),
            "max_board_pct20": _pct_rank(cur_board, _last_vals("max_board", 20)),
            "max_board_pct60": _pct_rank(cur_board, _last_vals("max_board", 60)),
            "volume_pct20": _pct_rank(market_amount, _last_vals("market_amount", 20)),
            "volume_pct60": _pct_rank(market_amount, _last_vals("market_amount", 60)),
            "samples": len(hist_rows),
        }
        if sector_rank is not None and not sector_rank.empty and "净流入" in sector_rank.columns:
            top_sec = sector_rank.sort_values("净流入", ascending=False).head(5)
            for _, sr_row in top_sec.iterrows():
                sname = str(sr_row.get("板块") or "")
                if not sname:
                    continue
                try:
                    sector_streaks[sname] = db_log.get_sector_streak(sname)["days"]
                except Exception:
                    pass
    except Exception as exc:
        errors.append(f"每日大盘快照保存失败：{exc}")

    return {
        "index_spot": index_spot,
        "global_spot": global_spot,
        "commodity_spot": commodity_spot,
        "hk_index_spot": hk_index_spot,
        "sector_rank": sector_rank,
        "limit_stats": limit_stats,
        "breadth": breadth,
        "breadth_source": breadth_source,
        "market_amount": market_amount,
        "market_amount_delta": market_amount_delta,
        "market_amount_vs_ma5": market_amount_vs_ma5,
        "market_amount_vs_ma20": market_amount_vs_ma20,
        "market_amount_pct20": market_amount_pct20,
        "market_amount_same_time": market_amount_same_time,
        "market_amount_sh": market_amount_sh,
        "market_amount_sz": market_amount_sz,
        "market_amount_bj": market_amount_bj,
        "flow_agg": flow_agg,
        "hsgt": hsgt,
        "main_flow": main_flow,
        "sentiment": sentiment_snap,
        "dimension_history": dimension_history,
        "sector_streaks": sector_streaks,
        "updated": dt.datetime.now(),
        "errors": errors,
    }


def _recent_prior_volumes(code: str, n: int = 5) -> list[float]:
    """最近 n 个交易日（不含今日）的成交量，新 -> 旧。"""
    today = dt.date.today()
    start = (today - dt.timedelta(days=20)).strftime("%Y%m%d")
    end = today.strftime("%Y%m%d")
    df = get_kline(code, "daily", start, end)
    if df is None or df.empty or "成交量" not in df.columns:
        return []
    dates = pd.to_datetime(df["日期"]).dt.date
    vols = pd.to_numeric(df["成交量"], errors="coerce")
    hist = vols[(dates < today) & vols.notna()]
    if hist.empty:
        return []
    return [float(v) for v in hist.tail(n).tolist()][::-1]


def _prev5_avg_volume(code: str) -> float | None:
    """最近 5 个交易日（不含今日）的平均成交量，用于量比计算。"""
    vols = _recent_prior_volumes(code, 5)
    return sum(vols) / len(vols) if vols else None


def _trading_minutes_elapsed(now: dt.datetime | None = None) -> int:
    """今日已交易分钟数（9:30-11:30、13:00-15:00，共 240 分钟）。"""
    now = now or dt.datetime.now()
    if now.weekday() >= 5:
        return 240
    t = now.time()
    if t < dt.time(9, 30):
        return 0
    if t <= dt.time(11, 30):
        start = now.replace(hour=9, minute=30, second=0, microsecond=0)
        return int((now - start).total_seconds() // 60) + 1
    if t < dt.time(13, 0):
        return 120
    if t <= dt.time(15, 0):
        start = now.replace(hour=13, minute=0, second=0, microsecond=0)
        return 120 + int((now - start).total_seconds() // 60) + 1
    return 240


def _volume_ratio(today_volume, prev5_avg, minutes_elapsed) -> float | None:
    """量比 = 今日每分钟均量 / 前 5 日每分钟均量（按 240 分钟/日折算）。"""
    if not today_volume or today_volume <= 0:
        return None
    if not prev5_avg or prev5_avg <= 0:
        return None
    if minutes_elapsed <= 0:
        return None
    return (today_volume / minutes_elapsed) / (prev5_avg / 240.0)


def collect_watch_snapshot(chart_type: str, period_label: str, range_label: str) -> dict:
    codes = tuple(st.session_state.get("watchlist", []))
    errors = []
    spot = pd.DataFrame()
    flow = pd.DataFrame()
    charts: dict[str, pd.DataFrame] = {}
    prev5_volume: dict[str, float | None] = {}
    prev_day_volume: dict[str, float | None] = {}
    market_cap: dict = {}
    main_net: dict = {}
    if codes:
        try:
            spot = get_a_spot()
        except Exception as exc:
            errors.append(f"个股快照获取失败：{exc}")
        try:
            flow = get_fund_flow()
        except Exception as exc:
            errors.append(f"资金流数据获取失败：{exc}")
        try:
            market_cap, main_net, _ = get_tencent_metrics()
        except Exception:
            market_cap, main_net = {}, {}
        for code in codes:
            try:
                if chart_type == "分时":
                    charts[code] = get_intraday(code)
                else:
                    charts[code] = load_kline(code, period_label, range_label)
            except Exception as exc:
                charts[code] = pd.DataFrame()
                errors.append(f"{code} 图表获取失败：{exc}")
            try:
                vols = _recent_prior_volumes(code, 5)
                prev5_volume[code] = sum(vols) / len(vols) if vols else None
                prev_day_volume[code] = vols[0] if vols else None
            except Exception:
                prev5_volume[code] = None
                prev_day_volume[code] = None
    return {
        "key": (codes, chart_type, period_label, range_label),
        "spot": spot,
        "flow": flow,
        "charts": charts,
        "prev5_volume": prev5_volume,
        "prev_day_volume": prev_day_volume,
        "market_cap": market_cap,
        "main_net": main_net,
        "updated": dt.datetime.now(),
        "errors": errors,
    }


def ensure_watch_snapshot(chart_type: str, period_label: str, range_label: str) -> None:
    key = (
        tuple(st.session_state.get("watchlist", [])),
        chart_type, period_label, range_label,
    )
    snapshot = st.session_state.get("watch_snapshot")
    if snapshot is None or snapshot.get("key") != key:
        st.session_state["watch_snapshot"] = collect_watch_snapshot(
            chart_type, period_label, range_label
        )


def _log_signal_entries(entries: list[dict]) -> None:
    """按「信号」口径打印日志：策略信号价 + 信号数量（未开启模拟交易时使用）。"""
    for e in entries:
        price = to_float(e.get("price"))
        price_txt = f"{price:.2f}" if price is not None else "--"
        add_log(
            strategies.format_signal_log(
                e["strategy"], e["stock"], e["action"], price_txt,
                int(e.get("quantity") or 0), e["time"], e["date"],
                e.get("source", SOURCE_LIVE),
            ),
            level="trade",
            color=strategies.STRATEGY_COLORS.get(e["strategy"]),
        )


def _log_paper_results(entries: list[dict], results: list[dict]) -> None:
    """按「真实成交」口径打印日志：已成交用实际价/量，被跳过的标注原因。"""
    result_map = {(r.get("strategy"), r.get("code")): r for r in results}
    for e in entries:
        color = strategies.STRATEGY_COLORS.get(e["strategy"])
        result = result_map.get((e["strategy"], e["code"]))
        if result and "price" in result:
            add_log(
                strategies.format_signal_log(
                    e["strategy"], e["stock"], e["action"],
                    f"{float(result['price']):.2f}", int(result["quantity"]),
                    e["time"], e["date"], e.get("source", SOURCE_LIVE),
                ),
                level="trade", color=color,
            )
        elif result and result.get("skip"):
            price = to_float(e.get("price"))
            price_txt = f"{price:.2f}" if price is not None else "--"
            add_log(
                strategies.format_signal_log(
                    e["strategy"], e["stock"], e["action"], price_txt,
                    int(e.get("quantity") or 0), e["time"], e["date"],
                    e.get("source", SOURCE_LIVE),
                ) + f"（未成交：{result['skip']}）",
                level="trade", color=color,
            )
        else:
            price = to_float(e.get("price"))
            price_txt = f"{price:.2f}" if price is not None else "--"
            add_log(
                strategies.format_signal_log(
                    e["strategy"], e["stock"], e["action"], price_txt,
                    int(e.get("quantity") or 0), e["time"], e["date"],
                    e.get("source", SOURCE_LIVE),
                ),
                level="trade", color=color,
            )


def _persist_trade_logs(entries: list[dict]) -> None:
    """把交易记录写入 Excel/SQLite「交易数据」（同键去重）。"""
    if not entries:
        return
    try:
        excel_log.append_trade_logs(entries, dedupe=True)
    except Exception as exc:
        add_log(f"Excel 交易日志写入失败：{exc}", "debug")
    try:
        db_log.append_trade_logs(entries, dedupe=True)
    except Exception as exc:
        add_log(f"SQLite 交易日志写入失败：{exc}", "debug")


def _fills_from_results(entries: list[dict], results: list[dict]) -> list[dict]:
    """从执行结果提取「真实成交」，用实际价格与数量替换信号值。"""
    result_map = {(r.get("strategy"), r.get("code")): r for r in results}
    fills = []
    for e in entries:
        result = result_map.get((e["strategy"], e["code"]))
        if result and "price" in result:
            fills.append({
                "strategy": e["strategy"],
                "stock": e["stock"],
                "action": e["action"],
                "price": float(result["price"]),
                "quantity": int(result["quantity"]),
                "time": e["time"],
                "date": e["date"],
                "source": e.get("source", SOURCE_LIVE),
            })
    return fills


def run_enabled_strategies(snapshot: dict) -> None:
    """对已勾选的策略实时计算自选股信号，命中后写入系统日志（带策略专属颜色）。

    仅在 A 股交易时段内产生实时信号；收盘后不再生成“实时”交易记录（历史信号
    请使用「盘点数据」回放）。
    """
    if not is_trading_time():
        return
    codes = list(st.session_state.get("watchlist", []))
    if not codes:
        return
    spot = snapshot.get("spot", pd.DataFrame())
    names = {}
    if not spot.empty:
        names = dict(zip(spot["代码"].astype(str), spot["名称"].astype(str)))
    seen = st.session_state.setdefault("strategy_signal_keys", set())
    trade_entries = []
    enabled = set(selected_strategies())
    if not enabled:
        return

    ai_enabled = AI_STRATEGY_NAME in enabled
    ai_cfg = _ai_exec_config() if ai_enabled else {}
    ai_conf_threshold = _ai_settings()[1] if ai_enabled else 0.6
    ai_sentiment = None
    if ai_enabled and ai_cfg.get("regime_filter"):
        idx_snap = st.session_state.get("index_snapshot") or {}
        if idx_snap:
            try:
                ai_sentiment = _sentiment_score(
                    idx_snap.get("breadth"),
                    idx_snap.get("market_amount_vs_ma5"),
                    idx_snap.get("market_amount_vs_ma20"),
                    idx_snap.get("limit_stats"),
                    idx_snap.get("main_flow"),
                    idx_snap.get("market_amount"),
                )
            except Exception:
                ai_sentiment = None
    spot_prices = {}
    if not spot.empty and "最新价" in spot.columns:
        for ck, pv in zip(
            spot["代码"].astype(str),
            pd.to_numeric(spot["最新价"], errors="coerce"),
        ):
            if pd.notna(pv) and pv > 0:
                spot_prices[str(ck)] = float(pv)

    ai_today_count = 0
    ai_account = None
    ai_positions = {}
    ai_equity = 0.0
    ai_positions_value = 0.0
    ai_held_codes = set()
    ai_industry_value = {}
    ai_industry_codes = {}
    ai_concept_value = {}
    ai_concept_codes = {}
    ai_drawdown_pct = None
    ai_daily_loss_pct = None
    ai_consecutive_losses = 0
    ai_last_loss_dt = None
    if ai_enabled:
        try:
            _today = dt.datetime.now().strftime("%Y-%m-%d")
            ai_today_count = int(
                paper_db.count_orders(
                    paper_db.MODE_LIVE, AI_STRATEGY_NAME, _today
                )
            )
        except Exception:
            ai_today_count = 0
        try:
            ai_account = paper_db.get_account(
                paper_db.MODE_LIVE, AI_STRATEGY_NAME
            )
        except Exception:
            ai_account = None
        try:
            ai_positions = {
                str(p.get("code")): p
                for p in paper_db.get_positions(
                    paper_db.MODE_LIVE, AI_STRATEGY_NAME
                )
            }
        except Exception:
            ai_positions = {}
        try:
            cash0 = float(ai_account.get("cash") or 0) if ai_account else 0.0
            try:
                settings_ai = paper_db.get_settings()
            except Exception:
                settings_ai = {}
            ai_initial_asset = float(
                (ai_account.get("initial_asset") if ai_account else None)
                or settings_ai.get("initial_cash") or 0
            )
            for pcode, p in ai_positions.items():
                try:
                    qty_p = int(p.get("quantity") or 0)
                except Exception:
                    qty_p = 0
                if qty_p <= 0:
                    continue
                ai_held_codes.add(str(pcode))
                pp = spot_prices.get(str(pcode)) or float(
                    p.get("last_price") or p.get("avg_cost") or 0
                )
                val = qty_p * pp
                ai_positions_value += val
                p_stock = str(p.get("stock") or names.get(str(pcode), str(pcode)))
                ind_p = news_context.get_stock_industry(str(pcode), p_stock)
                if ind_p and ind_p != "未知行业":
                    ai_industry_value[ind_p] = (
                        ai_industry_value.get(ind_p, 0.0) + val
                    )
                    ai_industry_codes.setdefault(ind_p, set()).add(str(pcode))
                for cp in _ai_specific_concepts(str(pcode)):
                    ai_concept_value[cp] = ai_concept_value.get(cp, 0.0) + val
                    ai_concept_codes.setdefault(cp, set()).add(str(pcode))
            ai_equity = cash0 + ai_positions_value
            if ai_equity <= 0:
                ai_equity = ai_initial_asset
            try:
                eq_hist = paper_db.get_equity_history(
                    paper_db.MODE_LIVE, AI_STRATEGY_NAME
                )
            except Exception:
                eq_hist = []
            peak_vals = [ai_initial_asset, ai_equity]
            for row in eq_hist:
                try:
                    peak_vals.append(float(row.get("total_asset") or 0))
                except Exception:
                    pass
            peak_eq = max([v for v in peak_vals if v and v > 0], default=0.0)
            if peak_eq > 0 and ai_equity > 0:
                ai_drawdown_pct = max(
                    (peak_eq - ai_equity) / peak_eq * 100, 0.0
                )
            today_s = dt.date.today().strftime("%Y-%m-%d")
            prev_assets = []
            for row in eq_hist:
                d_s = str(row.get("trade_date") or "")
                if d_s and d_s < today_s:
                    try:
                        prev_assets.append(float(row.get("total_asset") or 0))
                    except Exception:
                        pass
            prev_equity = prev_assets[-1] if prev_assets else ai_initial_asset
            if prev_equity and prev_equity > 0 and ai_equity > 0:
                ai_daily_loss_pct = (ai_equity / prev_equity - 1) * 100
            try:
                sells = paper_db.get_recent_sell_orders(
                    paper_db.MODE_LIVE, AI_STRATEGY_NAME, 30
                )
            except Exception:
                sells = []
            for srow in sells:
                try:
                    rp = float(srow.get("realized_pnl") or 0)
                except Exception:
                    rp = 0.0
                if rp < 0:
                    ai_consecutive_losses += 1
                    if ai_last_loss_dt is None:
                        try:
                            ai_last_loss_dt = dt.datetime.strptime(
                                str(srow.get("created_at") or ""),
                                "%Y-%m-%d %H:%M:%S",
                            )
                        except Exception:
                            ai_last_loss_dt = None
                else:
                    break
        except Exception:
            pass

    for strategy, signal_fn in STRATEGY_RUNNERS.items():
        if strategy not in enabled:
            continue
        ordered_codes = list(codes)
        if strategy == AI_STRATEGY_NAME:
            try:
                scored_codes = []
                for _c in codes:
                    try:
                        _daily = load_kline(_c, "日K", "6个月")
                        _det = strategy_ai.ai_signal_detail(_daily, code=_c)
                    except Exception:
                        continue
                    if not isinstance(_det, dict) or _daily is None or _daily.empty:
                        continue
                    _act = _det.get("action")
                    if _act == "卖":
                        scored_codes.append((0, 0.0, _c))
                    elif _act == "买":
                        _nm = names.get(_c, _c)
                        try:
                            _ind = news_context.get_stock_industry(_c, _nm)
                        except Exception:
                            _ind = ""
                        _cs = _ai_specific_concepts(_c)
                        _sc = _ai_signal_score(_det, _daily, _ind, _cs)
                        if _sc < 0:
                            continue
                        scored_codes.append((1, -_sc, _c))
                if scored_codes:
                    scored_codes.sort()
                    ordered_codes = [x[2] for x in scored_codes]
            except Exception:
                ordered_codes = list(codes)
        for code in ordered_codes:
            ai_detail = None
            try:
                daily = load_kline(code, "日K", "6个月")
                if strategy == AI_STRATEGY_NAME:
                    ai_detail = strategy_ai.ai_signal_detail(daily, code=code)
                    action = (
                        ai_detail.get("action")
                        if isinstance(ai_detail, dict) else None
                    )
                else:
                    action = signal_fn(daily)
            except Exception:
                continue
            if action is None or daily.empty:
                continue
            bar_date = pd.to_datetime(daily["日期"].iloc[-1]).strftime("%Y-%m-%d")
            signal_key = f"{strategy}-{code}-{action}-{bar_date}"
            if signal_key in seen:
                continue

            ai_qty_override = None
            use_entry_qty = False
            ai_entry_risk = {}
            entry_industry = ""
            entry_concepts = []
            entry_buy_value = 0.0
            if strategy == AI_STRATEGY_NAME and isinstance(ai_detail, dict):
                code_name = names.get(code, code)
                # 实时价（优先快照最新价，否则日K收盘）
                spot_px = None
                if not spot.empty and "最新价" in spot.columns:
                    sr = spot[spot["代码"].astype(str) == code]
                    if not sr.empty:
                        spot_px = to_float(sr.iloc[0].get("最新价"))
                if not spot_px:
                    spot_px = to_float(daily["收盘"].iloc[-1])

                # 价格漂移校验：相对建议生成时参考价偏离过大则视为过期信号
                drift_limit = float(ai_cfg.get("price_drift_pct", 3.0) or 0)
                ref_price = to_float(ai_detail.get("ref_price"))
                if (
                    drift_limit > 0
                    and ref_price and ref_price > 0
                    and spot_px and spot_px > 0
                ):
                    drift_pct = abs(spot_px / ref_price - 1) * 100
                    if drift_pct > drift_limit:
                        _log_ai_exec_note(
                            code, code_name, action,
                            f"价格偏离参考价 {drift_pct:.1f}% > {drift_limit:.1f}%，信号视为过期",
                        )
                        continue

                # 止损/失效价
                raw_stop = ai_detail.get("stop_loss")
                if raw_stop is None:
                    raw_stop = ai_detail.get("support")
                stop_val = to_float(raw_stop)
                if (
                    action == "买"
                    and stop_val is not None
                    and stop_val > 0
                    and spot_px and spot_px <= stop_val
                ):
                    _log_ai_exec_note(
                        code, code_name, action,
                        f"现价 {spot_px:.2f} 已跌破止损/失效价 {stop_val:.2f}，建议失效",
                    )
                    continue  # 买入建议已跌破止损/失效价

                # risk_flags 执行端硬约束（高等级禁止买入，其他风险仓位减半）
                risk_block = False
                risk_scale = 1.0
                risk_flags_val = []
                for fl_src in (
                    ai_detail.get("risk_flags") or [],
                    ai_detail.get("rule_risk_flags") or [],
                ):
                    for fl in fl_src:
                        if str(fl) not in risk_flags_val:
                            risk_flags_val.append(str(fl))
                try:
                    for _lf in _rule_risk_flags_for_code(code, code_name):
                        if str(_lf) not in risk_flags_val:
                            risk_flags_val.append(str(_lf))
                except Exception:
                    pass
                if ai_cfg.get("risk_flag_block", True):
                    risk_block, risk_scale = _ai_risk_flag_effect(risk_flags_val)
                if action == "买" and risk_block:
                    flags_txt = "、".join(str(x) for x in risk_flags_val) or "-"
                    _log_ai_exec_note(
                        code, code_name, action,
                        f"risk_flags 硬约束禁止买入：{flags_txt}",
                    )
                    try:
                        _send_ai_notification(
                            "规则风险禁止买入",
                            f"{code} {code_name}：{flags_txt}",
                            key=f"ai_rule_block_{code}", cooldown_sec=3600,
                        )
                    except Exception:
                        pass
                    continue
                if action == "买" and risk_scale < 1:
                    flags_txt = "、".join(str(x) for x in risk_flags_val) or "-"
                    _log_ai_exec_note(
                        code, code_name, action,
                        f"命中风险项，买入仓位减半：{flags_txt}",
                    )

                # 9.1 每日最大交易次数
                max_daily = int(ai_cfg.get("max_daily_trades") or 0)
                if max_daily > 0 and ai_today_count >= max_daily:
                    _log_ai_exec_note(
                        code, code_name, action,
                        f"达到每日最大交易次数 {max_daily}",
                    )
                    continue
                # 9.2 同一股票反向信号冷却（冷却期内不反向）
                cool_min = int(ai_cfg.get("flip_cooldown_min") or 0)
                if cool_min > 0:
                    try:
                        last_order = paper_db.get_last_order(
                            paper_db.MODE_LIVE, AI_STRATEGY_NAME, code
                        )
                        if last_order and last_order.get("action") != action:
                            created = str(last_order.get("created_at") or "")
                            try:
                                last_dt = dt.datetime.strptime(
                                    created, "%Y-%m-%d %H:%M:%S"
                                )
                            except Exception:
                                last_dt = None
                            if (
                                last_dt
                                and (dt.datetime.now() - last_dt).total_seconds()
                                < cool_min * 60
                            ):
                                _log_ai_exec_note(
                                    code, code_name, action,
                                    f"反向信号冷却中（上次 {last_order.get('action')} 于 "
                                    f"{created or '--'}）",
                                )
                                continue
                    except Exception:
                        pass
                # 9.3 情绪极端过滤：极端低迷/过热暂停买入，只允许卖出/减仓
                regime_scale = 1.0
                if ai_cfg.get("regime_filter") and ai_sentiment and action == "买":
                    sc = int(ai_sentiment.get("score", 50))
                    if sc <= 25 or sc >= 80:
                        _log_ai_exec_note(
                            code, code_name, action,
                            f"市场情绪分 {sc} 极端（≤25或≥80），暂停买入",
                        )
                        continue
                    if sc <= 35 or sc >= 75:
                        regime_scale = 0.5

                # 9.4 / 10 / 账户级风控：回撤熔断、当日亏损、连亏冷却、风险收益比、总仓位/行业/概念集中度
                if action == "买":
                    px = spot_px
                    if not px or px <= 0:
                        _log_ai_exec_note(code, code_name, action, "无有效价格")
                        continue

                    # 账户回撤熔断
                    max_dd = float(ai_cfg.get("max_drawdown_pct", 0) or 0)
                    if (
                        max_dd > 0
                        and ai_drawdown_pct is not None
                        and ai_drawdown_pct >= max_dd
                    ):
                        _log_ai_exec_note(
                            code, code_name, action,
                            f"账户回撤 {ai_drawdown_pct:.1f}% ≥ 熔断阈值 {max_dd:.1f}%，暂停开仓",
                        )
                        try:
                            _send_ai_notification(
                                "账户回撤熔断",
                                f"AI账户回撤 {ai_drawdown_pct:.1f}% ≥ {max_dd:.1f}%，暂停开仓",
                                key="ai_drawdown_guard", cooldown_sec=1800,
                            )
                        except Exception:
                            pass
                        continue
                    # 当日亏损熔断
                    max_daily_loss = float(ai_cfg.get("max_daily_loss_pct", 0) or 0)
                    if (
                        max_daily_loss > 0
                        and ai_daily_loss_pct is not None
                        and ai_daily_loss_pct <= -max_daily_loss
                    ):
                        _log_ai_exec_note(
                            code, code_name, action,
                            f"当日亏损 {ai_daily_loss_pct:.1f}% 达到熔断阈值 "
                            f"-{max_daily_loss:.1f}%，暂停开仓",
                        )
                        try:
                            _send_ai_notification(
                                "当日亏损熔断",
                                f"AI账户当日亏损 {ai_daily_loss_pct:.1f}% 达到熔断阈值 "
                                f"-{max_daily_loss:.1f}%，暂停开仓",
                                key="ai_daily_loss_guard", cooldown_sec=1800,
                            )
                        except Exception:
                            pass
                        continue
                    # 连亏冷却
                    loss_scale = 1.0
                    n_loss = int(ai_cfg.get("consecutive_loss_n", 0) or 0)
                    if n_loss > 0 and ai_consecutive_losses >= n_loss:
                        cool_loss = int(ai_cfg.get("loss_cooldown_min", 0) or 0)
                        if cool_loss > 0 and ai_last_loss_dt is not None:
                            elapsed_loss = (
                                dt.datetime.now() - ai_last_loss_dt
                            ).total_seconds()
                            if elapsed_loss < cool_loss * 60:
                                remain_loss = int(
                                    (cool_loss * 60 - elapsed_loss) // 60
                                ) + 1
                                _log_ai_exec_note(
                                    code, code_name, action,
                                    f"连续亏损 {ai_consecutive_losses} 笔，"
                                    f"冷却中（约剩余 {remain_loss} 分钟）",
                                )
                                try:
                                    _send_ai_notification(
                                        "连亏冷却",
                                        f"AI账户连续亏损 {ai_consecutive_losses} 笔，"
                                        f"冷却中约剩余 {remain_loss} 分钟",
                                        key="ai_loss_cooldown", cooldown_sec=1800,
                                    )
                                except Exception:
                                    pass
                                continue
                        loss_scale = float(
                            ai_cfg.get("loss_size_factor", 0.5) or 0.5
                        )
                        _log_ai_exec_note(
                            code, code_name, action,
                            f"连续亏损 {ai_consecutive_losses} 笔，仓位 × {loss_scale:.1f}",
                        )
                    risk_scale = risk_scale * loss_scale

                    # 风险收益比过滤
                    min_rr = float(ai_cfg.get("min_risk_reward", 0) or 0)
                    tp_val_rr = to_float(ai_detail.get("resistance"))
                    if (
                        min_rr > 0
                        and stop_val is not None and stop_val > 0
                        and stop_val < px
                        and tp_val_rr is not None and tp_val_rr > px
                    ):
                        rr_val = (tp_val_rr - px) / (px - stop_val)
                        if rr_val < min_rr:
                            _log_ai_exec_note(
                                code, code_name, action,
                                f"风险收益比 {rr_val:.2f} < 最小要求 {min_rr:.2f}"
                                f"（压力 {tp_val_rr:.2f}/止损 {stop_val:.2f}）",
                            )
                            continue

                    try:
                        settings_now = paper_db.get_settings()
                    except Exception:
                        settings_now = {}
                    cash_now = (
                        float(ai_account.get("cash") or 0)
                        if ai_account else 0.0
                    )
                    equity = ai_equity
                    if equity <= 0:
                        equity = cash_now + ai_positions_value
                    if equity <= 0:
                        equity = float(settings_now.get("initial_cash") or 0)
                    if equity <= 0:
                        continue
                    cur_pos = ai_positions.get(str(code))
                    cur_val = 0.0
                    if cur_pos:
                        try:
                            cur_qty = float(cur_pos.get("quantity") or 0)
                            cur_px = spot_prices.get(str(code)) or float(
                                cur_pos.get("last_price")
                                or cur_pos.get("avg_cost") or 0
                            )
                            cur_val = cur_qty * cur_px
                        except Exception:
                            cur_val = 0.0
                    max_val = float(ai_cfg.get("max_position_pct", 0.25)) * equity
                    room = max_val - cur_val
                    if room < px * 100:
                        _log_ai_exec_note(
                            code, code_name, action,
                            "单股仓位已达上限或剩余空间不足100股",
                        )
                        continue

                    # 行业/概念集中度（数量上限 + 市值占比上限）
                    ind_name = ""
                    try:
                        ind_name = news_context.get_stock_industry(code, code_name)
                    except Exception:
                        ind_name = ""
                    if not ind_name or ind_name == "未知行业":
                        ind_name = ""
                    cand_concepts = _ai_specific_concepts(code)
                    is_new_pos = str(code) not in ai_held_codes
                    max_ind_cnt = int(ai_cfg.get("max_industry_count", 0) or 0)
                    if ind_name and max_ind_cnt > 0 and is_new_pos:
                        if len(ai_industry_codes.get(ind_name, set())) >= max_ind_cnt:
                            _log_ai_exec_note(
                                code, code_name, action,
                                f"行业[{ind_name}]持仓数量已达上限 {max_ind_cnt} 只",
                            )
                            continue
                    max_con_cnt = int(ai_cfg.get("max_concept_count", 0) or 0)
                    if max_con_cnt > 0 and is_new_pos:
                        hit_concept = None
                        for cname in cand_concepts:
                            if len(ai_concept_codes.get(cname, set())) >= max_con_cnt:
                                hit_concept = cname
                                break
                        if hit_concept:
                            _log_ai_exec_note(
                                code, code_name, action,
                                f"概念[{hit_concept}]持仓数量已达上限 {max_con_cnt} 只",
                            )
                            continue
                    total_cap_pct = float(
                        ai_cfg.get("max_total_position_pct", 1.0) or 1.0
                    )
                    total_room = max(
                        0.0, total_cap_pct * equity - ai_positions_value
                    )
                    ind_room = float("inf")
                    ind_cap_pct = float(ai_cfg.get("max_industry_pct", 0) or 0)
                    if ind_name and ind_cap_pct > 0:
                        ind_room = max(
                            0.0,
                            ind_cap_pct * equity
                            - ai_industry_value.get(ind_name, 0.0),
                        )
                    con_room = float("inf")
                    con_cap_pct = float(ai_cfg.get("max_concept_pct", 0) or 0)
                    if cand_concepts and con_cap_pct > 0:
                        con_room = min(
                            max(
                                0.0,
                                con_cap_pct * equity
                                - ai_concept_value.get(c, 0.0),
                            )
                            for c in cand_concepts
                        )
                    alloc_room = min(room, total_room, ind_room, con_room)
                    if alloc_room < px * 100:
                        _log_ai_exec_note(
                            code, code_name, action,
                            "受单股/总仓位/行业/概念上限约束，剩余可用空间不足100股",
                        )
                        continue

                    strength_scale = 1.0
                    try:
                        weak_parts = []
                        _ind_st = _industry_strength_from_mem(ind_name)
                        if _ind_st:
                            _i5s = _ind_st.get("chg5")
                            _i20s = _ind_st.get("chg20")
                            if (
                                _i5s is not None and _i20s is not None
                                and _i5s < 0 and _i20s < 0
                            ):
                                weak_parts.append(f"行业[{ind_name}]近5/20日双弱")
                        _con_st = _concept_strength_from_mem(cand_concepts)
                        if _con_st:
                            _c5s = _con_st.get("chg5")
                            _c20s = _con_st.get("chg20")
                            if (
                                _c5s is not None and _c20s is not None
                                and _c5s < 0 and _c20s < 0
                            ):
                                weak_parts.append(
                                    f"概念[{_con_st.get('name', '')}]近5/20日双弱"
                                )
                        if weak_parts:
                            strength_scale = 0.5
                            _log_ai_exec_note(
                                code, code_name, action,
                                "行业/概念强度双弱，仓位减半："
                                + "、".join(weak_parts),
                            )
                    except Exception:
                        pass
                    risk_scale = risk_scale * strength_scale

                    if ai_cfg.get("dynamic_sizing"):
                        conf = float(ai_detail.get("confidence") or 0)
                        if ai_conf_threshold < 1:
                            conf_scale = (
                                0.5 + (conf - ai_conf_threshold)
                                / (1 - ai_conf_threshold)
                            )
                        else:
                            conf_scale = 1.0
                        conf_scale = min(max(conf_scale, 0.4), 1.5)
                        vol_scale = 1.0
                        try:
                            rets = (
                                pd.to_numeric(daily["收盘"], errors="coerce")
                                .pct_change().tail(20).dropna()
                            )
                            if len(rets) >= 10:
                                vol = float(
                                    rets.std(ddof=0) * np.sqrt(252) * 100
                                )
                                if vol > 0:
                                    vol_scale = min(max(35.0 / vol, 0.4), 1.2)
                        except Exception:
                            pass
                        target_pct = (
                            float(ai_cfg.get("base_position_pct", 0.10))
                            * conf_scale * vol_scale * regime_scale * risk_scale
                        )
                        cash_cap = (
                            cash_now * 0.98 if cash_now > 0
                            else target_pct * equity
                        )
                        target_amt = min(target_pct * equity, alloc_room, cash_cap)
                        qty = int(target_amt / px / 100) * 100
                    else:
                        qty = int(settings_now.get("buy_qty") or 500) // 100 * 100
                        qty = min(qty, int(alloc_room / px / 100) * 100)
                        if cash_now > 0:
                            qty = min(qty, int(cash_now * 0.98 / px / 100) * 100)
                        if risk_scale < 1:
                            qty = int(qty * risk_scale // 100) * 100
                    risk_pct_cfg = float(
                        ai_cfg.get("risk_per_trade_pct", 0) or 0
                    )
                    if (
                        risk_pct_cfg > 0
                        and stop_val is not None
                        and 0 < stop_val < px
                    ):
                        stop_dist = px - stop_val
                        if stop_dist > 0:
                            risk_qty = int(
                                (equity * risk_pct_cfg / 100.0)
                                / stop_dist / 100
                            ) * 100
                            if risk_qty < qty:
                                if risk_qty < 100:
                                    _log_ai_exec_note(
                                        code, code_name, action,
                                        f"风险预算仓位不足100股（单笔风险"
                                        f"{risk_pct_cfg:.1f}%，止损距离{stop_dist:.2f}）",
                                    )
                                    continue
                                qty = risk_qty
                    if qty < 100:
                        _log_ai_exec_note(
                            code, code_name, action,
                            f"目标仓位/现金不足100股（qty={qty}）",
                        )
                        continue
                    ai_qty_override = qty
                    use_entry_qty = True
                    entry_industry = ind_name
                    entry_concepts = cand_concepts
                    entry_buy_value = float(px) * int(qty)
                    # 止损/止盈/周期等风控字段（供持仓自动风控使用）
                    tp_val = to_float(ai_detail.get("resistance"))
                    if stop_val is not None and stop_val > 0 and stop_val < px:
                        ai_entry_risk["stop_loss"] = float(stop_val)
                    if tp_val is not None and tp_val > 0 and tp_val > px:
                        ai_entry_risk["take_profit"] = float(tp_val)
                    ai_entry_risk["advice_price"] = float(px)
                    ai_entry_risk["advice_horizon"] = str(
                        ai_detail.get("horizon") or ""
                    )
                    ai_entry_risk["advice_date"] = dt.datetime.now().strftime(
                        "%Y-%m-%d"
                    )

            seen.add(signal_key)
            now_dt = dt.datetime.now()
            now = now_dt.strftime("%H:%M:%S")
            trade_date = now_dt.strftime("%Y-%m-%d")
            stock_name = names.get(code, code)
            logged_keys = st.session_state.setdefault("logged_trade_keys", set())
            trade_key = (strategy, stock_name, action, trade_date, SOURCE_LIVE)
            if trade_key in logged_keys:
                continue
            logged_keys.add(trade_key)
            price = to_float(daily["收盘"].iloc[-1])
            if price is not None:
                prev_close_value = None
                if not spot.empty and "昨收" in spot.columns:
                    spot_row = spot[spot["代码"].astype(str) == code]
                    if not spot_row.empty:
                        prev_close_value = to_float(spot_row.iloc[0].get("昨收"))
                entry = {
                    "strategy": strategy,
                    "code": code,
                    "prev_close": prev_close_value,
                    "stock": stock_name,
                    "action": action,
                    "price": price,
                    "quantity": ai_qty_override if use_entry_qty else SIGNAL_QUANTITY,
                    "time": now,
                    "date": trade_date,
                    "source": SOURCE_LIVE,
                }
                if strategy == AI_STRATEGY_NAME:
                    entry["use_entry_qty"] = bool(use_entry_qty)
                    if isinstance(ai_detail, dict):
                        entry["confidence"] = ai_detail.get("confidence")
                        entry["horizon"] = ai_detail.get("horizon")
                        entry["risk_flags"] = ai_detail.get("risk_flags") or []
                    entry.update(ai_entry_risk)
                    ai_today_count += 1
                    if action == "买" and use_entry_qty and ai_qty_override:
                        buy_val = entry_buy_value or float(price) * int(ai_qty_override)
                        ai_positions_value += buy_val
                        if entry_industry:
                            ai_industry_value[entry_industry] = (
                                ai_industry_value.get(entry_industry, 0.0) + buy_val
                            )
                            ai_industry_codes.setdefault(
                                entry_industry, set()
                            ).add(str(code))
                        for cname in entry_concepts:
                            ai_concept_value[cname] = (
                                ai_concept_value.get(cname, 0.0) + buy_val
                            )
                            ai_concept_codes.setdefault(cname, set()).add(str(code))
                        ai_held_codes.add(str(code))
                    if ai_account is not None and use_entry_qty and ai_qty_override:
                        try:
                            ai_account = dict(ai_account)
                            ai_account["cash"] = max(
                                float(ai_account.get("cash") or 0)
                                - price * ai_qty_override,
                                0.0,
                            )
                        except Exception:
                            pass
                trade_entries.append(entry)

    if trade_entries:
        if st.session_state.get("sim_running"):
            price_map = {}
            if not spot.empty and "最新价" in spot.columns:
                for code_key, price in zip(
                    spot["代码"].astype(str),
                    pd.to_numeric(spot["最新价"], errors="coerce"),
                ):
                    if pd.notna(price) and price > 0:
                        price_map[str(code_key)] = float(price)
            try:
                results = paper_db.execute_signals(
                    paper_db.MODE_LIVE, trade_entries, price_map
                )
            except Exception as exc:
                add_log(f"实时模拟交易失败：{exc}", "debug")
                results = None
            if results is None:
                # 执行失败：退回信号口径（信号值入库 + 信号日志）
                _persist_trade_logs(trade_entries)
                _log_signal_entries(trade_entries)
            else:
                # 交易数据只落真实成交（实际价/量），系统日志同步打印成交或跳过原因
                _persist_trade_logs(_fills_from_results(trade_entries, results))
                _log_paper_results(trade_entries, results)
        else:
            # 未开启模拟交易：交易数据与日志均为信号口径
            _persist_trade_logs(trade_entries)
            _log_signal_entries(trade_entries)


def run_ai_position_guards(snapshot: dict) -> None:
    """AI建议持仓自动风控：止损/失效价、压力位部分止盈、到期时间止损。"""
    if not is_trading_time():
        return
    if not st.session_state.get("sim_running"):
        return
    if AI_STRATEGY_NAME not in selected_strategies():
        return
    spot = snapshot.get("spot", pd.DataFrame())
    if spot is None or spot.empty:
        return
    price_map = {}
    if "最新价" in spot.columns:
        for ck, pv in zip(
            spot["代码"].astype(str),
            pd.to_numeric(spot["最新价"], errors="coerce"),
        ):
            if pd.notna(pv) and pv > 0:
                price_map[str(ck)] = float(pv)
    name_map = {}
    if "名称" in spot.columns:
        name_map = dict(zip(spot["代码"].astype(str), spot["名称"].astype(str)))
    try:
        positions = paper_db.get_positions(paper_db.MODE_LIVE, AI_STRATEGY_NAME)
    except Exception:
        return
    if not positions:
        return
    ai_cfg = _ai_exec_config()
    take_profit_ratio = float(ai_cfg.get("take_profit_pct", 0.5) or 0.5)
    time_stop_on = bool(ai_cfg.get("time_stop", True))
    now_dt = dt.datetime.now()
    now = now_dt.strftime("%H:%M:%S")
    trade_date = now_dt.strftime("%Y-%m-%d")
    entries = []
    for p in positions:
        code = str(p.get("code") or "")
        if not code:
            continue
        qty = int(p.get("quantity") or 0)
        available = int(p.get("available") or 0)
        if qty <= 0 or available <= 0:
            continue
        price = price_map.get(code)
        if not price or price <= 0:
            continue
        stop_loss = to_float(p.get("stop_loss"))
        take_profit = to_float(p.get("take_profit"))
        guard_kind = None
        guard_reason = None
        sell_qty = 0
        if stop_loss is not None and stop_loss > 0 and price <= stop_loss:
            guard_kind = "stop_loss"
            guard_reason = f"跌破止损/失效价 {stop_loss:.2f}"
            sell_qty = available
        elif take_profit is not None and take_profit > 0 and price >= take_profit:
            guard_kind = "take_profit"
            guard_reason = f"达到压力位 {take_profit:.2f}，部分止盈"
            raw_sell = int(available * take_profit_ratio // 100) * 100
            if raw_sell < 100:
                raw_sell = available
            sell_qty = min(raw_sell, available) // 100 * 100
        elif time_stop_on:
            adv_date_s = str(p.get("advice_date") or "")[:10]
            horizon_days = _parse_horizon_days(p.get("advice_horizon"))
            if adv_date_s and horizon_days:
                try:
                    start_d = dt.datetime.strptime(adv_date_s, "%Y-%m-%d").date()
                    held_days = _trade_days_between(start_d, now_dt.date())
                except Exception:
                    held_days = 0
                if held_days >= horizon_days:
                    guard_kind = "time_stop"
                    guard_reason = (
                        f"持有超过周期 {p.get('advice_horizon')}"
                        f"（{held_days}个交易日），到期平仓"
                    )
                    sell_qty = available
        if guard_kind is None or sell_qty < 100:
            continue
        prev_close = None
        try:
            prev_close = float(p.get("prev_close") or 0) or None
        except Exception:
            prev_close = None
        stock_name = str(p.get("stock") or name_map.get(code) or code)
        entries.append({
            "strategy": AI_STRATEGY_NAME,
            "code": code,
            "stock": stock_name,
            "action": "卖",
            "price": price,
            "prev_close": prev_close,
            "quantity": sell_qty,
            "use_entry_qty": True,
            "time": now,
            "date": trade_date,
            "source": SOURCE_LIVE,
            "guard_kind": guard_kind,
            "guard_reason": guard_reason,
            "advice_date": p.get("advice_date"),
            "advice_horizon": p.get("advice_horizon"),
            "advice_price": p.get("advice_price"),
            "stop_loss": p.get("stop_loss"),
            "take_profit": p.get("take_profit"),
        })
    if not entries:
        return
    try:
        results = paper_db.execute_signals(paper_db.MODE_LIVE, entries, price_map)
    except Exception as exc:
        add_log(f"AI持仓风控执行失败：{exc}", "debug")
        return
    if results is None:
        return
    _persist_trade_logs(_fills_from_results(entries, results))
    _log_paper_results(entries, results)
    result_map = {
        str(r.get("code")): r for r in results
        if r and r.get("code")
    }
    now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    event_records = []
    for e in entries:
        r = result_map.get(e["code"]) or {}
        filled_now = bool(r and r.get("price") is not None and not r.get("skip"))
        event_records.append({
            "ts": time.time(),
            "datetime": now_iso,
            "date": trade_date,
            "code": e["code"],
            "stock": e["stock"],
            "guard_kind": e.get("guard_kind"),
            "guard_reason": e.get("guard_reason"),
            "trigger_price": e.get("price"),
            "signal_qty": e.get("quantity"),
            "status": "filled" if filled_now else "skipped",
            "fill_price": r.get("price") if filled_now else None,
            "fill_qty": r.get("quantity") if filled_now else None,
            "skip_reason": "" if filled_now else str(r.get("skip") or "未成交"),
            "realized_pnl": r.get("realized_pnl") if filled_now else None,
            "advice_date": e.get("advice_date"),
            "advice_horizon": e.get("advice_horizon"),
            "advice_price": e.get("advice_price"),
            "stop_loss": e.get("stop_loss"),
            "take_profit": e.get("take_profit"),
        })
    _append_risk_events(event_records)
    try:
        filled_n = sum(1 for _r in results if _r and _r.get("price") is not None and not _r.get("skip"))
        reasons = "、".join(
            f"{_e['code']}{_e.get('guard_kind', '')}"
            for _e in entries[:5]
        )
        _send_ai_notification(
            "AI持仓风控触发",
            f"触发 {len(entries)} 笔，成交 {filled_n} 笔：{reasons}",
            key="ai_guard_trigger", cooldown_sec=30,
        )
    except Exception:
        pass
    filled_codes = {
        str(r.get("code")): r for r in results
        if r and r.get("price") is not None and not r.get("skip")
    }
    for e in entries:
        if e.get("guard_kind") == "take_profit" and e["code"] in filled_codes:
            try:
                paper_db.after_take_profit(
                    paper_db.MODE_LIVE, AI_STRATEGY_NAME, e["code"]
                )
            except Exception:
                pass
        try:
            add_log(
                f"AI风控 [{e['code']} {e['stock']}] {e.get('guard_reason', '')}："
                f"卖出 {e['quantity']} 股",
                "info",
            )
        except Exception:
            pass


def load_kline_before(code: str, trade_day: dt.date) -> pd.DataFrame:
    """取所选日期之前（不含当日）的日 K，模拟当日盘中实时可用的行情。

    前复权，约 9 个月窗口供长周期策略使用。
    """
    cutoff = trade_day - dt.timedelta(days=1)
    start = (cutoff - dt.timedelta(days=270)).strftime("%Y%m%d")
    end = cutoff.strftime("%Y%m%d")
    return get_kline(code, "daily", start, end)


def _add_replay_entry(strategy, color, stock_name, code, action, price, when,
                      trade_date, logged, entries, prev_close=None) -> None:
    log_key = f"{strategy}-{code}-{action}-{trade_date}-{SOURCE_REPLAY}"
    if log_key not in logged:
        logged.add(log_key)
        add_log(
            strategies.format_signal_log(
                strategy, stock_name, action, f"{price:.2f}",
                SIGNAL_QUANTITY, when, trade_date, SOURCE_REPLAY,
            ),
            level="trade",
            color=color,
        )
    entries.append({
        "strategy": strategy,
        "code": code,
        "stock": stock_name,
        "action": action,
        "price": price,
        "quantity": SIGNAL_QUANTITY,
        "time": when,
        "date": trade_date,
        "source": SOURCE_REPLAY,
        "prev_close": prev_close,
    })


def run_replay(target_date: dt.date) -> dict:
    """按所选日期，用已勾选策略分钟级回放自选股信号，并写入日志/Excel/数据库。

    历史为当日之前的日 K；叠加所选交易日的 1 分钟数据逐分钟演进当日 K 线，
    首次满足买卖条件的分钟即为交易时间（如 14:55:11），价格取该分钟收盘价。
    无分钟数据（历史日期）时回退为日线信号，交易时间记为 15:00:00。
    """
    result = {"computed": 0, "excel": 0, "db": 0, "data_date": None,
              "minute": 0, "fallback": 0, "temp_excel": None, "temp_db": None}
    codes = list(st.session_state.get("watchlist", []))
    if not codes:
        return result
    # 每次盘点前删除旧 temp，并创建新的暂存文件
    storage_backup.delete_temp_files()
    temp = storage_backup.create_temp_files()
    result["temp_excel"] = temp["excel"]
    result["temp_db"] = temp["db"]
    snapshot = st.session_state.get("watch_snapshot", {})
    spot = snapshot.get("spot", pd.DataFrame())
    names = (
        dict(zip(spot["代码"].astype(str), spot["名称"].astype(str)))
        if not spot.empty else {}
    )
    logged = st.session_state.setdefault("replay_logged_keys", set())
    entries = []
    trade_date = target_date.strftime("%Y-%m-%d")

    chosen = set(selected_strategies())
    enabled = []
    for strategy, signal_fn in STRATEGY_RUNNERS.items():
        if strategy == AI_STRATEGY_NAME:
            continue  # 回放账本跳过 AI建议策略
        if strategy in chosen:
            enabled.append((strategy, signal_fn, strategies.STRATEGY_COLORS[strategy]))
    if not enabled:
        return result

    history_dates = []
    for code in codes:
        try:
            history = load_kline_before(code, target_date)
        except Exception:
            continue
        if history is None or history.empty:
            continue
        history_dates.append(
            pd.to_datetime(history["日期"].iloc[-1]).strftime("%Y-%m-%d")
        )
        stock_name = names.get(code, code)
        try:
            minutes = get_minute_bars_for_date(code, trade_date)
        except Exception:
            minutes = pd.DataFrame()

        if minutes.empty:
            # 无分钟数据：回退为日线信号，交易时间记 15:00:00
            result["fallback"] += 1
            for strategy, signal_fn, color in enabled:
                try:
                    action = signal_fn(history)
                except Exception:
                    continue
                if action is None:
                    continue
                price = to_float(history["收盘"].iloc[-1])
                if price is None:
                    continue
                _add_replay_entry(
                    strategy, color, stock_name, code, action, price,
                    "15:00:00", trade_date, logged, entries,
                    prev_close=price,
                )
            continue

        # 分钟级回放：历史日 K + 当日盘中演进的 K 线
        result["minute"] += 1
        prev_close_bar = to_float(history["收盘"].iloc[-1])
        day_open = float(minutes["开盘"].iloc[0])
        highs = minutes["最高"].cummax().tolist()
        lows = minutes["最低"].cummin().tolist()
        vols = minutes["成交量"].fillna(0).cumsum().tolist()
        if "成交额" in minutes.columns:
            amts = minutes["成交额"].fillna(0).cumsum().tolist()
        else:
            amts = [0.0] * len(minutes)
        closes = minutes["收盘"].tolist()
        times = minutes["时间"].dt.strftime("%H:%M:%S").tolist()

        found = {strategy: set() for strategy, _, _ in enabled}
        for i in range(len(minutes)):
            if all(len(found[s]) >= 2 for s, _, _ in enabled):
                break
            day_bar = pd.DataFrame([{
                "日期": pd.Timestamp(trade_date),
                "开盘": day_open,
                "最高": float(highs[i]),
                "最低": float(lows[i]),
                "收盘": float(closes[i]),
                "成交量": float(vols[i]),
                "成交额": float(amts[i]),
            }])
            candidate = pd.concat([history, day_bar], ignore_index=True)
            for strategy, signal_fn, color in enabled:
                if len(found[strategy]) >= 2:
                    continue
                try:
                    action = signal_fn(candidate)
                except Exception:
                    continue
                if action is None or action in found[strategy]:
                    continue
                price = to_float(closes[i])
                if price is None:
                    continue
                found[strategy].add(action)
                _add_replay_entry(
                    strategy, color, stock_name, code, action, price,
                    times[i], trade_date, logged, entries,
                    prev_close=prev_close_bar,
                )

    result["computed"] = len(entries)
    result["data_date"] = max(history_dates) if history_dates else None
    if entries:
        try:
            result["excel"] = excel_log.append_trade_logs(
                entries, dedupe=True, path=temp["excel"]
            )
        except Exception as exc:
            add_log(f"盘点暂存 Excel 写入失败：{exc}", "debug")
        try:
            result["db"] = db_log.append_trade_logs(
                entries, dedupe=True, path=temp["db"]
            )
        except Exception as exc:
            add_log(f"盘点暂存数据库写入失败：{exc}", "debug")
        try:
            paper_db.execute_signals(paper_db.MODE_REPLAY, entries)
        except Exception as exc:
            add_log(f"回放模拟交易失败：{exc}", "debug")
    return result


def _replay_result_message(stats: dict, replay_date) -> str:
    data_date = stats.get("data_date") or "--"
    if stats["computed"] == 0:
        return (
            f"盘点完成：{replay_date} 没有产生交易信号"
            f"（日线历史截至 {data_date}）。"
        )
    extra = f"（日线历史截至 {data_date}"
    if stats["fallback"]:
        extra += (
            f"，{stats['fallback']} 只股票无当日分钟数据，"
            "交易时间按 15:00:00 记录"
        )
    extra += "）"
    return (
        f"盘点完成：生成 {stats['computed']} 条信号，已写入盘点暂存文件"
        f"{extra}；可在下方「交易数据」面板合并或查看。"
    )


def refresh_snapshots() -> None:
    """不可见的定时刷新：耗时请求与可见渲染分离，避免刷新时整块区域发白卡顿。"""
    index_snapshot = collect_index_snapshot()
    st.session_state["index_snapshot"] = index_snapshot
    params = st.session_state.get("panel_params")
    if params:
        snapshot = collect_watch_snapshot(*params)
        st.session_state["watch_snapshot"] = snapshot
        run_enabled_strategies(snapshot)
        try:
            run_ai_position_guards(snapshot)
        except Exception:
            pass
        _maybe_request_ai_advice(snapshot, index_snapshot)


def render_market_breadth(breadth: dict, market_amount, market_amount_sh,
                          market_amount_sz, market_amount_bj, market_amount_delta,
                          market_amount_vs_ma5, market_amount_vs_ma20,
                          flow_agg, breadth_source: str, hsgt, main_flow,
                          limit_stats: dict | None = None,
                          market_amount_same_time: dict | None = None) -> None:
    up, down, flat = breadth["up"], breadth["down"], breadth["flat"]
    total = breadth["total"] or 1
    up_w = up / total * 100
    flat_w = flat / total * 100
    down_w = down / total * 100
    amount_txt = fmt_amount(market_amount) if market_amount else "--"
    scope = breadth_source

    flow_html = ""
    if flow_agg:
        net_color = color_of(flow_agg["net"])
        flow_html = (
            "<div style='display:flex;align-items:center;gap:18px;flex-wrap:wrap'>"
            "<span style='color:#555;font-size:0.92rem;white-space:nowrap'>市场资金</span>"
            f"<span style='color:#888;font-size:0.88rem;white-space:nowrap'>流入 "
            f"<span style='color:{UP_COLOR};font-weight:600'>{fmt_amount(flow_agg['inflow'])}</span></span>"
            f"<span style='color:#888;font-size:0.88rem;white-space:nowrap'>流出 "
            f"<span style='color:{DOWN_COLOR};font-weight:600'>{fmt_amount(flow_agg['outflow'])}</span></span>"
            f"<span style='color:#888;font-size:0.88rem;white-space:nowrap'>净流入 "
            f"<span style='color:{net_color};font-weight:600'>{fmt_amount(flow_agg['net'], signed=True)}</span></span>"
            "</div>"
        )

    amount_base = float(market_amount) if market_amount else None
    north_ratio = (
        hsgt["north_net"] / amount_base * 100
        if hsgt and hsgt.get("north_disclosed") and amount_base else None
    )
    main_ratio = (
        main_flow.get("主力") / amount_base * 100
        if main_flow and main_flow.get("主力") is not None and amount_base else None
    )
    parts = []
    if hsgt:
        if hsgt.get("north_disclosed"):
            north_ratio_txt = (
                f"（占成交额 {north_ratio:+.1f}%）" if north_ratio is not None else ""
            )
            parts.append(
                "<span style='color:#888;font-size:0.88rem;white-space:nowrap'>北向资金 "
                f"<span style='color:{color_of(hsgt['north_net'])};font-weight:600'>"
                f"{fmt_amount(hsgt['north_net'], signed=True)}</span>{north_ratio_txt}</span>"
            )
        else:
            parts.append(
                "<span style='color:#888;font-size:0.88rem;white-space:nowrap'>北向资金 "
                "<span style='color:#999'>净买入已停止实时披露（2024-08 起）</span></span>"
            )
        if hsgt.get("north_up") is not None or hsgt.get("north_down") is not None:
            nu = hsgt.get("north_up") or 0
            nf = hsgt.get("north_flat") or 0
            nd = hsgt.get("north_down") or 0
            parts.append(
                "<span style='color:#888;font-size:0.88rem;white-space:nowrap'>北向标的涨跌 "
                f"<span style='color:{UP_COLOR};font-weight:600'>涨 {nu}</span> / "
                f"<span style='color:{FLAT_COLOR}'>平 {nf}</span> / "
                f"<span style='color:{DOWN_COLOR};font-weight:600'>跌 {nd}</span></span>"
            )
        parts.append(
            "<span style='color:#888;font-size:0.88rem;white-space:nowrap'>南向资金 "
            f"<span style='color:{color_of(hsgt['south_net'])};font-weight:600'>"
            f"{fmt_amount(hsgt['south_net'], signed=True)}</span></span>"
        )
    if main_flow:
        for name in ("主力", "超大单", "大单", "中单", "小单"):
            value = main_flow.get(name)
            if value is None:
                continue
            ratio_txt = ""
            if name == "主力" and main_ratio is not None:
                ratio_txt = f"（占成交额 {main_ratio:+.1f}%）"
            parts.append(
                f"<span style='color:#888;font-size:0.88rem;white-space:nowrap'>{name}净流入 "
                f"<span style='color:{color_of(value)};font-weight:600'>"
                f"{fmt_amount(value, signed=True)}</span>{ratio_txt}</span>"
            )
    else:
        parts.append(
            "<span style='color:#aaa;font-size:0.82rem;white-space:nowrap'>"
            "主力分级资金暂不可用（数据源限流）</span>"
        )
    money_html = (
        "<div style='display:flex;align-items:center;gap:18px;flex-wrap:wrap'>"
        "<span style='color:#555;font-size:0.92rem;white-space:nowrap'>资金流向</span>"
        + "".join(parts) + "</div>"
    )

    amount_parts = []
    if market_amount_sh:
        amount_parts.append(
            "<span style='color:#888;font-size:0.88rem;white-space:nowrap'>沪市 "
            f"<span style='color:#333;font-weight:600'>{fmt_amount(market_amount_sh)}</span></span>"
        )
    if market_amount_sz:
        amount_parts.append(
            "<span style='color:#888;font-size:0.88rem;white-space:nowrap'>深市 "
            f"<span style='color:#333;font-weight:600'>{fmt_amount(market_amount_sz)}</span></span>"
        )
    if market_amount_bj:
        amount_parts.append(
            "<span style='color:#888;font-size:0.88rem;white-space:nowrap'>北交所 "
            f"<span style='color:#333;font-weight:600'>{fmt_amount(market_amount_bj)}</span></span>"
        )
    amount_parts.append(
        "<span style='color:#888;font-size:0.88rem;white-space:nowrap'>合计 "
        f"<span style='color:#333;font-weight:600'>{amount_txt}</span></span>"
    )
    if market_amount_same_time and market_amount_same_time.get("pct") is not None:
        same = market_amount_same_time
        same_diff = same.get("diff")
        same_pct = same.get("pct")
        same_color = (
            UP_COLOR if (same_diff or 0) > 0
            else DOWN_COLOR if (same_diff or 0) < 0 else FLAT_COLOR
        )
        prev_txt = (
            fmt_amount(same.get("prev_amount"))
            if same.get("prev_amount") else "--"
        )
        amount_parts.append(
            "<span style='color:#888;font-size:0.88rem;white-space:nowrap'>较昨日此时 "
            f"<span style='color:{same_color};font-weight:600'>{same_pct:+.1f}%</span>"
            f"<span style='color:#999;font-size:0.78rem'>"
            f"（{fmt_amount(same_diff, signed=True)}；昨日同期 {prev_txt}；"
            f"截至 {same.get('cutoff') or '--'}）</span></span>"
        )
    if market_amount_delta is not None:
        delta_color = (
            UP_COLOR if market_amount_delta > 0
            else DOWN_COLOR if market_amount_delta < 0 else FLAT_COLOR
        )
        amount_parts.append(
            "<span style='color:#888;font-size:0.88rem;white-space:nowrap'>较前日 "
            f"<span style='color:{delta_color};font-weight:600'>"
            f"{fmt_amount(market_amount_delta, signed=True)}</span></span>"
        )
    for label, ratio in (("较5日均", market_amount_vs_ma5), ("较20日均", market_amount_vs_ma20)):
        if ratio is None:
            continue
        ratio_color = UP_COLOR if ratio > 0 else DOWN_COLOR if ratio < 0 else FLAT_COLOR
        amount_parts.append(
            f"<span style='color:#888;font-size:0.88rem;white-space:nowrap'>{label} "
            f"<span style='color:{ratio_color};font-weight:600'>{ratio:+.1f}%</span></span>"
        )
    amount_html = (
        "<div style='display:flex;align-items:center;gap:18px;flex-wrap:wrap'>"
        "<span style='color:#555;font-size:0.92rem;white-space:nowrap'>市场成交额</span>"
        + "".join(amount_parts) + "</div>"
    )

    sent = _sentiment_score(
        breadth, market_amount_vs_ma5, market_amount_vs_ma20,
        limit_stats, main_flow, market_amount,
    )
    limit_html = ""
    if limit_stats:
        br = limit_stats.get("broken_rate")
        br_txt = f"{br:.1f}%" if br is not None else "--"
        extra_parts = []
        if limit_stats.get("max_board"):
            extra_parts.append(
                f"<span style='color:#888;white-space:nowrap'>最高连板 "
                f"<span style='color:{UP_COLOR};font-weight:600'>"
                f"{limit_stats['max_board']}</span> 板</span>"
            )
        if limit_stats.get("promote_ratio") is not None:
            extra_parts.append(
                f"<span style='color:#888;white-space:nowrap'>晋级率 "
                f"<span style='color:#333;font-weight:600'>"
                f"{limit_stats['promote_ratio']:.1f}%</span></span>"
            )
        if limit_stats.get("prev_limit_up_avg_chg") is not None:
            pc = limit_stats["prev_limit_up_avg_chg"]
            pc_color = UP_COLOR if pc > 0 else DOWN_COLOR if pc < 0 else FLAT_COLOR
            extra_parts.append(
                f"<span style='color:#888;white-space:nowrap'>昨日涨停今日 "
                f"<span style='color:{pc_color};font-weight:600'>{pc:+.2f}%</span></span>"
            )
        limit_html = (
            "<div style='display:flex;align-items:center;gap:18px;flex-wrap:wrap'>"
            "<span style='color:#555;font-size:0.92rem;white-space:nowrap'>涨跌停情绪</span>"
            f"<span style='color:{UP_COLOR};font-weight:600;white-space:nowrap'>"
            f"涨停 {limit_stats['limit_up']:,} 家</span>"
            f"<span style='color:{DOWN_COLOR};font-weight:600;white-space:nowrap'>"
            f"跌停 {limit_stats['limit_down']:,} 家</span>"
            f"<span style='color:#888;white-space:nowrap'>炸板 {limit_stats['broken']:,} 家</span>"
            f"<span style='color:#888;white-space:nowrap'>炸板率 "
            f"<span style='color:#f59e0b;font-weight:600'>{br_txt}</span></span>"
            + "".join(extra_parts)
            + "</div>"
        )

    st.markdown(
        f"""<div style="border:1px solid #e6e6e6;border-radius:12px;padding:10px 14px;background:#fff;display:flex;flex-direction:column;gap:6px;margin-top:6px">
<div style="display:flex;align-items:center;gap:18px;flex-wrap:wrap">
<span style="color:#555;font-size:0.92rem;white-space:nowrap">沪深京A股涨跌家数
<span style="color:#bbb;font-size:0.75rem">（{scope}）</span></span>
<span style="color:{UP_COLOR};font-weight:600;white-space:nowrap">上涨 {up:,} 家</span>
<span style="color:{FLAT_COLOR};white-space:nowrap">平盘 {flat:,} 家</span>
<span style="color:{DOWN_COLOR};font-weight:600;white-space:nowrap">下跌 {down:,} 家</span>
<div style="flex:1;min-width:120px;height:8px;border-radius:999px;overflow:hidden;background:#eee;display:flex">
<div style="width:{up_w:.1f}%;background:{UP_COLOR}"></div>
<div style="width:{flat_w:.1f}%;background:{FLAT_BAR_COLOR}"></div>
<div style="width:{down_w:.1f}%;background:{DOWN_COLOR}"></div>
</div>
<span style="color:#999;font-size:0.78rem;white-space:nowrap">共 {total:,} 只</span>
<span style="color:#555;font-size:0.82rem;white-space:nowrap">情绪分
<span style="color:{sent['color']};font-weight:700">{sent['score']}/100</span>
<span style="color:#999">（{sent['label']}）</span></span>
</div>
{limit_html}
{flow_html}
{money_html}
{amount_html}
</div>""",
        unsafe_allow_html=True,
    )


def _sector_table_html(df: pd.DataFrame) -> str:
    th = ("background:#f7f8fa;padding:6px 8px;font-weight:600;text-align:center;"
          "border-bottom:1px solid #e6e6e6;white-space:nowrap")
    has_turnover = "成交额" in df.columns
    has_ratio = "净占比" in df.columns
    header_cells = [
        f"<th style='{th};text-align:left'>板块</th>",
        f"<th style='{th}'>涨跌幅</th>",
        f"<th style='{th}'>净流入</th>",
    ]
    if has_turnover:
        header_cells.append(f"<th style='{th}'>成交额</th>")
    if has_ratio:
        header_cells.append(f"<th style='{th}'>净占比</th>")
    header = "".join(header_cells)
    body = []
    for idx, (_, r) in enumerate(df.iterrows()):
        pct = float(r["涨跌幅"]) if pd.notna(r.get("涨跌幅")) else None
        net = float(r["净流入"]) if pd.notna(r.get("净流入")) else None
        bg = "#ffffff" if idx % 2 == 0 else "#fafbfc"
        td = f"padding:5px 8px;border-bottom:1px solid #f0f0f0;text-align:center;background:{bg}"
        pct_txt = f"{pct:+.2f}%" if pct is not None else "--"
        net_txt = f"{net:+.2f}亿" if net is not None else "--"
        cells = (
            f"<tr><td style='{td};text-align:left'>{html.escape(str(r['板块']))}</td>"
            f"<td style='{td};color:{color_of(pct)};font-weight:600'>{pct_txt}</td>"
            f"<td style='{td};color:{color_of(net)}'>{net_txt}</td>"
        )
        if has_turnover:
            turnover = float(r["成交额"]) if pd.notna(r.get("成交额")) else None
            turnover_txt = f"{turnover:.1f}亿" if turnover is not None else "--"
            cells += f"<td style='{td}'>{turnover_txt}</td>"
        if has_ratio:
            ratio = float(r["净占比"]) if pd.notna(r.get("净占比")) else None
            ratio_txt = f"{ratio:+.1f}%" if ratio is not None else "--"
            cells += f"<td style='{td};color:{color_of(ratio)}'>{ratio_txt}</td>"
        body.append(cells + "</tr>")
    return (
        "<div style='border:1px solid #eee;border-radius:8px;overflow:hidden'>"
        "<table style='width:100%;border-collapse:collapse;font-size:0.82rem'>"
        f"<thead><tr>{header}</tr></thead><tbody>{''.join(body)}</tbody></table></div>"
    )


def _render_sector_rank(df: pd.DataFrame) -> None:
    top = df.sort_values("涨跌幅", ascending=False).head(5)
    bottom = df.sort_values("涨跌幅", ascending=True).head(5)
    left, right = st.columns(2)
    with left:
        st.caption("涨幅前 5 板块")
        st.markdown(_sector_table_html(top), unsafe_allow_html=True)
    with right:
        st.caption("跌幅前 5 板块")
        st.markdown(_sector_table_html(bottom), unsafe_allow_html=True)


def render_index_panel() -> None:
    st.markdown(_index_card_css(), unsafe_allow_html=True)
    snapshot = st.session_state.get("index_snapshot", {})
    updated = snapshot.get("updated")
    stamp = f"{updated:%H:%M:%S}" if updated else "--"

    index_spot = snapshot.get("index_spot", pd.DataFrame())
    if not index_spot.empty:
        render_index_cards(index_spot, INDEXES)
        st.caption(f"大盘指数更新于 {stamp}　数据来源：AKShare")

    global_spot = snapshot.get("global_spot", pd.DataFrame())
    if not global_spot.empty:
        items = [(code, label) for _, _, code, label in GLOBAL_INDEXES]
        render_index_cards(global_spot, items)
        st.caption(
            f"全球指数更新于 {stamp}　"
            "美股为最近收盘/盘中最新价，数据来源：新浪财经"
        )

    hk_spot = snapshot.get("hk_index_spot", pd.DataFrame())
    if not hk_spot.empty:
        render_index_cards(hk_spot, HK_INDEXES)
        st.caption(f"港股指数更新于 {stamp}　数据来源：新浪财经")

    commodity_spot = snapshot.get("commodity_spot", pd.DataFrame())
    if not commodity_spot.empty:
        items = [(symbol, label) for symbol, _, label in COMMODITIES]
        render_index_cards(commodity_spot, items)
        st.caption(
            f"主要物资价格更新于 {stamp}　"
            "COMEX/NYMEX 期货，数据来源：新浪财经"
        )

    sector_rank = snapshot.get("sector_rank", pd.DataFrame())
    if sector_rank is not None and not sector_rank.empty:
        _render_sector_rank(sector_rank)
        st.caption(f"行业板块排行更新于 {stamp}　数据来源：同花顺")

        tech = sector_rank[sector_rank["板块"].isin(TECH_SECTORS)].copy()
        if not tech.empty:
            tech = tech.sort_values("涨跌幅", ascending=False)
            st.markdown("**科技主要板块**")
            st.markdown(_sector_table_html(tech), unsafe_allow_html=True)

    breadth = snapshot.get("breadth")
    if breadth:
        render_market_breadth(
            breadth,
            snapshot.get("market_amount"),
            snapshot.get("market_amount_sh"),
            snapshot.get("market_amount_sz"),
            snapshot.get("market_amount_bj"),
            snapshot.get("market_amount_delta"),
            snapshot.get("market_amount_vs_ma5"),
            snapshot.get("market_amount_vs_ma20"),
            snapshot.get("flow_agg"),
            snapshot.get("breadth_source", "沪深京·含北交所"),
            snapshot.get("hsgt"),
            snapshot.get("main_flow"),
            snapshot.get("limit_stats"),
            snapshot.get("market_amount_same_time"),
        )
        dh = snapshot.get("dimension_history") or {}
        if dh:
            def _pct_txt_ui(v):
                return f"{float(v):.0f}%" if v is not None else "--"
            hp = []
            if dh.get("sentiment_pct20") is not None or dh.get("sentiment_pct60") is not None:
                hp.append(
                    f"情绪分 近20日分位 {_pct_txt_ui(dh.get('sentiment_pct20'))}"
                    f" / 近60日 {_pct_txt_ui(dh.get('sentiment_pct60'))}"
                )
            if dh.get("max_board_pct20") is not None or dh.get("max_board_pct60") is not None:
                hp.append(
                    f"最高连板 近20日分位 {_pct_txt_ui(dh.get('max_board_pct20'))}"
                    f" / 近60日 {_pct_txt_ui(dh.get('max_board_pct60'))}"
                )
            if dh.get("volume_pct20") is not None or dh.get("volume_pct60") is not None:
                hp.append(
                    f"成交额 近20日分位 {_pct_txt_ui(dh.get('volume_pct20'))}"
                    f" / 近60日 {_pct_txt_ui(dh.get('volume_pct60'))}"
                )
            if hp:
                st.caption(
                    f"历史分位（本地每日快照 {dh.get('samples', 0)} 日）："
                    + "；".join(hp)
                )
        streaks = snapshot.get("sector_streaks") or {}
        if streaks:
            stxt = "、".join(
                f"{k} {v}天"
                for k, v in sorted(streaks.items(), key=lambda kv: -kv[1])[:5]
                if v
            )
            if stxt:
                st.caption("连续净流入板块（近端）：" + stxt)

    errors = snapshot.get("errors") or []
    if errors:
        st.warning("；".join(errors))


def render_system_log_panel(rows: int = 1) -> None:
    logs = st.session_state.get("system_logs", [])
    inner_height = max(300, rows * 463 + (rows - 1) * 16 - 92)
    with st.container(border=True, key="system_log_panel"):
        st.markdown("#### :material/terminal: 系统日志")
        st.caption("量化信号与系统事件")
        with st.container(height=inner_height, border=False):
            if not logs:
                st.caption("暂无日志")
                return
            rows = []
            for entry in reversed(logs[-60:]):
                level = entry.get("level", "info")
                strategy_color = entry.get("color") if level == "trade" else None
                dot_color = strategy_color or LOG_COLORS.get(level, "#111111")
                message = entry["message"]
                if (level == "trade" and strategy_color
                        and message.startswith("[") and "]" in message):
                    split = message.index("]") + 1
                    text_html = (
                        f"<span style='color:{strategy_color};font-weight:600'>"
                        f"{html.escape(message[:split])}</span>"
                        f"<span style='color:#111111'>{html.escape(message[split:])}</span>"
                    )
                else:
                    text_html = f"<span style='color:#111111'>{html.escape(message)}</span>"
                rows.append(
                    "<div style='display:flex;gap:8px;align-items:flex-start;"
                    "padding:6px 4px;border-bottom:1px dashed #ececec'>"
                    f"<span style='color:#9aa0a6;font-size:0.7rem;"
                    f"font-family:ui-monospace,monospace;padding-top:2px;"
                    f"white-space:nowrap'>{entry['time']}</span>"
                    f"<span style='color:{dot_color};font-size:0.72rem;"
                    f"line-height:1.5'>●</span>"
                    f"<span style='font-size:0.78rem;line-height:1.5'>{text_html}</span>"
                    "</div>"
                )
            st.markdown("".join(rows), unsafe_allow_html=True)


def selected_strategies() -> list[str]:
    """从持久化状态读取已勾选策略（跨页面导航不丢失）。"""
    flags = st.session_state.get("strategy_selected")
    if not isinstance(flags, list) or len(flags) != len(QUANT_STRATEGIES):
        flags = [True] * len(QUANT_STRATEGIES)
        st.session_state["strategy_selected"] = flags
    return [QUANT_STRATEGIES[i] for i, on in enumerate(flags) if on]


def _sync_strategy_selection() -> None:
    """把 checkbox 控件状态同步到持久化的 strategy_selected。"""
    flags = st.session_state.get("strategy_selected")
    if not isinstance(flags, list) or len(flags) != len(QUANT_STRATEGIES):
        flags = [True] * len(QUANT_STRATEGIES)
    for i in range(len(QUANT_STRATEGIES)):
        key = f"strategy_{i}"
        if key in st.session_state:
            flags[i] = bool(st.session_state[key])
    st.session_state["strategy_selected"] = flags


def _toggle_all_strategies() -> None:
    value = bool(st.session_state.get("select_all_strategies"))
    for i in range(len(QUANT_STRATEGIES)):
        st.session_state[f"strategy_{i}"] = value
    st.session_state["strategy_selected"] = [value] * len(QUANT_STRATEGIES)


def _do_backup() -> str:
    info = storage_backup.backup_data()
    return f"已备份 {len(info['files'])} 个文件到 {info['folder'].name} 文件夹"


def _do_clear_realtime() -> str:
    storage_backup.clear_realtime()
    st.session_state.pop("replay_logged_keys", None)
    return "已清空实时数据（保留盘点数据与历史备份）"


def _do_clear_inventory() -> str:
    storage_backup.clear_inventory()
    st.session_state.pop("replay_logged_keys", None)
    return "已清空盘点数据与临时盘点文件（保留实时数据与历史备份）"


def _do_clear_all() -> str:
    removed = storage_backup.clear_all_data()
    st.session_state.pop("replay_logged_keys", None)
    return f"已清空实时与盘点数据（含 {removed} 个临时盘点文件），历史备份保留"


def _do_merge_temp() -> str:
    temp = storage_backup.current_temp()
    if not temp:
        return "没有待合并的盘点暂存文件"
    rows = db_log.read_trades(temp["db"])
    if not rows:
        storage_backup.delete_temp_files()
        return "盘点暂存文件为空，已删除临时文件"
    entries = [dict(row) for row in rows]
    excel_n = excel_log.append_trade_logs(
        entries, dedupe=True, path=excel_log.INVENTORY_FILE
    )
    db_n = db_log.append_trade_logs(
        entries, dedupe=True, path=db_log.INVENTORY_DB
    )
    storage_backup.delete_temp_files()
    return (
        f"盘点数据合并完成：新增入库 Excel {excel_n} 条 / 数据库 {db_n} 条，"
        "已删除临时文件"
    )


def _do_merge_all() -> str:
    excel_n = excel_log.rebuild_merge()
    db_n = db_log.rebuild_merge()
    return f"所有数据合并完成：merge sheet {excel_n} 条 / merge 表 {db_n} 条"


@st.dialog("确认清空实时数据")
def _dialog_clear_realtime() -> None:
    st.warning("将清空 ai_stock.xlsx / ai_stock.db 的全部实时数据，并删除已生成的 merge 结果。")
    c1, c2 = st.columns(2)
    if c1.button("确认清空实时数据", type="primary", key="confirm_clear_rt_btn", width="stretch"):
        try:
            msg = _do_clear_realtime()
        except Exception as exc:
            msg = f"清空实时数据失败：{exc}"
        st.session_state["store_action_msg"] = msg
        st.rerun()
    if c2.button("取消", key="cancel_clear_rt_btn", width="stretch"):
        st.rerun()


@st.dialog("确认清空盘点数据")
def _dialog_clear_inventory() -> None:
    st.warning("将清空 ai_stock_inventory.xlsx / .db 的盘点数据、删除临时盘点文件，并删除 merge 结果。")
    c1, c2 = st.columns(2)
    if c1.button("确认清空盘点数据", type="primary", key="confirm_clear_inv_btn", width="stretch"):
        try:
            msg = _do_clear_inventory()
        except Exception as exc:
            msg = f"清空盘点数据失败：{exc}"
        st.session_state["store_action_msg"] = msg
        st.rerun()
    if c2.button("取消", key="cancel_clear_inv_btn", width="stretch"):
        st.rerun()


@st.dialog("确认清空所有数据")
def _dialog_clear_all() -> None:
    st.warning("将清空实时数据、盘点数据与临时盘点文件（历史备份文件夹保留）。")
    c1, c2 = st.columns(2)
    if c1.button("确认清空所有", type="primary", key="confirm_clear_all_btn", width="stretch"):
        try:
            msg = _do_clear_all()
        except Exception as exc:
            msg = f"清空失败：{exc}"
        st.session_state["store_action_msg"] = msg
        st.rerun()
    if c2.button("取消", key="cancel_clear_all_btn", width="stretch"):
        st.rerun()


@st.fragment
def render_quant_strategy_box() -> None:
    """独立 fragment：勾选策略只重跑本区域，不触发整页重跑（避免全页发白）。"""
    with st.container(border=True, key="quant_strategies"):
        st.subheader("量化策略")
        st.caption("勾选需要关注的策略，交易信号将显示在右侧系统日志中")
        _sync_strategy_selection()
        flags = st.session_state["strategy_selected"]
        all_selected = all(flags)
        # 全选框状态与各策略勾选情况保持一致
        st.session_state["select_all_strategies"] = all_selected
        st.checkbox(
            "全选",
            key="select_all_strategies",
            on_change=_toggle_all_strategies,
        )
        per_row = 4
        row_widths = []
        for _ in range(per_row):
            row_widths += [2.2, 0.55]
        for start in range(0, len(QUANT_STRATEGIES), per_row):
            names = QUANT_STRATEGIES[start:start + per_row]
            cols = st.columns(row_widths, vertical_alignment="center")
            for j, name in enumerate(names):
                idx = start + j
                cols[j * 2].checkbox(
                    name, value=bool(flags[idx]), key=f"strategy_{idx}"
                )
                color = strategies.STRATEGY_COLORS[name]
                cols[j * 2 + 1].markdown(
                    f"<span style='color:{color};font-size:1rem'>●</span>",
                    unsafe_allow_html=True,
                )
        selected = selected_strategies()
        if selected:
            chips = "　".join(
                f"<span style='color:{strategies.STRATEGY_COLORS[name]}'>●</span>"
                f"<span style='color:#555'> {name}</span>"
                for name in selected
            )
            st.markdown(
                f"<div style='font-size:0.85rem;color:#666'>"
                f"已选择 {len(selected)} 个：{chips}</div>",
                unsafe_allow_html=True,
            )

        st.divider()
        btn_col, date_col = st.columns([1, 1.6], vertical_alignment="bottom")
        with date_col:
            replay_date = st.date_input(
                "盘点日期",
                value=dt.date.today(),
                max_value=dt.date.today(),
                key="replay_date",
            )
        with btn_col:
            replay_clicked = st.button(
                "盘点数据", key="replay_btn", type="primary", width=BTN_WIDTH
            )
        if replay_clicked:
            if not st.session_state.get("watchlist"):
                st.info("自选看板为空，无法盘点。")
            elif not selected:
                st.info("请先勾选至少一个量化策略。")
            else:
                # 先整页刷新，把耗时的分钟级回放放到页面渲染完成之后执行，
                # 避免盘点期间整页发白/无响应。
                st.session_state["pending_replay"] = replay_date
                st.rerun(scope="app")
        if st.session_state.get("pending_replay"):
            st.info(
                f"正在盘点 {st.session_state['pending_replay']}，"
                "计算完成后会自动刷新「交易数据」。"
            )
        replay_done_msg = st.session_state.pop("replay_done_msg", None)
        if replay_done_msg:
            st.success(replay_done_msg)
        st.caption(
            "盘点按所选交易日的分钟数据逐分钟回放（日线历史截至前一日），"
            "交易时间取首次满足买卖条件的时刻，无分钟数据时按 15:00:00 回退；"
            "盘点结果先写入临时暂存文件，不污染实时数据。实时信号仅在交易时段内产生。"
        )


def _render_trade_table(view: pd.DataFrame) -> None:
    """交易列表（HTML 表格）：策略名用策略色、买卖红绿、表头与内容居中。"""
    columns = ["量化策略名称", "股票名称", "买卖", "当前交易价格",
               "数量", "交易时间", "交易日期", "来源"]
    th_style = (
        "position:sticky;top:0;background:#f7f8fa;padding:6px 8px;"
        "border-bottom:1px solid #e5e7eb;font-weight:600;text-align:center;"
        "white-space:nowrap;z-index:1"
    )
    header = "".join(
        f"<th style='{th_style}'>{html.escape(col)}</th>" for col in columns
    )
    body_rows = []
    for idx, (_, row) in enumerate(view.iterrows()):
        strategy = str(row["量化策略名称"])
        strategy_color = strategies.STRATEGY_COLORS.get(strategy, "#111111")
        action = str(row["买卖"])
        action_color = (
            UP_COLOR if action == "买"
            else DOWN_COLOR if action == "卖" else "#111111"
        )
        price = to_float(row["当前交易价格"])
        quantity = to_float(row["数量"])
        price_txt = f"{price:.2f}" if price is not None else "--"
        qty_txt = f"{int(quantity)}" if quantity is not None else "--"
        bg = "#ffffff" if idx % 2 == 0 else "#fafbfc"
        td = f"padding:5px 8px;border-bottom:1px solid #f0f0f0;text-align:center;background:{bg}"
        cells = (
            f"<td style=\"{td};color:{strategy_color};font-weight:600\">"
            f"{html.escape(strategy)}</td>"
            f"<td style='{td}'>{html.escape(str(row['股票名称']))}</td>"
            f"<td style=\"{td};color:{action_color};font-weight:600\">"
            f"{html.escape(action)}</td>"
            f"<td style='{td}'>{price_txt}</td>"
            f"<td style='{td}'>{qty_txt}</td>"
            f"<td style='{td}'>{html.escape(str(row['交易时间']))}</td>"
            f"<td style='{td}'>{html.escape(str(row['交易日期']))}</td>"
            f"<td style='{td}'>{html.escape(str(row['来源']))}</td>"
        )
        body_rows.append(f"<tr>{cells}</tr>")
    st.markdown(
        "<div style='max-height:420px;overflow:auto;border:1px solid #e5e7eb;"
        "border-radius:8px'><table style='width:100%;border-collapse:collapse;"
        "font-size:0.84rem'>"
        f"<thead><tr>{header}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody></table></div>",
        unsafe_allow_html=True,
    )


@st.fragment
def render_trade_data_panel() -> None:
    """交易数据统计视图：按日期/来源/策略筛选，并管理盘点暂存与合并。"""
    st.markdown(STORE_BUTTON_CSS, unsafe_allow_html=True)
    with st.container(border=True, key="trade_data_panel"):
        st.subheader("交易数据")
        rows = [dict(r) for r in db_log.read_trades(db_log.MAIN_DB)]
        rows += [dict(r) for r in db_log.read_trades(db_log.INVENTORY_DB)]
        temp = storage_backup.current_temp()
        if temp:
            rows += [dict(r) for r in db_log.read_trades(temp["db"])]

        if not rows:
            st.caption("暂无交易数据。完成盘点并合并后可在此查看。")
        else:
            df = pd.DataFrame(rows).rename(columns={
                "strategy": "量化策略名称", "stock": "股票名称",
                "action": "买卖", "price": "当前交易价格", "quantity": "数量",
                "time": "交易时间", "date": "交易日期", "source": "来源",
            })
            dates = sorted(df["交易日期"].astype(str).unique(), reverse=True)
            f1, f2, f3 = st.columns([1.3, 1, 1.3])
            date_sel = f1.selectbox("交易日期", ["全部"] + dates, key="stats_date")
            source_sel = f2.selectbox(
                "来源", ["全部", SOURCE_LIVE, SOURCE_REPLAY], key="stats_source"
            )
            strategy_sel = f3.selectbox(
                "策略", ["全部"] + QUANT_STRATEGIES, key="stats_strategy"
            )
            view = df
            if date_sel != "全部":
                view = view[view["交易日期"].astype(str) == date_sel]
            if source_sel != "全部":
                view = view[view["来源"] == source_sel]
            if strategy_sel != "全部":
                view = view[view["量化策略名称"] == strategy_sel]

            price = pd.to_numeric(view["当前交易价格"], errors="coerce")
            quantity = pd.to_numeric(view["数量"], errors="coerce")
            buys = int((view["买卖"] == "买").sum())
            sells = int((view["买卖"] == "卖").sum())
            amount = float((price.fillna(0) * quantity.fillna(0)).sum())
            m1, m2, m3, m4, m5 = st.columns(5)
            m1.metric("交易总数", f"{len(view)} 笔")
            m2.metric("买入", f"{buys} 笔")
            m3.metric("卖出", f"{sells} 笔")
            m4.metric("涉及股票", f"{int(view['股票名称'].nunique())} 只")
            m5.metric("成交金额", fmt_amount(amount))

            if view.empty:
                st.caption("当前筛选条件下没有数据。")
            else:
                _render_trade_table(view)

        st.divider()
        row1 = st.columns(3)
        if row1[0].button("盘点数据合并", key="merge_temp_btn", width="stretch"):
            st.session_state["store_action_msg"] = _do_merge_temp()
            st.rerun()
        if row1[1].button("所有数据合并", key="merge_all_btn", width="stretch"):
            st.session_state["store_action_msg"] = _do_merge_all()
            st.rerun()
        if row1[2].button("备份数据", key="backup_data_btn", width="stretch"):
            st.session_state["store_action_msg"] = _do_backup()
            st.rerun()
        row2 = st.columns(3)
        if row2[0].button("清空实时数据", key="clear_rt_btn", width="stretch"):
            _dialog_clear_realtime()
        if row2[1].button("清空盘点数据", key="clear_inv_btn", width="stretch"):
            _dialog_clear_inventory()
        if row2[2].button("清空所有数据", key="clear_all_btn", width="stretch"):
            _dialog_clear_all()

        msg = st.session_state.pop("store_action_msg", None)
        if msg:
            st.success(msg)
        st.caption(
            "「盘点数据合并」：临时文件 → ai_stock_inventory.*；"
            "「所有数据合并」：重建 ai_stock.xlsx 的 merge sheet 与 "
            "ai_stock.db 的 merge 表（实时优先去重）；实时与盘点数据保持隔离。"
        )


def _paper_table(headers: list[str], rows: list[str], scroll: bool = True) -> None:
    if not rows:
        st.caption("暂无数据")
        return
    th = ("position:sticky;top:0;background:#f7f8fa;padding:6px 8px;"
          "font-weight:600;text-align:center;border-bottom:1px solid #e6e6e6;"
          "white-space:nowrap")
    header_html = "".join(f"<th style='{th}'>{h}</th>" for h in headers)
    container_style = "max-height:320px;overflow:auto;" if scroll else ""
    st.markdown(
        f"<div style='{container_style}border:1px solid #eee;"
        "border-radius:8px;margin-top:4px'>"
        "<table style='width:100%;border-collapse:collapse;font-size:0.82rem'>"
        f"<thead><tr>{header_html}</tr></thead><tbody>{''.join(rows)}</tbody></table></div>",
        unsafe_allow_html=True,
    )


def _paper_live_price_maps() -> tuple[dict, dict]:
    """从行情快照取最新价与昨收价（模拟盘实时账本使用）。"""
    snapshot = st.session_state.get("watch_snapshot", {}).get("spot", pd.DataFrame())
    if snapshot.empty or "最新价" not in snapshot.columns:
        return {}, {}
    latest, prev = {}, {}
    codes = snapshot["代码"].astype(str)
    prices = pd.to_numeric(snapshot["最新价"], errors="coerce")
    prevs = (
        pd.to_numeric(snapshot["昨收"], errors="coerce")
        if "昨收" in snapshot.columns else pd.Series(dtype=float)
    )
    for idx, (code, price) in enumerate(zip(codes, prices)):
        if pd.notna(price) and price > 0:
            latest[code] = float(price)
        if len(prevs) > idx and pd.notna(prevs.iloc[idx]) and prevs.iloc[idx] > 0:
            prev[code] = float(prevs.iloc[idx])
    return latest, prev


def _paper_holdings_table(positions: list[dict],
                          prev_close_map: dict | None = None,
                          show_ai_risk: bool = False) -> None:
    rows = []
    for idx, pos in enumerate(positions):
        qty = int(pos["quantity"])
        avail = int(pos["available"])
        cost = float(pos["avg_cost"])
        last = float(pos["last_price"])
        prev_close = float(
            (prev_close_map or {}).get(str(pos["code"]))
            or pos.get("prev_close") or 0
        )
        if prev_close <= 0:
            prev_close = last
        market = qty * last
        pnl = (last - cost) * qty
        today_pnl = (last - prev_close) * qty
        color = UP_COLOR if pnl > 0 else DOWN_COLOR if pnl < 0 else "#111111"
        today_color = (
            UP_COLOR if today_pnl > 0 else DOWN_COLOR if today_pnl < 0 else "#111111"
        )
        bg = "#ffffff" if idx % 2 == 0 else "#fafbfc"
        td = f"padding:5px 8px;border-bottom:1px solid #f0f0f0;text-align:center;background:{bg}"
        risk_cells = ""
        if show_ai_risk:
            stop_loss = to_float(pos.get("stop_loss"))
            take_profit = to_float(pos.get("take_profit"))
            horizon = str(pos.get("advice_horizon") or "")
            advice_date = str(pos.get("advice_date") or "")[:10]
            stop_txt = f"{stop_loss:.2f}" if stop_loss else "--"
            tp_txt = f"{take_profit:.2f}" if take_profit else "--"
            if stop_loss and last > 0:
                dist = (last - stop_loss) / last * 100
                dist_color = (
                    DOWN_COLOR if dist <= 0
                    else "#f59e0b" if dist < 3 else "#111111"
                )
                dist_txt = f"{dist:+.2f}%"
            else:
                dist_color = "#111111"
                dist_txt = "--"
            horizon_html = html.escape(horizon or "--")
            if advice_date:
                horizon_html += (
                    f"<br><span style='color:#9ca3af;font-size:0.72rem'>"
                    f"{html.escape(advice_date)}</span>"
                )
            risk_cells = (
                f"<td style='{td}'>{stop_txt}</td>"
                f"<td style='{td}'>{tp_txt}</td>"
                f"<td style='{td}'>{horizon_html}</td>"
                f"<td style='{td};color:{dist_color};font-weight:600'>{dist_txt}</td>"
            )
        rows.append(
            f"<tr><td style='{td}'>{pos['code']}</td>"
            f"<td style='{td}'>{html.escape(str(pos['stock'] or ''))}</td>"
            f"<td style='{td}'>{qty}</td><td style='{td}'>{avail}</td>"
            f"<td style='{td}'>{cost:.2f}</td><td style='{td}'>{last:.2f}</td>"
            f"<td style='{td};color:{today_color};font-weight:600'>"
            f"{today_pnl:+,.2f}</td>"
            f"<td style='{td}'>{market:,.2f}</td>"
            f"<td style='{td};color:{color};font-weight:600'>{pnl:+,.2f}</td>"
            f"{risk_cells}</tr>"
        )
    headers = ["代码", "股票", "持仓数量", "可用数量", "成本价", "最新价",
               "今日盈亏", "市值", "浮动盈亏"]
    if show_ai_risk:
        headers += ["止损价", "止盈价", "建议周期", "距止损%"]
    _paper_table(headers, rows, scroll=False)


def _paper_orders_table(orders: list[dict], mode: str) -> None:
    rows = []
    for idx, order in enumerate(orders):
        action = str(order["action"])
        color = UP_COLOR if action == "买" else DOWN_COLOR if action == "卖" else "#111111"
        bg = "#ffffff" if idx % 2 == 0 else "#fafbfc"
        td = f"padding:5px 8px;border-bottom:1px solid #f0f0f0;text-align:center;background:{bg}"
        rows.append(
            f"<tr><td style='{td}'>{order['trade_date']}</td>"
            f"<td style='{td}'>{order['signal_time'] or ''}</td>"
            f"<td style='{td}'>{html.escape(str(order.get('stock') or ''))}</td>"
            f"<td style='{td}'>{html.escape(str(order.get('code') or ''))}</td>"
            f"<td style='{td};color:{color};font-weight:600'>{action}</td>"
            f"<td style='{td}'>{float(order['price']):.2f}</td>"
            f"<td style='{td}'>{int(order['quantity'])}</td>"
            f"<td style='{td}'>{float(order['amount']):,.2f}</td>"
            f"<td style='{td}'>{float(order['fee']):.2f}</td>"
            f"<td style='{td}'>{mode}</td></tr>"
        )
    _paper_table(
        ["交易日期", "交易时间", "股票", "代码", "买卖", "价格",
         "数量", "金额", "费用", "账本"],
        rows,
    )


def _paper_metric_card(label: str, value: str, color: str = "#111111") -> str:
    return (
        "<div style='border:1px solid #ececec;border-radius:10px;padding:10px 12px;"
        "background:#fff;height:100%'>"
        f"<div style='color:#8a8f98;font-size:0.82rem;white-space:nowrap'>{label}</div>"
        f"<div style='color:{color};font-size:1.22rem;font-weight:700;"
        f"line-height:1.5;white-space:nowrap'>{value}</div></div>"
    )


@st.cache_data(ttl=300, show_spinner=False)
def _get_ai_benchmark_series(start_date: str, end_date: str,
                             watch_codes: tuple) -> dict:
    """AI账户对比基准：沪深300 与 自选等权 净值序列（起点归一化为1）。"""
    dates = []
    hs_arr = []
    watch_arr = []
    try:
        bdf = get_index_kline("a_index", "sh000300", days=600)
        if bdf is not None and not bdf.empty:
            bdf = bdf.sort_values("日期").copy()
            bdf["_d"] = pd.to_datetime(bdf["日期"]).dt.strftime("%Y-%m-%d")
            bdf = bdf[(bdf["_d"] >= start_date) & (bdf["_d"] <= end_date)]
            hs_series = pd.Series(
                pd.to_numeric(bdf["收盘"], errors="coerce").values,
                index=bdf["_d"].values,
            ).dropna()
            if not hs_series.empty:
                dates = list(hs_series.index)
                base_hs = float(hs_series.iloc[0]) or 1.0
                hs_series = hs_series / base_hs
    except Exception:
        hs_series = pd.Series(dtype=float)
        dates = []
    if not dates:
        return {"dates": [], "hs300": [], "watch": []}

    stock_series = {}
    for c in watch_codes or ():
        try:
            df = get_kline(
                str(c), "daily",
                start_date.replace("-", ""), end_date.replace("-", ""),
            )
        except Exception:
            continue
        if df is None or df.empty:
            continue
        try:
            df = df.sort_values("日期").copy()
            df["_d"] = pd.to_datetime(df["日期"]).dt.strftime("%Y-%m-%d")
            s = pd.Series(
                pd.to_numeric(df["收盘"], errors="coerce").values,
                index=df["_d"].values,
            ).dropna()
            if not s.empty and float(s.iloc[0]) > 0:
                stock_series[str(c)] = s / float(s.iloc[0])
        except Exception:
            continue
    if stock_series:
        wdf = pd.DataFrame(stock_series).reindex(dates).ffill()
        w_mean = wdf.mean(axis=1, skipna=True)
        w_valid = wdf.notna().any(axis=1)
        watch_arr = [
            float(v) if (ok and pd.notna(v)) else None
            for v, ok in zip(w_mean.values, w_valid.values)
        ]
    else:
        watch_arr = [None] * len(dates)
    hs_re = hs_series.reindex(dates).ffill()
    hs_arr = [float(v) if pd.notna(v) else None for v in hs_re.values]
    return {"dates": dates, "hs300": hs_arr, "watch": watch_arr}


def _build_ai_closed_trades(mode: str, strategy: str) -> list:
    """把 AI建议账户的买入/卖出订单按 FIFO 配对成逐笔完整交易（含退出原因/MAE/MFE/基准超额）。"""
    try:
        orders = paper_db.get_orders(mode, strategy, 5000)
    except Exception:
        return []
    if not orders:
        return []
    try:
        hist = _load_advice_history()
    except Exception:
        hist = []
    buy_meta_by_code = {}
    for r in hist:
        if str(r.get("action") or "") != "买":
            continue
        code = str(r.get("code") or "").strip()
        d = str(r.get("date") or r.get("datetime") or "")[:10]
        if not code or not d:
            continue
        buy_meta_by_code.setdefault(code, []).append({
            "date": d,
            "confidence": r.get("confidence"),
            "regime": r.get("regime"),
            "consensus": r.get("consensus"),
        })
    for _c in buy_meta_by_code:
        buy_meta_by_code[_c].sort(key=lambda x: x["date"])

    def _buy_meta(code, entry_date):
        entries = buy_meta_by_code.get(code) or []
        exact = [e for e in entries if e["date"] == entry_date]
        if exact:
            return exact[-1]
        prev = [e for e in entries if e["date"] <= entry_date]
        return prev[-1] if prev else {}

    try:
        events = _load_risk_events()
    except Exception:
        events = []
    guard_map = {}
    for e in events:
        if e.get("status") != "filled":
            continue
        code = str(e.get("code") or "").strip()
        d = str(e.get("date") or e.get("datetime") or "")[:10]
        if code and d:
            guard_map.setdefault((code, d), []).append(e)

    sorted_orders = sorted(
        [o for o in orders if str(o.get("action")) in ("买", "卖")],
        key=lambda o: (
            str(o.get("trade_date") or ""),
            str(o.get("signal_time") or ""),
            0 if o.get("action") == "买" else 1,
        ),
    )
    if not sorted_orders:
        return []
    date_list = [
        str(o.get("trade_date") or "")[:10]
        for o in sorted_orders if o.get("trade_date")
    ]
    all_start = min(date_list) if date_list else dt.date.today().strftime("%Y-%m-%d")
    try:
        start_compact = (
            dt.datetime.strptime(all_start, "%Y-%m-%d").date()
            - dt.timedelta(days=5)
        ).strftime("%Y%m%d")
    except Exception:
        start_compact = (dt.date.today() - dt.timedelta(days=400)).strftime("%Y%m%d")
    end_compact = dt.date.today().strftime("%Y%m%d")
    kline_cache = {}

    def _daily(code):
        if code not in kline_cache:
            try:
                df = get_kline(code, "daily", start_compact, end_compact)
            except Exception:
                df = pd.DataFrame()
            if df is not None and not df.empty:
                df = df.copy()
                df["_d"] = pd.to_datetime(
                    df["日期"], errors="coerce"
                ).dt.strftime("%Y-%m-%d")
            kline_cache[code] = df
        return kline_cache[code]

    hs_dates, hs_closes = [], []
    try:
        bdf = get_index_kline("a_index", "sh000300", days=600)
        if bdf is not None and not bdf.empty:
            bdf = bdf.sort_values("日期")
            hs_dates = list(pd.to_datetime(bdf["日期"]).dt.strftime("%Y-%m-%d"))
            hs_closes = list(pd.to_numeric(bdf["收盘"], errors="coerce"))
    except Exception:
        pass
    import bisect

    def _bench_close(target):
        if not hs_dates:
            return None
        pos = bisect.bisect_right(hs_dates, target) - 1
        if pos < 0:
            return None
        v = hs_closes[pos]
        try:
            return float(v) if pd.notna(v) else None
        except Exception:
            return None

    lots = {}
    closed = []
    for o in sorted_orders:
        code = str(o.get("code") or "").strip()
        stock_name = str(o.get("stock") or code)
        qty = int(o.get("quantity") or 0)
        if not code or qty <= 0:
            continue
        trade_date = str(o.get("trade_date") or "")[:10]
        try:
            price = float(o.get("price") or 0)
        except Exception:
            price = 0.0
        if str(o.get("action")) == "买":
            try:
                amount = float(o.get("amount") or price * qty)
                fee = float(o.get("fee") or 0)
            except Exception:
                amount, fee = price * qty, 0.0
            cost = (amount + fee) / qty if qty else price
            lots.setdefault(code, []).append({
                "qty": qty, "date": trade_date, "cost": cost,
                "price": price, "stock": stock_name,
            })
            continue
        q = lots.get(code) or []
        if not q:
            continue
        remaining = qty
        matched_cost = 0.0
        matched_qty = 0
        entry_date = None
        while remaining > 0 and q:
            lot = q[0]
            take = min(remaining, lot["qty"])
            if entry_date is None:
                entry_date = lot["date"]
            matched_cost += take * lot["cost"]
            matched_qty += take
            lot["qty"] -= take
            remaining -= take
            if lot["qty"] <= 0:
                q.pop(0)
        if matched_qty <= 0 or not entry_date:
            continue
        entry_cost = matched_cost / matched_qty
        try:
            sell_fee = float(o.get("fee") or 0)
            rp = float(o.get("realized_pnl") or 0)
        except Exception:
            sell_fee, rp = 0.0, 0.0
        if rp == 0:
            rp = (price - entry_cost) * matched_qty - sell_fee
        exit_reason = "AI建议卖出"
        evs = guard_map.get((code, trade_date)) or []
        if evs:
            gmap = {
                "stop_loss": "止损/失效",
                "take_profit": "压力位止盈",
                "time_stop": "到期时间止损",
            }
            gk = str(evs[0].get("guard_kind") or "")
            exit_reason = gmap.get(gk, gk or exit_reason)
        meta = _buy_meta(code, entry_date)
        regime = str(meta.get("regime") or "未知/无快照")
        try:
            conf_val = (
                float(meta.get("confidence"))
                if meta.get("confidence") is not None else None
            )
        except Exception:
            conf_val = None
        conf_bucket = (
            _conf_bucket(conf_val) if conf_val is not None else "未知"
        )
        try:
            industry = news_context.get_stock_industry(code, stock_name)
        except Exception:
            industry = "未知"
        try:
            hold_days = _trade_days_between(entry_date, trade_date)
        except Exception:
            hold_days = None
        ret_pct = (price / entry_cost - 1) * 100 if entry_cost > 0 else None
        mae = mfe = None
        try:
            kdf = _daily(code)
            if kdf is not None and not kdf.empty and "_d" in kdf.columns:
                win = kdf[(kdf["_d"] >= entry_date) & (kdf["_d"] <= trade_date)]
                if win.empty:
                    win = kdf[kdf["_d"] == trade_date]
                if not win.empty:
                    lo = pd.to_numeric(win["最低"], errors="coerce").min()
                    hi = pd.to_numeric(win["最高"], errors="coerce").max()
                    if pd.notna(lo):
                        mae = (float(lo) / entry_cost - 1) * 100
                    if pd.notna(hi):
                        mfe = (float(hi) / entry_cost - 1) * 100
        except Exception:
            pass
        excess = None
        try:
            b0 = _bench_close(entry_date)
            b1 = _bench_close(trade_date)
            if b0 and b1 and ret_pct is not None:
                bench_ret = (b1 / b0 - 1) * 100
                excess = ret_pct - bench_ret
        except Exception:
            pass
        closed.append({
            "code": code,
            "stock": stock_name,
            "entry_date": entry_date,
            "exit_date": trade_date,
            "exit_reason": exit_reason,
            "entry_price": round(entry_cost, 3),
            "exit_price": round(price, 3),
            "quantity": matched_qty,
            "holding_days": hold_days,
            "return_pct": ret_pct,
            "realized_pnl": rp,
            "mae": mae,
            "mfe": mfe,
            "excess": excess,
            "confidence": conf_val,
            "confidence_bucket": conf_bucket,
            "regime": regime,
            "industry": industry or "未知",
        })
    closed.sort(key=lambda x: (x.get("exit_date") or "", x.get("code") or ""))
    return closed


def _aggregate_closed_trades(trades: list, key_name: str, label: str) -> list:
    groups = {}
    for t in trades:
        k = str(t.get(key_name) or "未知")
        g = groups.setdefault(k, {
            "n": 0, "win": 0, "ret": 0.0, "pnl": 0.0,
            "hold": 0.0, "hold_n": 0, "mae": 0.0, "mae_n": 0,
            "mfe": 0.0, "mfe_n": 0, "ex": 0.0, "ex_n": 0,
        })
        g["n"] += 1
        try:
            rp = float(t.get("realized_pnl") or 0)
        except Exception:
            rp = 0.0
        if rp > 0:
            g["win"] += 1
        g["pnl"] += rp
        if t.get("return_pct") is not None:
            g["ret"] += float(t["return_pct"])
        if t.get("holding_days") is not None:
            g["hold"] += float(t["holding_days"])
            g["hold_n"] += 1
        if t.get("mae") is not None:
            g["mae"] += float(t["mae"])
            g["mae_n"] += 1
        if t.get("mfe") is not None:
            g["mfe"] += float(t["mfe"])
            g["mfe_n"] += 1
        if t.get("excess") is not None:
            g["ex"] += float(t["excess"])
            g["ex_n"] += 1
    rows = []
    for k, g in sorted(groups.items(), key=lambda kv: -kv[1]["n"]):
        rows.append({
            label: k,
            "交易笔数": g["n"],
            "胜率": f"{g['win'] / g['n'] * 100:.1f}%",
            "平均收益率": f"{g['ret'] / g['n']:+.2f}%",
            "已实现盈亏": f"{g['pnl']:+,.2f}",
            "平均持仓交易日": (
                f"{g['hold'] / g['hold_n']:.1f}" if g["hold_n"] else "--"
            ),
            "平均MAE": (
                f"{g['mae'] / g['mae_n']:+.2f}%" if g["mae_n"] else "--"
            ),
            "平均MFE": (
                f"{g['mfe'] / g['mfe_n']:+.2f}%" if g["mfe_n"] else "--"
            ),
            "平均超额": (
                f"{g['ex'] / g['ex_n']:+.2f}%" if g["ex_n"] else "--"
            ),
        })
    return rows


def _render_ai_performance(mode: str, strategy: str,
                           current_equity: float) -> None:
    """AI建议账户：资金曲线（vs 沪深300 vs 自选等权）+ 绩效指标 + 行情状态归因。"""
    try:
        hist = paper_db.get_equity_history(mode, strategy)
    except Exception:
        hist = []
    eq_map = {}
    for r in hist:
        d = str(r.get("trade_date") or "")[:10]
        try:
            v = float(r.get("total_asset") or 0)
        except Exception:
            v = 0.0
        if d and v > 0:
            eq_map[d] = v
    today_s = dt.date.today().strftime("%Y-%m-%d")
    if current_equity and current_equity > 0:
        eq_map[today_s] = float(current_equity)
    if not eq_map:
        st.caption("AI账户暂无权益记录，产生交易后开始绘制资金曲线。")
        return
    sorted_dates = sorted(eq_map.keys())
    start_date = sorted_dates[0]
    end_date = max(sorted_dates[-1], today_s)
    try:
        watch_codes = tuple(dict.fromkeys(st.session_state.get("watchlist", [])))
    except Exception:
        watch_codes = ()
    bench = _get_ai_benchmark_series(start_date, end_date, watch_codes)
    dates = list(bench.get("dates") or [])
    if start_date not in dates:
        dates = [start_date] + [d for d in dates if d > start_date]
    if not dates:
        dates = sorted_dates

    eq_s = pd.Series(eq_map, dtype=float).sort_index()
    eq_aligned = eq_s.reindex(dates).ffill().bfill()
    base_eq = None
    eq_vals = []
    for v in eq_aligned.values:
        try:
            fv = float(v)
        except Exception:
            fv = None
        if base_eq is None and fv and fv > 0:
            base_eq = fv
        eq_vals.append(fv)
    if not base_eq:
        st.caption("AI账户暂无有效权益数据。")
        return
    ai_norm = [
        (v / base_eq) if (v is not None and v > 0) else None for v in eq_vals
    ]
    hs_vals = list(bench.get("hs300") or [])
    if len(hs_vals) != len(bench.get("dates") or []):
        hs_vals = []
    # 若在 dates 前补了 start_date，需要对齐基准序列
    if len(hs_vals) == len(bench.get("dates") or []) and bench.get("dates"):
        bdates = list(bench.get("dates"))
        hs_map = dict(zip(bdates, hs_vals))
        watch_map = dict(zip(bdates, list(bench.get("watch") or [])))
        hs_plot = [hs_map.get(d) for d in dates]
        watch_plot = [watch_map.get(d) for d in dates]
    else:
        hs_plot = [None] * len(dates)
        watch_plot = [None] * len(dates)

    with st.container(border=True):
        st.subheader("AI账户资金曲线与基准对比")
        st.caption(
            "净值起点=1（起始日=账户首个权益快照）；基准：沪深300、自选等权（当前自选股等权持有）；"
            "权益按交易日向前填充。"
        )
        fig = go.Figure()
        fig.add_trace(go.Scatter(
            x=dates, y=ai_norm, mode="lines", name="AI账户",
            line={"width": 2.4, "color": "#0ea5e9"},
        ))
        if any(v is not None for v in hs_plot):
            fig.add_trace(go.Scatter(
                x=dates, y=hs_plot, mode="lines", name="沪深300",
                line={"width": 1.6, "color": "#f59e0b"},
            ))
        if any(v is not None for v in watch_plot):
            fig.add_trace(go.Scatter(
                x=dates, y=watch_plot, mode="lines", name="自选等权",
                line={"width": 1.6, "color": "#22c55e"},
            ))
        fig.update_layout(
            height=320,
            margin={"l": 10, "r": 10, "t": 10, "b": 10},
            hovermode="x unified",
            yaxis_title="净值（起点=1）",
            legend={"orientation": "h", "yanchor": "bottom", "y": 1.02},
        )
        st.plotly_chart(fig, width="stretch", key="ai_equity_curve")

        # ---- 绩效指标 ----
        s = pd.Series(eq_vals, index=dates, dtype=float).ffill()
        rets = s.pct_change().dropna()
        final_eq = next((v for v in reversed(eq_vals) if v), base_eq)
        total_ret = (final_eq / base_eq - 1) * 100
        running_max = s.cummax()
        max_dd = float((s / running_max - 1).min() * 100) if len(s) else None
        sharpe = None
        if len(rets) >= 3:
            std = float(rets.std(ddof=0))
            if std > 0:
                sharpe = float(rets.mean() / std * np.sqrt(252))
        try:
            orders = paper_db.get_orders(mode, strategy, 5000)
        except Exception:
            orders = []
        sells_pnl = []
        for o in orders:
            if str(o.get("action")) != "卖":
                continue
            try:
                rp = float(o.get("realized_pnl") or 0)
            except Exception:
                rp = 0.0
            if rp != 0:
                sells_pnl.append(rp)
        win_rate = (
            sum(1 for p in sells_pnl if p > 0) / len(sells_pnl) * 100
            if sells_pnl else None
        )
        pl_ratio = None
        if sells_pnl:
            wins = [p for p in sells_pnl if p > 0]
            losses = [abs(p) for p in sells_pnl if p < 0]
            if wins and losses:
                pl_ratio = (sum(wins) / len(wins)) / (sum(losses) / len(losses))
        turnover_amt = 0.0
        fee_sum = 0.0
        for o in orders:
            try:
                turnover_amt += abs(float(o.get("amount") or 0))
                fee_sum += abs(float(o.get("fee") or 0))
            except Exception:
                pass
        avg_eq = float(s.mean()) if len(s) else base_eq
        turnover_rate = (turnover_amt / avg_eq * 100) if avg_eq > 0 else None
        fee_ratio = (fee_sum / turnover_amt * 100) if turnover_amt > 0 else None

        def _fmt_pct(v, sign=False):
            return f"{v:+.2f}%" if (v is not None and sign) else (
                f"{v:.2f}%" if v is not None else "--"
            )

        m1 = st.columns(4)
        m1[0].metric("区间收益", _fmt_pct(total_ret, sign=True))
        m1[1].metric("最大回撤", _fmt_pct(max_dd))
        m1[2].metric("年化夏普", f"{sharpe:.2f}" if sharpe is not None else "--")
        m1[3].metric(
            "已平仓胜率", f"{win_rate:.1f}%" if win_rate is not None else "--"
        )
        m2 = st.columns(4)
        m2[0].metric("盈亏比", f"{pl_ratio:.2f}" if pl_ratio is not None else "--")
        m2[1].metric(
            "累计换手率", f"{turnover_rate:.1f}%" if turnover_rate is not None else "--"
        )
        m2[2].metric(
            "手续费占成交额", f"{fee_ratio:.2f}%" if fee_ratio is not None else "--"
        )
        m2[3].metric("手续费合计", f"{fee_sum:,.2f}")

        # ---- 行情状态归因 ----
        try:
            snap_rows = db_log.get_market_snapshots(365)
        except Exception:
            snap_rows = []
        regime_by_date = {
            str(r.get("trade_date")): (r.get("sentiment_label") or "未知")
            for r in snap_rows if r.get("trade_date")
        }
        daily_ret = s.pct_change()
        hs_s = pd.Series(
            [np.nan if v is None else v for v in hs_plot],
            index=dates, dtype=float,
        ).ffill()
        hs_ret = hs_s.pct_change()
        groups = {}
        for d in dates:
            if d not in daily_ret.index:
                continue
            r_ai = daily_ret.get(d)
            if r_ai is None or pd.isna(r_ai):
                continue
            label = regime_by_date.get(d, "未知/无快照")
            g = groups.setdefault(
                label, {"days": 0, "ai_sum": 0.0, "hs_sum": 0.0, "hs_n": 0, "win": 0}
            )
            g["days"] += 1
            g["ai_sum"] += float(r_ai) * 100
            if float(r_ai) > 0:
                g["win"] += 1
            r_hs = hs_ret.get(d) if d in hs_ret.index else None
            if r_hs is not None and not pd.isna(r_hs):
                g["hs_sum"] += float(r_hs) * 100
                g["hs_n"] += 1
        ord_groups = {}
        for o in orders:
            if str(o.get("action")) != "卖":
                continue
            try:
                rp = float(o.get("realized_pnl") or 0)
            except Exception:
                rp = 0.0
            if rp == 0:
                continue
            label = regime_by_date.get(str(o.get("trade_date")), "未知/无快照")
            og = ord_groups.setdefault(label, {"sells": 0, "win": 0, "pnl": 0.0})
            og["sells"] += 1
            og["pnl"] += rp
            if rp > 0:
                og["win"] += 1
        regime_rows = []
        for label, g in groups.items():
            og = ord_groups.get(label, {"sells": 0, "win": 0, "pnl": 0.0})
            regime_rows.append({
                "行情状态": label,
                "交易日数": g["days"],
                "AI日均涨跌": f"{g['ai_sum'] / g['days']:+.2f}%",
                "沪深300日均": (
                    f"{g['hs_sum'] / g['hs_n']:+.2f}%" if g["hs_n"] else "--"
                ),
                "AI日胜率": f"{g['win'] / g['days'] * 100:.1f}%",
                "已平仓卖出": og["sells"],
                "卖出胜率": (
                    f"{og['win'] / og['sells'] * 100:.1f}%" if og["sells"] else "--"
                ),
                "已实现盈亏": f"{og['pnl']:+,.2f}",
            })
        if regime_rows:
            st.markdown("**按行情状态归因**")
            st.dataframe(
                pd.DataFrame(regime_rows), hide_index=True, width="stretch"
            )
            st.caption(
                "行情状态来自本地每日大盘快照（情绪分档）；历史缺失的日期归为「未知/无快照」。"
            )
        try:
            closed_trades = _build_ai_closed_trades(mode, strategy)
        except Exception:
            closed_trades = []
        st.markdown("**已平仓交易归因（逐笔配对）**")
        if closed_trades:
            st.caption(
                "买入→卖出按 FIFO 配对；退出原因优先取风控触发记录（止损/止盈/到期），"
                "否则记为 AI建议卖出；MAE=持仓期最大不利回撤，MFE=最大有利浮盈。"
            )
            st.dataframe(
                pd.DataFrame(
                    _aggregate_closed_trades(closed_trades, "exit_reason", "退出原因")
                ),
                hide_index=True, width="stretch",
            )
            ca, cb = st.columns(2)
            with ca:
                st.caption("按买入置信度分桶")
                st.dataframe(
                    pd.DataFrame(
                        _aggregate_closed_trades(
                            closed_trades, "confidence_bucket", "置信度分桶"
                        )
                    ),
                    hide_index=True, width="stretch",
                )
            with cb:
                st.caption("按买入时行情状态")
                st.dataframe(
                    pd.DataFrame(
                        _aggregate_closed_trades(closed_trades, "regime", "行情状态")
                    ),
                    hide_index=True, width="stretch",
                )
            with st.expander(
                f"逐笔已平仓明细（最近30笔 / 共{len(closed_trades)}笔）",
                expanded=False,
            ):
                detail_rows = []
                for t in reversed(closed_trades[-30:]):
                    detail_rows.append({
                        "买入日期": t.get("entry_date"),
                        "卖出日期": t.get("exit_date"),
                        "代码": t.get("code"),
                        "名称": t.get("stock"),
                        "买入价": t.get("entry_price"),
                        "卖出价": t.get("exit_price"),
                        "股数": t.get("quantity"),
                        "持仓交易日": t.get("holding_days"),
                        "退出原因": t.get("exit_reason"),
                        "收益率": (
                            f"{t['return_pct']:+.2f}%"
                            if t.get("return_pct") is not None else "--"
                        ),
                        "已实现盈亏": f"{float(t.get('realized_pnl') or 0):+,.2f}",
                        "MAE": (
                            f"{t['mae']:+.2f}%"
                            if t.get("mae") is not None else "--"
                        ),
                        "MFE": (
                            f"{t['mfe']:+.2f}%"
                            if t.get("mfe") is not None else "--"
                        ),
                        "相对沪深300": (
                            f"{t['excess']:+.2f}%"
                            if t.get("excess") is not None else "--"
                        ),
                        "置信度": (
                            f"{float(t['confidence']):.2f}"
                            if t.get("confidence") is not None else "--"
                        ),
                        "行情状态": t.get("regime"),
                        "行业": t.get("industry"),
                    })
                st.dataframe(
                    pd.DataFrame(detail_rows), hide_index=True, width="stretch"
                )
        else:
            st.caption("暂无已平仓交易（需要先有买入后再卖出的成交记录）。")


def render_paper_account(mode: str, strategy: str,
                         prev_close_map: dict | None = None) -> None:
    account = paper_db.get_account(mode, strategy)
    if not account:
        st.caption("账户不存在")
        return
    positions = paper_db.get_positions(mode, strategy)
    orders = paper_db.get_orders(mode, strategy, 100)
    market_value = sum(int(p["quantity"]) * float(p["last_price"]) for p in positions)
    floating = sum(
        (float(p["last_price"]) - float(p["avg_cost"])) * int(p["quantity"])
        for p in positions
    )
    total = float(account["cash"]) + market_value
    initial = float(account.get("initial_asset") or account["initial_cash"]) or 1.0
    return_rate = (total - initial) / initial * 100

    floating_color = (
        UP_COLOR if floating > 0 else DOWN_COLOR if floating < 0 else FLAT_COLOR
    )
    realized = float(account["realized_pnl"])
    realized_color = (
        UP_COLOR if realized > 0 else DOWN_COLOR if realized < 0 else FLAT_COLOR
    )
    return_color = (
        UP_COLOR if return_rate > 0
        else DOWN_COLOR if return_rate < 0 else FLAT_COLOR
    )
    row1 = st.columns(3)
    row1[0].markdown(
        _paper_metric_card("总资产", f"{total:,.2f}"), unsafe_allow_html=True
    )
    row1[1].markdown(
        _paper_metric_card("可用现金", f"{float(account['cash']):,.2f}"),
        unsafe_allow_html=True,
    )
    row1[2].markdown(
        _paper_metric_card("持仓市值", f"{market_value:,.2f}"),
        unsafe_allow_html=True,
    )
    row2 = st.columns(3)
    row2[0].markdown(
        _paper_metric_card("浮动盈亏", f"{floating:+,.2f}", floating_color),
        unsafe_allow_html=True,
    )
    row2[1].markdown(
        _paper_metric_card("已实现盈亏", f"{realized:+,.2f}", realized_color),
        unsafe_allow_html=True,
    )
    row2[2].markdown(
        _paper_metric_card("收益率", f"{return_rate:+.2f}%", return_color),
        unsafe_allow_html=True,
    )

    if strategy == AI_STRATEGY_NAME and mode == paper_db.MODE_LIVE:
        try:
            _render_ai_performance(mode, strategy, total)
        except Exception as exc:
            st.caption(f"AI账户资金曲线暂不可用：{exc}")

    st.markdown("**持仓**")
    _paper_holdings_table(
        positions, prev_close_map,
        show_ai_risk=(strategy == AI_STRATEGY_NAME),
    )
    st.markdown("**成交记录**")
    _paper_orders_table(orders, mode)

    b1, b2 = st.columns(2)
    if b1.button("复位该账户", key=f"paper_reset_{mode}_{strategy}", width=BTN_WIDTH):
        _dialog_reset_paper(mode, strategy)
    if b2.button("清除该账户数据", key=f"paper_clear_{mode}_{strategy}", width=BTN_WIDTH):
        _dialog_clear_paper(mode, strategy)


@st.dialog("确认复位该账户")
def _dialog_reset_paper(mode: str, strategy: str) -> None:
    st.warning(
        f"将把「{strategy}」（{mode}账本）恢复为初始资金 + 当前基础持仓，"
        "并清空该账户的成交与权益历史。"
    )
    c1, c2 = st.columns(2)
    if c1.button("确认复位", type="primary", key=f"confirm_reset_{mode}_{strategy}",
                 width="stretch"):
        try:
            _, prev_prices = _paper_live_price_maps()
            paper_db.reset_account(
                mode, strategy, dt.date.today().strftime("%Y-%m-%d"),
                prev_prices if mode == paper_db.MODE_LIVE else None,
            )
            msg = f"已复位账户：{strategy}"
        except Exception as exc:
            msg = f"复位失败：{exc}"
        st.session_state["paper_msg"] = msg
        st.rerun(scope="app")
    if c2.button("取消", key=f"cancel_reset_{mode}_{strategy}", width="stretch"):
        st.rerun()


@st.dialog("确认清除该账户数据")
def _dialog_clear_paper(mode: str, strategy: str) -> None:
    st.warning(f"将删除「{strategy}」（{mode}账本）的账户、持仓与全部成交记录。")
    c1, c2 = st.columns(2)
    if c1.button("确认清除", type="primary", key=f"confirm_clear_{mode}_{strategy}",
                 width="stretch"):
        try:
            paper_db.clear_account(mode, strategy)
            msg = f"已清除账户数据：{strategy}"
        except Exception as exc:
            msg = f"清除失败：{exc}"
        st.session_state["paper_msg"] = msg
        st.rerun(scope="app")
    if c2.button("取消", key=f"cancel_clear_{mode}_{strategy}", width="stretch"):
        st.rerun()


@st.dialog("确认重置回放账本")
def _dialog_reset_replay() -> None:
    st.warning("将清空回放账本的全部账户、持仓、成交与权益记录。")
    c1, c2 = st.columns(2)
    if c1.button("确认重置", type="primary", key="confirm_reset_replay",
                 width="stretch"):
        try:
            paper_db.clear_mode(paper_db.MODE_REPLAY)
            msg = "已重置回放账本"
        except Exception as exc:
            msg = f"重置失败：{exc}"
        st.session_state["paper_msg"] = msg
        st.rerun(scope="app")
    if c2.button("取消", key="cancel_reset_replay", width="stretch"):
        st.rerun()


@st.dialog("确认复位所有账户")
def _dialog_reset_all_paper() -> None:
    st.warning(
        "将把所有策略账户（实时 + 回放账本）恢复为初始资金 + 当前基础持仓，"
        "并清空对应的成交与权益历史。"
    )
    c1, c2 = st.columns(2)
    if c1.button("确认复位所有", type="primary", key="confirm_reset_all_paper",
                 width="stretch"):
        try:
            _, prev_prices = _paper_live_price_maps()
            count = paper_db.reset_all_accounts(
                dt.date.today().strftime("%Y-%m-%d"), prev_prices
            )
            msg = f"已复位 {count} 个模拟账户"
        except Exception as exc:
            msg = f"复位失败：{exc}"
        st.session_state["paper_msg"] = msg
        st.rerun(scope="app")
    if c2.button("取消", key="cancel_reset_all_paper", width="stretch"):
        st.rerun()


def _sim_status() -> tuple[str, str]:
    """按当前是否交易时段返回模拟交易状态文案与颜色。"""
    if not st.session_state.get("sim_running"):
        return "已停止", FLAT_COLOR
    if is_trading_time():
        return "模拟交易中（实时）", DOWN_COLOR
    return "已开启 · 当前交易时段外，暂停执行", "#f59e0b"


@st.fragment(run_every=30)
def _render_sim_status() -> None:
    """定时刷新状态，开市/收盘时自动切换，无需手动刷新页面。"""
    status, color = _sim_status()
    st.markdown(
        f"状态：<span style='color:{color};font-weight:600'>{status}</span>",
        unsafe_allow_html=True,
    )


@st.fragment(run_every=30)
def _render_paper_accounts(mode: str, prev_prices: dict | None) -> None:
    """定时刷新账户区，使开市后自动成交的订单与持仓随之更新。"""
    accounts = paper_db.list_accounts(mode)
    if not accounts:
        st.info("该账本暂无策略账户。开启模拟交易或执行盘点后生成。")
        return
    tab_css = ["<style>"]
    for idx, acc in enumerate(accounts, start=1):
        tab_bg = strategies.STRATEGY_COLORS.get(acc["strategy"], "#111111")
        tab_fg = contrast_text_color(tab_bg)
        tab_css.append(
            f".st-key-paper_panel [data-testid='stTab']:nth-of-type({idx}) "
            f"{{background-color:{tab_bg} !important;color:{tab_fg} !important;"
            "font-weight:600;border-radius:8px 8px 0 0;margin-right:6px;"
            "padding:6px 12px;display:flex;align-items:center;"
            "justify-content:center;}}"
            f".st-key-paper_panel [data-testid='stTab']:nth-of-type({idx}) p "
            f"{{color:{tab_fg} !important;}}"
        )
    tab_css.append("</style>")
    st.markdown("".join(tab_css), unsafe_allow_html=True)
    tabs = st.tabs([acc["strategy"] for acc in accounts])
    tab_prev_map = prev_prices if mode == paper_db.MODE_LIVE and prev_prices else {}
    for tab, acc in zip(tabs, accounts):
        with tab:
            render_paper_account(mode, acc["strategy"], tab_prev_map)


@st.fragment(run_every=30)
def _render_strategy_ranking() -> None:
    """量化策略实时排行榜：按实时账本各策略总资产排名。"""
    with st.container(border=True, key="strategy_ranking"):
        st.markdown("**量化策略实时排行榜**")
        st.caption("实时账本 · 按总资产排名")
        try:
            live_prices, prev_prices = _paper_live_price_maps()
            paper_db.mark_prices(
                paper_db.MODE_LIVE, live_prices,
                dt.date.today().strftime("%Y-%m-%d"), prev_prices,
            )
        except Exception:
            pass
        today = dt.date.today().strftime("%Y-%m-%d")
        rows = []
        for acc in paper_db.list_accounts(paper_db.MODE_LIVE):
            strategy = acc["strategy"]
            positions = paper_db.get_positions(paper_db.MODE_LIVE, strategy)
            market_value = sum(
                int(p["quantity"]) * float(p["last_price"]) for p in positions
            )
            cash = float(acc["cash"])
            total = cash + market_value
            count_today = paper_db.count_orders(
                paper_db.MODE_LIVE, strategy, today
            )
            count_total = paper_db.count_orders(paper_db.MODE_LIVE, strategy)
            rows.append(
                (strategy, total, market_value, cash, count_today, count_total)
            )
        if not rows:
            st.caption("开启模拟交易后，将按各策略总资产排名。")
            return
        rows.sort(key=lambda r: r[1], reverse=True)
        th = ("position:sticky;top:0;background:#f7f8fa;padding:6px 8px;"
              "font-weight:600;text-align:center;border-bottom:1px solid #e6e6e6;"
              "white-space:nowrap")
        header = "".join(
            f"<th style='{th}'>{h}</th>"
            for h in ("名次", "量化策略名称", "总资产", "持仓金额", "可用金额",
                      "今日交易次数", "总交易次数")
        )
        body = []
        for idx, (strategy, total, market_value, cash, count_today, count_total) in enumerate(rows, start=1):
            color = strategies.STRATEGY_COLORS.get(strategy, "#111111")
            bg = "#ffffff" if idx % 2 == 1 else "#fafbfc"
            td = f"padding:5px 8px;border-bottom:1px solid #f0f0f0;text-align:center;background:{bg}"
            rank_color = UP_COLOR if idx == 1 else "#333"
            body.append(
                f"<tr><td style='{td};color:{rank_color};font-weight:600'>{idx}</td>"
                f"<td style='{td};color:{color};font-weight:600'>{html.escape(strategy)}</td>"
                f"<td style='{td}'>{total:,.2f}</td>"
                f"<td style='{td}'>{market_value:,.2f}</td>"
                f"<td style='{td}'>{cash:,.2f}</td>"
                f"<td style='{td}'>{count_today}</td>"
                f"<td style='{td}'>{count_total}</td></tr>"
            )
        st.markdown(
            "<div style='border:1px solid #eee;border-radius:8px'>"
            "<table style='width:100%;border-collapse:collapse;font-size:0.82rem'>"
            f"<thead><tr>{header}</tr></thead><tbody>{''.join(body)}</tbody></table></div>",
            unsafe_allow_html=True,
        )


@st.fragment
def render_paper_panel(stock_index: pd.DataFrame) -> None:
    with st.container(border=True, key="paper_panel"):
        st.subheader("模拟盘")
        msg = st.session_state.pop("paper_msg", None)
        if msg:
            st.success(msg)

        mode_label = st.radio(
            "账本", ["实时模拟", "回放账本"], horizontal=True, key="paper_mode"
        )
        mode = paper_db.MODE_LIVE if mode_label == "实时模拟" else paper_db.MODE_REPLAY
        selected = selected_strategies()
        running = bool(st.session_state.get("sim_running"))

        st.markdown("**基础仓位设置**（作为所有策略账户的初始持仓模板）")
        settings = paper_db.get_settings()
        s1, s2, s3, s4 = st.columns(4)
        initial_cash = s1.number_input(
            "每策略初始现金", min_value=1000.0,
            value=float(settings["initial_cash"]), step=10000.0,
            key="paper_initial_cash",
        )
        buy_qty = s2.number_input(
            "每笔买入股数", min_value=100, value=int(settings["buy_qty"]),
            step=100, key="paper_buy_qty",
        )
        default_sell_mode = (
            settings.get("sell_mode") if settings.get("sell_mode") in ("全部可用", "固定数量")
            else "全部可用"
        )
        sell_mode = s3.selectbox(
            "卖出方式", ["全部可用", "固定数量"],
            index=0 if default_sell_mode == "全部可用" else 1,
            key="paper_sell_mode",
        )
        sell_qty = s4.number_input(
            "每笔卖出股数", min_value=100, value=int(settings["sell_qty"]),
            step=100, key="paper_sell_qty",
            disabled=(sell_mode == "全部可用"),
        )
        st.caption(
            "初始总资产 = 初始现金 + 基础持仓市值；收益率以此为基准。"
            "卖出方式默认「全部可用」（卖出信号即清仓），也可切换为固定股数。"
        )
        with st.expander("费用与滑点设置", expanded=False):
            f1, f2, f3, f4 = st.columns(4)
            commission_rate = f1.number_input(
                "佣金率", min_value=0.0, value=float(settings["commission_rate"]),
                format="%.5f", step=0.00005, key="paper_comm_rate",
            )
            min_commission = f2.number_input(
                "最低佣金", min_value=0.0, value=float(settings["min_commission"]),
                step=1.0, key="paper_min_comm",
            )
            stamp_tax_rate = f3.number_input(
                "印花税(卖出)", min_value=0.0, value=float(settings["stamp_tax_rate"]),
                format="%.5f", step=0.0001, key="paper_stamp_tax",
            )
            slippage = f4.number_input(
                "滑点", min_value=0.0, value=float(settings["slippage"]),
                format="%.4f", step=0.0005, key="paper_slippage",
            )

        names = (
            dict(zip(stock_index["代码"], stock_index["名称"]))
            if not stock_index.empty else {}
        )
        base_map = {row["code"]: row for row in paper_db.get_base_positions()}
        rows = []
        for code in st.session_state.get("watchlist", []):
            base = base_map.get(code, {})
            rows.append({
                "股票代码": code,
                "股票名称": names.get(code, base.get("stock") or code),
                "成本价": float(base.get("cost") or 0.0),
                "持股数量": int(base.get("quantity") or 0),
            })
        editor = st.data_editor(
            pd.DataFrame(rows, columns=["股票代码", "股票名称", "成本价", "持股数量"]),
            hide_index=True,
            key="paper_base_editor",
            column_config={
                "股票代码": st.column_config.TextColumn(disabled=True),
                "股票名称": st.column_config.TextColumn(disabled=True),
                "成本价": st.column_config.NumberColumn(
                    min_value=0.0, step=0.01, format="%.2f"
                ),
                "持股数量": st.column_config.NumberColumn(min_value=0, step=100),
            },
        )

        def _save_params() -> None:
            paper_db.save_settings({
                "initial_cash": float(initial_cash),
                "buy_qty": int(buy_qty),
                "sell_qty": int(sell_qty),
                "sell_mode": str(sell_mode),
                "commission_rate": float(commission_rate),
                "min_commission": float(min_commission),
                "stamp_tax_rate": float(stamp_tax_rate),
                "slippage": float(slippage),
            })
            records = [
                {
                    "code": str(row["股票代码"]),
                    "stock": str(row["股票名称"]),
                    "cost": float(row["成本价"] or 0),
                    "quantity": int(row["持股数量"] or 0),
                }
                for _, row in editor.iterrows()
            ]
            paper_db.save_base_positions(records)

        if st.button("保存基础仓位与参数", key="paper_save_btn", width=BTN_WIDTH):
            try:
                _save_params()
                st.session_state["paper_msg"] = "已保存基础仓位与参数"
            except Exception as exc:
                st.session_state["paper_msg"] = f"保存失败：{exc}"
            st.rerun()

        st.divider()
        toggle_col, status_col, reset_col = st.columns(
            [1, 2.6, 1], vertical_alignment="center"
        )
        if toggle_col.button(
            "停止模拟交易" if running else "开启模拟交易",
            key="sim_toggle_btn",
            type="secondary" if running else "primary",
            width=BTN_WIDTH,
        ):
            if running:
                st.session_state["sim_running"] = False
                try:
                    paper_db.set_sim_running(False)
                except Exception:
                    pass
                st.session_state["paper_msg"] = "已停止模拟交易"
            elif not selected:
                st.session_state["paper_msg"] = "请先在上方「量化策略」中勾选策略"
            else:
                try:
                    _save_params()
                    _, prev_prices = _paper_live_price_maps()
                    paper_db.create_accounts_for(
                        paper_db.MODE_LIVE, selected,
                        dt.date.today().strftime("%Y-%m-%d"),
                        prev_prices,
                    )
                    st.session_state["sim_running"] = True
                    try:
                        paper_db.set_sim_running(True)
                    except Exception:
                        pass
                    st.session_state["paper_msg"] = (
                        f"已开启模拟交易：{len(selected)} 个策略（实时账本）"
                    )
                except Exception as exc:
                    st.session_state["paper_msg"] = f"开启失败：{exc}"
            # 整页重跑以便 page_paper 依据新的 sim_running 重建周期驱动定时器
            st.rerun(scope="app")

        with status_col:
            _render_sim_status()
        with reset_col:
            with st.container(horizontal=True, horizontal_alignment="right"):
                if st.button("复位所有账户", key="paper_reset_all_btn", width=BTN_WIDTH):
                    try:
                        _save_params()
                    except Exception:
                        pass
                    _dialog_reset_all_paper()
        st.caption("开启/停止控制实时账本；回放账本由「盘点数据」自动更新。")

        _render_strategy_ranking()

        prev_prices = None
        if mode == paper_db.MODE_LIVE:
            live_prices, prev_prices = _paper_live_price_maps()
            try:
                paper_db.mark_prices(
                    paper_db.MODE_LIVE, live_prices,
                    dt.date.today().strftime("%Y-%m-%d"),
                    prev_prices,
                )
            except Exception:
                pass

        if mode == paper_db.MODE_REPLAY:
            if st.button("重置回放账本", key="reset_replay_btn", width=BTN_WIDTH):
                _dialog_reset_replay()

        _render_paper_accounts(mode, prev_prices)


def render_watch_panel(chart_type: str, period_label: str, range_label: str) -> None:
    codes = st.session_state.get("watchlist", [])
    snapshot = st.session_state.get("watch_snapshot", {})
    spot = snapshot.get("spot", pd.DataFrame())
    flow = snapshot.get("flow", pd.DataFrame())
    charts = snapshot.get("charts", {})
    prev5_map = snapshot.get("prev5_volume", {})
    prev_day_map = snapshot.get("prev_day_volume", {})
    cap_map = snapshot.get("market_cap", {})
    main_map = snapshot.get("main_net", {})
    updated = snapshot.get("updated")
    stamp = f"{updated:%H:%M:%S}" if updated else "--"

    main_col, log_col = st.columns([2.4, 1.6], gap="medium")

    with main_col:
        if not codes:
            st.info("自选看板为空：在上方输入代码或名称首字母，选择匹配结果后点击「添加」。")
        else:
            errors = snapshot.get("errors") or []
            if errors:
                st.caption("；".join(errors))
            for i in range(0, len(codes), 3):
                cols = st.columns(3)
                for col, code in zip(cols, codes[i:i + 3]):
                    render_watch_card(
                        col, code, spot, flow,
                        charts.get(code, pd.DataFrame()),
                        chart_type, period_label, range_label,
                        prev5_map.get(code),
                        cap_map.get(code),
                        main_map.get(code),
                        prev_day_map.get(code),
                    )
            st.caption(f"自选图表更新于 {stamp}")

    with log_col:
        render_system_log_panel(max(1, (len(codes) + 2) // 3))


def _render_header() -> int:
    title_col, refresh_col = st.columns([4.5, 1], vertical_alignment="bottom")
    with title_col:
        st.title("📈 老李股票行情助手")
    with refresh_col:
        refresh_label = st.selectbox(
            "自动刷新", list(REFRESH_OPTIONS.keys()), index=2, key="refresh_label"
        )
    return REFRESH_OPTIONS[refresh_label]


def _bootstrap_state() -> None:
    if "watchlist" not in st.session_state:
        st.session_state.watchlist = load_watchlist()
    if not st.session_state.get("store_ready"):
        try:
            storage_backup.delete_temp_files()
            excel_log.ensure_workbook(excel_log.MAIN_FILE)
            excel_log.ensure_workbook(excel_log.INVENTORY_FILE)
            db_log.ensure_database(db_log.MAIN_DB)
            db_log.ensure_database(db_log.INVENTORY_DB)
            paper_db.ensure_database()
            st.session_state["store_ready"] = True
        except Exception as exc:
            add_log(f"交易数据文件创建失败：{exc}", "debug")

    if "system_logs" not in st.session_state:
        st.session_state.system_logs = []
        # 启动时回填当天交易记录（沿用原始交易时间），与「交易数据」保持一致
        _backfill_today_trade_logs()
        add_log("行情服务已连接，自选看板就绪", "info")
        add_log(
            f"策略引擎初始化完成，已注册 {len(STRATEGY_RUNNERS)} 个量化策略",
            "debug",
        )

    if "sim_running" not in st.session_state:
        try:
            st.session_state["sim_running"] = paper_db.get_sim_running()
        except Exception:
            st.session_state["sim_running"] = False


def page_market() -> None:
    refresh = _render_header()
    _bootstrap_state()

    if "index_snapshot" not in st.session_state:
        st.session_state["index_snapshot"] = collect_index_snapshot()

    if refresh:
        refresh_frag = st.fragment(refresh_snapshots, run_every=refresh)
        index_panel = st.fragment(render_index_panel, run_every=refresh)
        watch_panel = st.fragment(render_watch_panel, run_every=refresh)
    else:
        refresh_snapshots()
        index_panel = render_index_panel
        watch_panel = render_watch_panel

    index_panel()
    st.divider()

    try:
        stock_index = get_stock_index()
    except Exception as exc:
        stock_index = pd.DataFrame(columns=["代码", "名称", "首字母"])
        st.warning(f"股票列表获取失败，暂时只能按代码添加：{exc}")

    with st.container(border=True, key="watch_controls"):
        st.subheader("自选看板")

        a1, a2, a3 = st.columns([2.4, 2.4, 1], vertical_alignment="bottom")
        query = a1.text_input(
            "添加自选", placeholder="输入代码或名称首字母，如 600519 / gzmt", key="add_query"
        )
        matches = resolve_stocks(query, stock_index)
        labels = [f"{c}　{n}" if n else c for c, n in matches[:30]]
        picked_idx = None
        if labels:
            picked = a2.selectbox("匹配结果", labels, key="add_pick")
            picked_idx = labels.index(picked)
        if a3.button("添加", type="primary", width="stretch",
                     disabled=picked_idx is None, key="add_btn"):
            code = matches[picked_idx][0]
            if code in st.session_state.watchlist:
                st.toast("已在自选看板中")
            else:
                add_to_watchlist(code)
                st.toast("已添加到自选看板")
        if not labels:
            st.caption("无匹配股票" if query.strip() else "输入代码或名称首字母，再从「匹配结果」中选择后点击添加")

        c1, c2, c3 = st.columns([1.4, 1, 1])
        chart_options = ["K线", "分时"]
        saved_chart = st.session_state.get("market_chart_type", "K线")
        chart_type = c1.radio(
            "图表类型", chart_options, horizontal=True,
            index=chart_options.index(saved_chart) if saved_chart in chart_options else 0,
        )
        st.session_state["market_chart_type"] = chart_type
        is_kline = chart_type == "K线"
        period_options = list(PERIODS.keys())
        saved_period = st.session_state.get("market_period", "日K")
        period_label = c2.selectbox(
            "K线周期", period_options, disabled=not is_kline,
            index=period_options.index(saved_period) if saved_period in period_options else 0,
        )
        st.session_state["market_period"] = period_label
        range_options = list(RANGES.keys())
        saved_range = st.session_state.get("market_range", "1年")
        range_label = c3.selectbox(
            "时间范围", range_options, disabled=not is_kline,
            index=range_options.index(saved_range) if saved_range in range_options else 2,
        )
        st.session_state["market_range"] = range_label

        if len(st.session_state.watchlist) >= 2:
            st.caption("拖动下方标签可调整自选看板顺序")
            apply_sort_order(stock_index)

    render_quant_strategy_box()
    render_trade_data_panel()

    st.session_state["panel_params"] = (chart_type, period_label, range_label)
    ensure_watch_snapshot(chart_type, period_label, range_label)
    watch_panel(chart_type, period_label, range_label)

    # 页面渲染完成后再执行耗时的数据刷新，避免整页发白
    if refresh:
        refresh_frag()

    # 盘点计算同样放到最后执行，完成后整页刷新显示结果
    pending_replay = st.session_state.pop("pending_replay", None)
    if pending_replay:
        stats = run_replay(pending_replay)
        st.session_state["replay_done_msg"] = _replay_result_message(
            stats, pending_replay
        )
        st.rerun(scope="app")


def page_paper() -> None:
    refresh = _render_header()
    _bootstrap_state()
    if not st.session_state.get("panel_params"):
        st.session_state["panel_params"] = ("K线", "日K", "1年")

    # 模拟交易开启时必须周期驱动：即便「自动刷新」选关闭，也每 30 秒生成并执行一次
    # 信号，确保开市后自动进入交易状态，无需手动刷新页面。
    sim_running = bool(st.session_state.get("sim_running"))
    refresh_seconds = refresh or (30 if sim_running else 0)
    if refresh_seconds:
        refresh_frag = st.fragment(refresh_snapshots, run_every=refresh_seconds)
    else:
        refresh_snapshots()
        refresh_frag = None

    try:
        stock_index = get_stock_index()
    except Exception:
        stock_index = pd.DataFrame(columns=["代码", "名称", "首字母"])

    render_paper_panel(stock_index)

    # 模拟盘页面也需要后台刷新，驱动实时/AI 模拟交易
    if refresh_frag:
        refresh_frag()


DEEPSEEK_API_URL = "https://api.deepseek.com/chat/completions"


def _call_deepseek_meta(api_key: str, prompt: str, model: str = "deepseek-chat",
                        system: str | None = None, json_mode: bool = False,
                        temperature: float = 0.5, purpose: str = "") -> dict:
    """调用 DeepSeek Chat Completion，返回内容/usage/耗时/模型等元数据并记录成本。"""
    import requests

    block = _ai_budget_block_reason()
    if block:
        try:
            _send_ai_notification(
                "AI调用限额", block, key="ai_budget_block", cooldown_sec=3600
            )
        except Exception:
            pass
        raise RuntimeError(block)
    t0 = time.time()
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": system or (
                    "你是一名严谨、客观的A股行情分析助手，只依据给定数据进行分析，"
                    "不臆造数据；结论需谨慎，并声明不构成投资建议。"
                ),
            },
            {"role": "user", "content": prompt},
        ],
        "temperature": float(temperature),
        "stream": False,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    resp = requests.post(
        DEEPSEEK_API_URL,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=120,
    )
    elapsed = time.time() - t0
    if resp.status_code != 200:
        raise RuntimeError(f"DeepSeek 接口返回 {resp.status_code}: {resp.text[:200]}")
    data = resp.json()
    content = data["choices"][0]["message"]["content"]
    usage = data.get("usage") or {}
    meta = {
        "content": content,
        "usage": usage,
        "elapsed": elapsed,
        "model": model,
        "purpose": purpose,
        "temperature": float(temperature),
        "ts": time.time(),
    }
    try:
        _record_ai_call(meta)
    except Exception:
        pass
    return meta


def _call_deepseek(api_key: str, prompt: str, model: str = "deepseek-chat",
                   system: str | None = None, json_mode: bool = False,
                   temperature: float = 0.5, purpose: str = "") -> str:
    """调用 DeepSeek Chat Completion 接口，返回分析文本（兼容旧调用）。"""
    meta = _call_deepseek_meta(
        api_key, prompt, model=model, system=system,
        json_mode=json_mode, temperature=temperature, purpose=purpose,
    )
    return meta["content"]


def _read_ai_job() -> dict:
    try:
        data = json.loads(AI_JOB_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_ai_job(job: dict) -> None:
    try:
        tmp = AI_JOB_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, AI_JOB_FILE)
    except Exception:
        pass


def _start_ai_job(job_id: str, api_key: str, selected: list[str],
                  snapshot: dict, name_map: dict, ctx=None) -> None:
    """后台线程：准备行情/大盘数据并调用 DeepSeek，结果写入任务文件。

    整个过程不依赖页面渲染，切换页面不会中断；结果持久化到 ai_job.json。
    """

    def worker():
        if ctx is not None:
            try:
                from streamlit.runtime.scriptrunner import add_script_run_ctx
                add_script_run_ctx(ctx=ctx)
            except Exception:
                pass
        timing = {}
        t_worker_start = time.time()
        try:
            _update_ai_job_stage(job_id, "准备行情数据")
            try:
                news_context.prefetch_caches()
                news_context.prefetch_stock_extras(selected)
            except Exception:
                pass
            snap = snapshot or _call_with_timeout(collect_index_snapshot, 35, {}, ctx, source="market_snapshot")
            spot = _call_with_timeout(get_a_spot, 15, pd.DataFrame(), ctx, source="spot")
            flow = _call_with_timeout(get_fund_flow, 15, pd.DataFrame(), ctx, source="fund_flow")
            cap_map, main_map, val_map = _call_with_timeout(
                get_tencent_metrics, 15, ({}, {}, {}), ctx, source="tencent_metrics"
            )
            prev5_map, prev_day_map = {}, {}
            for c in selected:
                vols = _call_with_timeout(
                    lambda c=c: _recent_prior_volumes(c, 5), 12, [], ctx,
                    source="daily_kline",
                )
                prev5_map[c] = sum(vols) / len(vols) if vols else None
                prev_day_map[c] = vols[0] if vols else None
            _update_ai_job_stage(job_id, "构建大盘与个股分析素材")
            market_text = _time_context_text() + "\n\n" + _market_ai_context(snap)
            stock_texts = []
            for _idx_c, c in enumerate(selected, start=1):
                _update_ai_job_stage(
                    job_id, f"构建个股分析素材（{_idx_c}/{len(selected)}）"
                )
                nm = name_map.get(c, c)
                txt = _call_with_timeout(
                    lambda c=c, nm=nm: _stock_ai_context(
                        c, nm, spot, flow,
                        cap_map, main_map, prev5_map, prev_day_map, val_map,
                        limit_stats=snap.get("limit_stats"),
                    ),
                    30,
                    f"### {c} {nm}\n（行情上下文获取超时）",
                    ctx,
                    source="stock_context",
                )
                stock_texts.append(txt)
            references = []
            if _ai_use_news():
                _update_ai_job_stage(job_id, "抓取资讯（公告/新闻/快讯）")
                def _build_news():
                    news_context.prefetch_caches()
                    m_news = news_context.build_market_news_text()
                    items = [
                        news_context.build_stock_context(c, name_map.get(c, c))
                        for c in selected
                    ]
                    refs = news_context.collect_references(selected, name_map)
                    return m_news, items, refs

                m_news, s_news, refs = _call_with_timeout(
                    _build_news, 45, ("", [], []), ctx, source="news_bundle"
                )
                if m_news:
                    market_text = market_text + "\n\n" + m_news
                if s_news and len(s_news) == len(stock_texts):
                    stock_texts = [
                        (extra + "\n\n" + txt) if extra else txt
                        for extra, txt in zip(s_news, stock_texts)
                    ]
                references = refs or []
            dq = news_context.build_data_quality_text()
            if dq:
                market_text = market_text + "\n\n" + dq
            feedback_txt = _build_ai_feedback_summary()
            if feedback_txt:
                market_text = market_text + "\n\n" + feedback_txt
            market_text = _compact_context_text(market_text, 6000)
            stock_texts = [_compact_context_text(t, 4200) for t in stock_texts]
            prompt = _build_ai_prompt(market_text, stock_texts)
            sampling_cfg = _ai_sampling_config()
            manual_temp = float(sampling_cfg.get("manual_temperature", 0.5))
            _update_ai_job_stage(job_id, "生成分析（阶段1）")
            meta_gen = _call_deepseek_meta(
                api_key, prompt,
                temperature=manual_temp, purpose="manual_analyze",
            )
            result = meta_gen["content"]
            timing["generate"] = round(float(meta_gen.get("elapsed") or 0), 2)
            review_used = False
            if _ai_two_stage_enabled():
                try:
                    review_used = True
                    _update_ai_job_stage(job_id, "第二阶段复核（审校）")
                    review_prompt = _build_ai_review_prompt(
                        market_text, stock_texts, result
                    )
                    meta_rev = _call_deepseek_meta(
                        api_key, review_prompt,
                        system=(
                            "你是严谨的A股分析审校助手，只依据给定数据核对与挑错，"
                            "不臆造信息。"
                        ),
                        temperature=manual_temp, purpose="manual_review",
                    )
                    review = meta_rev["content"]
                    timing["review"] = round(float(meta_rev.get("elapsed") or 0), 2)
                    if review and review.strip():
                        result = (
                            result.rstrip()
                            + "\n\n---\n### 🔍 第二阶段复核（审校意见）\n\n"
                            + review.strip()
                        )
                except Exception:
                    pass
            timing["total"] = round(time.time() - t_worker_start, 2)
            job = _read_ai_job()
            if job.get("id") == job_id:
                job.update({
                    "status": "done",
                    "stage": "完成",
                    "result": result,
                    "error": "",
                    "references": references,
                    "prompt_version": AI_PROMPT_VERSION,
                    "model": AI_MODEL_NAME,
                    "two_stage": review_used,
                    "timing": timing,
                    "finished_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })
                _write_ai_job(job)
        except Exception as exc:
            timing["total"] = round(time.time() - t_worker_start, 2)
            job = _read_ai_job()
            if job.get("id") == job_id:
                job.update({
                    "status": "error",
                    "stage": "失败",
                    "error": str(exc),
                    "timing": timing,
                    "finished_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })
                _write_ai_job(job)

    threading.Thread(target=worker, daemon=True).start()


def _update_ai_job_stage(job_id: str, stage: str,
                         extra: dict | None = None) -> None:
    """更新后台 AI分析任务当前阶段（供页面实时显示进度）。"""
    try:
        job = _read_ai_job()
        if job.get("id") != job_id:
            return
        job["stage"] = stage
        job["stage_ts"] = time.time()
        if extra:
            job.update(extra)
        _write_ai_job(job)
    except Exception:
        pass


def _ai_job_running(job: dict) -> bool:
    """判断后台分析任务是否仍在进行（跨进程重启或超过 600 秒视为已中断）。"""
    if job.get("status") != "running":
        return False
    # 不是当前进程发起的任务（如应用重启后残留的 running 记录）直接视为已中断
    if job.get("pid") != os.getpid():
        return False
    try:
        started = dt.datetime.strptime(job.get("started_at") or "", "%Y-%m-%d %H:%M:%S")
        if (dt.datetime.now() - started).total_seconds() > 600:
            return False
    except Exception:
        pass
    return True


@st.fragment(run_every=2)
def _poll_ai_job() -> None:
    """轮询后台分析任务：进行中则提示当前阶段/耗时，完成后整页刷新以显示结果。"""
    job = _read_ai_job()
    if _ai_job_running(job):
        codes = "、".join(job.get("selected") or [])
        stage = job.get("stage") or "准备中"
        elapsed_txt = ""
        try:
            started_ts = float(job.get("started_ts") or 0)
            if started_ts > 0:
                elapsed = time.time() - started_ts
            else:
                started_dt = dt.datetime.strptime(
                    job.get("started_at") or "", "%Y-%m-%d %H:%M:%S"
                )
                elapsed = (dt.datetime.now() - started_dt).total_seconds()
            elapsed_txt = f"，已用时 {elapsed:.0f}s"
        except Exception:
            elapsed_txt = ""
        st.info(
            f"AI 正在分析中…（{codes or '已选股票'}，开始于 {job.get('started_at', '')}）\n\n"
            f"当前阶段：**{stage}**{elapsed_txt}；可切换页面，稍后回来查看结果。"
        )
    else:
        st.rerun(scope="app")


def _render_ai_result(job: dict) -> None:
    st.subheader("分析结果")
    selected = job.get("selected") or []
    references = job.get("references") or []
    meta = []
    if selected:
        meta.append("股票：" + "、".join(selected))
    if job.get("finished_at"):
        meta.append("完成于 " + str(job["finished_at"]))
    if references:
        counts = {}
        for r in references:
            k = r.get("kind", "资讯")
            counts[k] = counts.get(k, 0) + 1
        meta.append("已结合资讯：" + "、".join(f"{k} {v} 条" for k, v in counts.items()))
    timing = job.get("timing") or {}
    if timing:
        tparts = []
        if timing.get("generate") is not None:
            tparts.append(f"生成 {timing['generate']}s")
        if timing.get("review") is not None:
            tparts.append(f"复核 {timing['review']}s")
        if timing.get("total") is not None:
            tparts.append(f"总耗时 {timing['total']}s")
        if tparts:
            meta.append("耗时：" + " / ".join(tparts))
    if meta:
        st.caption("　·　".join(meta))
    st.markdown(job.get("result") or "")
    if references:
        with st.expander(f"参考资讯来源（{len(references)} 条）", expanded=False):
            for r in references:
                kind = r.get("kind", "")
                code = r.get("code", "")
                title = r.get("title", "")
                when = r.get("time", "")
                source = r.get("source", "")
                code_txt = f"[{code}] " if code else ""
                src_txt = f"（{source}）" if source else ""
                st.markdown(f"- **{kind}** {code_txt}[{when}] {title}{src_txt}")


_SINA_INDUSTRY_TO_THS = {
    "玻璃行业": ["建筑材料"],
    "船舶制造": ["军工装备"],
    "传媒娱乐": ["文化传媒", "影视院线", "游戏"],
    "电力行业": ["电力"],
    "电器行业": ["电网设备", "其他电源设备"],
    "电子器件": ["元件", "其他电子", "半导体"],
    "电子信息": ["软件开发", "IT服务", "计算机设备", "通信设备"],
    "房地产": ["房地产"],
    "发电设备": ["风电设备", "光伏设备", "电池"],
    "飞机制造": ["军工装备"],
    "纺织行业": ["纺织制造"],
    "纺织机械": ["专用设备"],
    "服装鞋类": ["服装家纺"],
    "公路桥梁": ["公路铁路运输"],
    "供水供气": ["燃气", "环境治理"],
    "钢铁行业": ["钢铁"],
    "环保行业": ["环保设备", "环境治理"],
    "化工行业": ["化学原料", "化学制品"],
    "化纤行业": ["化学纤维"],
    "家电行业": ["白色家电", "黑色家电", "小家电"],
    "酒店旅游": ["旅游及酒店"],
    "家具行业": ["家居用品"],
    "金融行业": ["银行", "证券", "保险", "多元金融"],
    "交通运输": ["港口航运", "公路铁路运输", "物流", "机场航运"],
    "机械行业": ["通用设备", "专用设备", "工程机械", "自动化设备"],
    "建筑建材": ["建筑装饰", "建筑材料"],
    "开发区": ["房地产"],
    "酿酒行业": ["白酒", "饮料制造"],
    "摩托车": ["汽车整车"],
    "煤炭行业": ["煤炭开采加工"],
    "农林牧渔": ["养殖业", "种植业与林业", "农产品加工", "农化制品"],
    "农药化肥": ["农化制品"],
    "汽车制造": ["汽车整车", "汽车零部件"],
    "塑料制品": ["塑料制品"],
    "水泥行业": ["建筑材料"],
    "食品行业": ["食品加工制造", "饮料制造"],
    "生物制药": ["生物制品", "化学制药", "中药"],
    "商业百货": ["零售", "贸易"],
    "石油行业": ["油气开采及服务", "石油加工贸易"],
    "陶瓷行业": ["非金属材料"],
    "物资外贸": ["贸易"],
    "医疗器械": ["医疗器械"],
    "仪器仪表": ["自动化设备"],
    "印刷包装": ["包装印刷"],
    "有色金属": ["工业金属", "贵金属", "小金属", "能源金属", "金属新材料"],
    "综合行业": ["综合"],
    "造纸行业": ["造纸"],
    # 名称关键词兜底得到的行业
    "半导体": ["半导体"],
    "软件/信创": ["软件开发", "IT服务"],
    "通信/算力": ["通信设备", "通信服务", "计算机设备"],
    "消费电子": ["消费电子", "光学光电子"],
    "医药生物": ["化学制药", "生物制品", "中药", "医疗服务"],
    "银行": ["银行"],
    "非银金融": ["证券", "保险", "多元金融"],
    "白酒/食品饮料": ["白酒", "饮料制造", "食品加工制造"],
    "能源/煤炭/石油": ["煤炭开采加工", "油气开采及服务", "石油加工贸易", "电力"],
    "有色金属/稀土": ["工业金属", "贵金属", "小金属", "能源金属", "金属新材料"],
    "电力设备/新能源": ["电池", "光伏设备", "风电设备", "电网设备", "其他电源设备"],
    "汽车": ["汽车整车", "汽车零部件"],
    "军工": ["军工装备", "军工电子"],
    "房地产/建筑": ["房地产", "建筑装饰", "建筑材料"],
    "机械/设备": ["通用设备", "专用设备", "工程机械", "自动化设备"],
    "化工": ["化学原料", "化学制品", "化学纤维", "橡胶制品"],
    "传媒/游戏": ["文化传媒", "游戏", "影视院线"],
    "家电": ["白色家电", "黑色家电", "小家电", "厨卫电器"],
    "纺织/服装": ["纺织制造", "服装家纺"],
    "商贸零售": ["零售", "贸易", "互联网电商"],
}


_THS_STRENGTH_MEM = {}
_CONCEPT_THS_MEM = {}


@st.cache_data(ttl=600, show_spinner=False)
def _ths_index_stats(kind: str, name: str) -> dict:
    """同花顺行业/概念指数统计：近5/20日涨跌幅、连续上涨天数。"""
    today = dt.date.today()
    start = (today - dt.timedelta(days=120)).strftime("%Y%m%d")
    end = today.strftime("%Y%m%d")

    def _fetch():
        if kind == "concept":
            return ak.stock_board_concept_index_ths(
                symbol=name, start_date=start, end_date=end
            )
        return ak.stock_board_industry_index_ths(
            symbol=name, start_date=start, end_date=end
        )

    df = _call_with_timeout(
        _fetch, 10, None,
        source="ths_concept_index" if kind == "concept" else "ths_industry_index",
    )
    if df is None or df.empty or "收盘价" not in df.columns:
        return {}
    try:
        ser = df.sort_values("日期")
        close = pd.to_numeric(
            ser["收盘价"], errors="coerce"
        ).dropna().reset_index(drop=True)
        if close.empty:
            return {}

        def chg(n):
            if len(close) > n and close.iloc[-1 - n]:
                return float((close.iloc[-1] / close.iloc[-1 - n] - 1) * 100)
            return None

        up_days = 0
        for i in range(len(close) - 1, 0, -1):
            if close.iloc[i] > close.iloc[i - 1]:
                up_days += 1
            else:
                break
        last_date = ""
        try:
            last_date = pd.to_datetime(ser["日期"].iloc[-1]).strftime("%Y-%m-%d")
        except Exception:
            pass
        stats = {
            "chg5": chg(5),
            "chg20": chg(20),
            "up_days": up_days,
            "last_date": last_date,
        }
        try:
            _THS_STRENGTH_MEM[(str(kind), str(name))] = dict(stats)
        except Exception:
            pass
        return stats
    except Exception:
        return {}


@st.cache_data(ttl=600, show_spinner=False)
def _ths_industry_changes(ths_name: str):
    """同花顺行业指数近5日/近20日涨跌幅（%），返回 (chg5, chg20)。"""
    st_data = _ths_index_stats("industry", ths_name)
    return (st_data.get("chg5"), st_data.get("chg20"))


@st.cache_data(ttl=86400, show_spinner=False)
def _ths_concept_names() -> list:
    """同花顺概念板块名称列表（缓存1天）。"""
    def _fetch():
        df = ak.stock_board_concept_name_ths()
        if df is None or df.empty:
            return []
        if "name" in df.columns:
            return [str(x) for x in df["name"].tolist()]
        return [str(x) for x in df.iloc[:, 0].tolist()]

    names = _call_with_timeout(_fetch, 20, None, source="ths_concept_names")
    return names or []


def _concept_to_ths(concept: str) -> str | None:
    """把新浪概念名称匹配到同花顺概念板块名称；无匹配返回 None。"""
    cname = str(concept or "").strip()
    if not cname:
        return None
    if cname in _CONCEPT_THS_MEM:
        return _CONCEPT_THS_MEM[cname]
    result = None
    ths = _ths_concept_names()
    if ths:
        ths_set = set(ths)
        if cname in ths_set:
            result = cname
        elif cname.endswith("概念") and cname[:-2] in ths_set:
            result = cname[:-2]
        elif cname + "概念" in ths_set:
            result = cname + "概念"
        elif len(cname) >= 3:
            matches = [
                t for t in ths
                if (cname in t or t in cname) and abs(len(t) - len(cname)) <= 2
            ]
            if len(matches) == 1:
                result = matches[0]
    try:
        _CONCEPT_THS_MEM[cname] = result
    except Exception:
        pass
    return result


def _industry_bench_changes(industry: str):
    """按行业映射取同花顺行业指数（多板块取等权均值）的近5/20日涨跌幅。"""
    names = _SINA_INDUSTRY_TO_THS.get(str(industry or ""), [])
    r5s, r20s = [], []
    for nm in names:
        st_data = _ths_index_stats("industry", nm)
        if st_data.get("chg5") is not None:
            r5s.append(st_data["chg5"])
        if st_data.get("chg20") is not None:
            r20s.append(st_data["chg20"])
    return (
        sum(r5s) / len(r5s) if r5s else None,
        sum(r20s) / len(r20s) if r20s else None,
    )


def _industry_strength_stats(industry: str) -> dict:
    """行业近5/20日强度、连续上涨天数、板块资金连续净流入天数。"""
    names = _SINA_INDUSTRY_TO_THS.get(str(industry or ""), [])
    r5s, r20s, ups = [], [], []
    for nm in names:
        st_data = _ths_index_stats("industry", nm)
        if st_data.get("chg5") is not None:
            r5s.append(st_data["chg5"])
        if st_data.get("chg20") is not None:
            r20s.append(st_data["chg20"])
        if st_data.get("up_days") is not None:
            ups.append(st_data["up_days"])
    streak_days = 0
    streak_board = ""
    for nm in names:
        try:
            stk = db_log.get_sector_streak(nm)
            if int(stk.get("days") or 0) > streak_days:
                streak_days = int(stk.get("days") or 0)
                streak_board = nm
        except Exception:
            pass
    return {
        "chg5": sum(r5s) / len(r5s) if r5s else None,
        "chg20": sum(r20s) / len(r20s) if r20s else None,
        "up_days": max(ups) if ups else None,
        "net_inflow_streak": streak_days,
        "net_inflow_board": streak_board,
    }


def _industry_strength_from_mem(industry: str) -> dict:
    """从已缓存/已计算的内存强度数据读取行业 5/20 日强度（不发起网络请求）。"""
    names = _SINA_INDUSTRY_TO_THS.get(str(industry or ""), [])
    r5s, r20s, ups = [], [], []
    for nm in names:
        st_data = _THS_STRENGTH_MEM.get(("industry", nm))
        if not st_data:
            continue
        if st_data.get("chg5") is not None:
            r5s.append(st_data["chg5"])
        if st_data.get("chg20") is not None:
            r20s.append(st_data["chg20"])
        if st_data.get("up_days") is not None:
            ups.append(st_data["up_days"])
    if not (r5s or r20s):
        return {}
    return {
        "chg5": sum(r5s) / len(r5s) if r5s else None,
        "chg20": sum(r20s) / len(r20s) if r20s else None,
        "up_days": max(ups) if ups else None,
        "name": str(industry or ""),
    }


def _concept_strength_from_mem(concepts: list) -> dict:
    """从内存读取首个可用概念的同花顺 5/20 日强度（不发起网络请求）。"""
    for cname in concepts or []:
        ths = _CONCEPT_THS_MEM.get(str(cname))
        if not ths:
            continue
        st_data = _THS_STRENGTH_MEM.get(("concept", str(ths)))
        if st_data:
            return dict(st_data, name=str(cname))
    return {}


def _ai_signal_score(ai_detail: dict, daily, ind_name: str,
                     cand_concepts: list) -> float:
    """买入候选排序评分：置信度 × 风险收益比 × 行业/概念强度 × risk_flags 扣分。"""
    try:
        conf = float(ai_detail.get("confidence") or 0)
    except Exception:
        conf = 0.0
    score = max(conf, 0.0)
    ref = to_float(ai_detail.get("ref_price"))
    if ref is None and daily is not None and not daily.empty:
        ref = to_float(daily["收盘"].iloc[-1])
    stop_v = to_float(ai_detail.get("stop_loss"))
    if stop_v is None:
        stop_v = to_float(ai_detail.get("support"))
    tp_v = to_float(ai_detail.get("resistance"))
    if ref and stop_v and tp_v and 0 < stop_v < ref < tp_v:
        rr = (tp_v - ref) / (ref - stop_v)
        score *= min(max(rr / 2.0, 0.5), 1.5)
    flags = list(ai_detail.get("risk_flags") or []) + list(
        ai_detail.get("rule_risk_flags") or []
    )
    block, r_scale = _ai_risk_flag_effect(flags)
    if block:
        return -1.0
    score *= r_scale
    ind_st = _industry_strength_from_mem(ind_name)
    con_st = _concept_strength_from_mem(cand_concepts)
    bonus = 1.0
    for st_data in (ind_st, con_st):
        if not st_data:
            continue
        c20 = st_data.get("chg20")
        c5 = st_data.get("chg5")
        up = st_data.get("up_days") or 0
        if c20 is not None:
            bonus += min(max(float(c20) / 25.0, -0.25), 0.25)
        if c5 is not None and c5 > 0 and up >= 2:
            bonus += 0.05
    score *= max(0.6, bonus)
    return score


def _in_noisy_trade_window(now=None) -> bool:
    """开盘前5分钟 / 14:57后尾盘噪声窗口：暂不触发 AI建议请求。"""
    now = now or dt.datetime.now()
    if not _is_trade_day(now.date()):
        return False
    t = now.time()
    return (dt.time(9, 30) <= t < dt.time(9, 35)) or (t >= dt.time(14, 57))


def _trading_phase_label(now=None) -> str:
    """当前交易阶段描述（用于提示词，帮助模型理解数据时效）。"""
    now = now or dt.datetime.now()
    if not _is_trade_day(now.date()):
        return "休市（周末/节假日）"
    t = now.time()
    if t < dt.time(9, 15):
        return "盘前（未开盘）"
    if t < dt.time(9, 30):
        return "集合竞价"
    if t < dt.time(11, 30):
        return "连续竞价（上午）"
    if t < dt.time(13, 0):
        return "午间休市"
    if t < dt.time(14, 57):
        return "连续竞价（下午）"
    if t < dt.time(15, 0):
        return "尾盘集合竞价"
    return "已收盘"


def _time_context_text() -> str:
    now = dt.datetime.now()
    return (
        "【时间与数据说明】\n"
        f"- 当前时间：{now.strftime('%Y-%m-%d %H:%M:%S')}"
        f"（交易阶段：{_trading_phase_label(now)}）；"
        "实时行情为上述时间附近抓取，日K/财务/公告/龙虎榜/融资融券为截至当前可获得的最新数据。\n"
        "- 若某项数据标注为「缺失」「缓存准备中」「--」或显示超时降级，视为不可用，"
        "不要臆测；关键数据缺失时应降低置信度或倾向持有/观望。\n"
        "- 盘中日K为未收盘数据，引用时需说明其时效性。"
    )


def _stock_ai_context(code, name, spot, flow, cap_map, main_map,
                      prev5_map, prev_day_map, valuation_map=None,
                      limit_stats=None) -> str:
    """组织单只股票的分析素材（实时/量能/资金/技术/估值/策略共识/相对强弱）。"""
    lines = [f"### {code} {name}"]
    missing = []
    rule_risks = []
    stock_concepts = []
    row = spot[spot["代码"] == code] if not spot.empty else spot.iloc[0:0]
    flow_row = flow[flow["代码"] == code] if not flow.empty else flow.iloc[0:0]

    def sp(col):
        return to_float(row.iloc[0].get(col)) if not row.empty else None

    def fl(col):
        return to_float(flow_row.iloc[0].get(col)) if not flow_row.empty else None

    def f(v, d=2, suf=""):
        return f"{v:.{d}f}{suf}" if v is not None else "--"

    def fp(v, d=2):
        return f"{v:+.{d}f}%" if v is not None else "--"

    price, pct, prev_close = sp("最新价"), sp("涨跌幅"), sp("昨收")
    high, low, today_vol = sp("最高"), sp("最低"), sp("成交量")
    turnover, net, flow_amt = fl("换手率"), fl("净额"), fl("成交额")
    cap, main_net = cap_map.get(code), main_map.get(code)
    prev5, prev_day = prev5_map.get(code), prev_day_map.get(code)
    vr = _volume_ratio(today_vol, prev5, _trading_minutes_elapsed())
    main_ratio = (main_net / flow_amt * 100) if (main_net is not None and flow_amt) else None
    vol_ma5_ratio = (today_vol / prev5) if (today_vol and prev5 and prev5 > 0) else None
    vol_prev_pct = (
        (today_vol - prev_day) / prev_day * 100
        if (today_vol is not None and prev_day and prev_day > 0) else None
    )

    lines.append(
        "- 实时：" + "，".join([
            f"最新价 {f(price)}", f"涨跌幅 {fp(pct)}", f"昨收 {f(prev_close)}",
            f"今开 {f(sp('今开'))}", f"最高 {f(high)}", f"最低 {f(low)}",
        ])
    )
    lines.append(
        "- 量能：" + "，".join([
            f"成交量 {f(today_vol, 0)}", f"量比 {f(vr)}",
            f"换手率 {f(turnover, 2, '%')}",
            f"今日量/5日均量 {f(vol_ma5_ratio, 2, 'x')}", f"较前日 {fp(vol_prev_pct, 1)}",
            f"成交额 {fmt_amount(flow_amt)}",
        ])
    )
    try:
        intra = _intraday_features(code)
        if intra:
            parts_intra = []
            ts_txt = " ".join(x for x in (intra.get("date"), intra.get("last_time")) if x)
            if ts_txt:
                parts_intra.append(f"截至 {ts_txt}")
            if intra.get("vwap") is not None:
                parts_intra.append(
                    f"分时均价(VWAP) {f(intra['vwap'])}，"
                    f"现价相对 VWAP {fp(intra.get('vwap_dev'), 2)}"
                )
            mom = []
            for lab, key in (("5分钟", "chg5"), ("15分钟", "chg15"), ("30分钟", "chg30")):
                if intra.get(key) is not None:
                    mom.append(f"{lab} {fp(intra[key], 2)}")
            if mom:
                parts_intra.append("短周期动量：" + "，".join(mom))
            if intra.get("open30_ret") is not None:
                parts_intra.append(f"开盘30分钟涨跌 {fp(intra['open30_ret'], 2)}")
            if intra.get("open30_share") is not None:
                parts_intra.append(f"开盘30分钟成交额占比 {intra['open30_share']:.1f}%")
            if intra.get("vol_price_note"):
                parts_intra.append(f"量价：{intra['vol_price_note']}")
            lines.append("- 盘中特征：" + "；".join(parts_intra))
        else:
            missing.append("分时数据")
    except Exception:
        missing.append("分时数据")
    lines.append(
        "- 资金：" + "，".join([
            f"净流入(全部) {fmt_amount(net, signed=True)}",
            f"主力净流入 {fmt_amount(main_net, signed=True)}",
            f"主力净占比 {fp(main_ratio, 1)}",
        ])
    )
    val = (valuation_map or {}).get(code) or {}
    pe_v, pb_v = val.get("pe"), val.get("pb")
    lines.append(
        f"- 估值：总市值 {fmt_market_cap(cap)}，PE(TTM) {f(pe_v, 2)}，PB {f(pb_v, 2)}"
    )
    if price is None:
        missing.append("实时行情")
    if main_net is None:
        missing.append("主力净流入")
    if pe_v is None and pb_v is None:
        missing.append("估值(PE/PB)")
    if "ST" in str(name).upper():
        rule_risks.append("ST/退市风险")

    # 今日涨跌停状态（来自涨停/炸板/跌停池细节）
    try:
        ls = limit_stats or {}
        c6 = str(code).strip().zfill(6)
        status, detail = None, None
        for key, label in (
            ("zt_detail", "今日涨停"),
            ("zb_detail", "今日炸板"),
            ("dt_detail", "今日跌停"),
        ):
            dd = (ls.get(key) or {}).get(c6)
            if dd is not None:
                status, detail = label, dd
                break
        if detail is not None:
            parts = [status]
            if detail.get("board"):
                parts.append(f"{detail['board']}连板")
            if detail.get("seal") is not None:
                try:
                    parts.append(f"封板资金 {float(detail['seal']) / 1e8:.2f}亿")
                except Exception:
                    pass
            if detail.get("broken_times") is not None:
                parts.append(f"炸板 {detail['broken_times']} 次")
            if detail.get("stats"):
                parts.append(f"涨停统计 {detail['stats']}")
            if detail.get("industry"):
                parts.append(f"行业 {detail['industry']}")
            try:
                if (
                    status == "今日涨停"
                    and detail.get("board")
                    and int(detail.get("board") or 0) >= 3
                ):
                    rule_risks.append(f"连续涨停高位({detail['board']}连板)")
                elif status == "今日炸板":
                    rule_risks.append("今日炸板")
                elif status == "今日跌停":
                    rule_risks.append("今日跌停")
            except Exception:
                pass
            lines.append("- 今日涨跌停状态：" + "，".join(parts))
    except Exception:
        pass

    # P2 新数据源：基本面财务 / 龙虎榜 / 融资融券 / 概念板块
    try:
        fin_txt = news_context.build_financial_text(code, name).replace("\n", " ")
        lines.append(fin_txt)
        if "暂无可用财务数据" in fin_txt:
            missing.append("财务")
        try:
            fin_obj = news_context.get_financial_summary(code)
            for label, key in (("营收同比", "revenue_growth"), ("净利同比", "profit_growth")):
                raw_v = str(fin_obj.get(key) or "").replace("%", "").strip()
                try:
                    if raw_v and float(raw_v) <= -20:
                        rule_risks.append(f"{label}{raw_v}%")
                except Exception:
                    pass
        except Exception:
            pass
    except Exception:
        missing.append("财务")
    try:
        lhb_txt = news_context.build_lhb_text(code, name).replace("\n", " ")
        lines.append(lhb_txt)
        if "准备中" in lhb_txt:
            missing.append("龙虎榜")
    except Exception:
        missing.append("龙虎榜")
    try:
        mg_txt = news_context.build_margin_text(code, name).replace("\n", " ")
        lines.append(mg_txt)
        if "准备中" in mg_txt or "暂无该股融资融券数据" in mg_txt:
            missing.append("融资融券")
    except Exception:
        missing.append("融资融券")
    try:
        extras_txt = news_context.build_extras_text(code, name).replace("\n", " ")
        lines.append(extras_txt)
        if "缓存准备中" in extras_txt:
            missing.append("业绩预告/股东户数/解禁")
    except Exception:
        missing.append("业绩预告/股东户数/解禁")
    try:
        concepts = news_context.get_stock_concepts(code)
        if concepts:
            stock_concepts = concepts
            lines.append("- 概念板块：" + "、".join(concepts))
        else:
            missing.append("概念板块")
    except Exception:
        missing.append("概念板块")

    try:
        today = dt.date.today()
        start = (today - dt.timedelta(days=200)).strftime("%Y%m%d")
        end = today.strftime("%Y%m%d")
        daily = get_kline(code, "daily", start, end)
        if daily is None or daily.empty:
            missing.append("日K数据")
        if daily is not None and not daily.empty:
            daily = daily.sort_values("日期").reset_index(drop=True)
            close = pd.to_numeric(daily["收盘"], errors="coerce")

            def last_ma(n):
                return float(close.rolling(n).mean().iloc[-1]) if len(close) >= n else None

            def chg(n):
                if len(close) > n and close.iloc[-1 - n]:
                    return float((close.iloc[-1] / close.iloc[-1 - n] - 1) * 100)
                return None

            ma_txt = "，".join(f"MA{n} {f(last_ma(n))}" for n in (5, 10, 20, 60))
            try:
                last_k_date = pd.to_datetime(daily["日期"]).iloc[-1].strftime("%Y-%m-%d")
            except Exception:
                last_k_date = "--"
            lines.append(
                f"- 日K技术（截至 {last_k_date}）：{ma_txt}；"
                f"近5日 {fp(chg(5))}，近20日 {fp(chg(20))}"
            )
            last_close = to_float(close.iloc[-1])

            # 技术指标数值：RSI(14) / MACD(12,26,9) / BOLL(20,2)
            try:
                delta = close.diff()
                gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
                loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
                rsi_s = 100 - 100 / (1 + gain / loss)
                rsi_s = rsi_s.mask((loss == 0) & (gain > 0), 100.0)
                rsi_s = rsi_s.mask((loss == 0) & (gain == 0), 50.0)
                rsi_v = to_float(rsi_s.iloc[-1]) if len(close) >= 15 else None
                ema_f = close.ewm(span=12, adjust=False).mean()
                ema_s = close.ewm(span=26, adjust=False).mean()
                dif = ema_f - ema_s
                dea = dif.ewm(span=9, adjust=False).mean()
                hist = (dif - dea) * 2
                dif_v = to_float(dif.iloc[-1]) if len(close) >= 26 else None
                dea_v = to_float(dea.iloc[-1]) if len(close) >= 26 else None
                hist_v = to_float(hist.iloc[-1]) if len(close) >= 26 else None
                ma20_s = close.rolling(20).mean()
                sd20 = close.rolling(20).std(ddof=0)
                boll_up = to_float((ma20_s + 2 * sd20).iloc[-1]) if len(close) >= 20 else None
                boll_low = to_float((ma20_s - 2 * sd20).iloc[-1]) if len(close) >= 20 else None
                lines.append(
                    f"- 技术指标：RSI(14) {f(rsi_v, 1)}；MACD DIF {f(dif_v, 3)} / "
                    f"DEA {f(dea_v, 3)} / 柱 {f(hist_v, 3)}；"
                    f"BOLL 上轨 {f(boll_up)} / 下轨 {f(boll_low)}"
                    f"（收盘 {f(last_close)}）"
                )
            except Exception:
                pass

            # 均线排列与位置
            try:
                ma5, ma10, ma20, ma60 = last_ma(5), last_ma(10), last_ma(20), last_ma(60)
                arr = "数据不足"
                if None not in (ma5, ma10, ma20):
                    if ma5 > ma10 > ma20:
                        arr = "短期多头排列(MA5>MA10>MA20)"
                    elif ma5 < ma10 < ma20:
                        arr = "短期空头排列(MA5<MA10<MA20)"
                    else:
                        arr = "均线交织"
                pos_parts = []
                if last_close is not None:
                    if ma20 is not None:
                        pos_parts.append("站上MA20" if last_close >= ma20 else "跌破MA20")
                    if ma60 is not None:
                        pos_parts.append("站上MA60" if last_close >= ma60 else "跌破MA60")
                lines.append(
                    f"- 均线形态：{arr}；{'，'.join(pos_parts) if pos_parts else '--'}"
                )
            except Exception:
                pass

            # 周线趋势过滤
            try:
                wk = _resample(daily, "W-FRI")
                if wk is not None and not wk.empty:
                    wclose = pd.to_numeric(wk["收盘"], errors="coerce")
                    if len(wclose) >= 10:
                        wlast = to_float(wclose.iloc[-1])
                        wma5 = to_float(wclose.rolling(5).mean().iloc[-1])
                        wma10 = to_float(wclose.rolling(10).mean().iloc[-1])
                        wbase = to_float(wclose.iloc[-5]) if len(wclose) > 4 else None
                        wchg4 = (
                            (wlast / wbase - 1) * 100
                            if (wlast is not None and wbase) else None
                        )
                        if None not in (wlast, wma5, wma10):
                            if wlast >= wma5 >= wma10:
                                wtrend = "周线多头(站上5/10周均线，5周>10周)"
                            elif wlast >= wma5 and wma5 < wma10:
                                wtrend = "周线偏强(站上5周均线，5周≤10周)"
                            elif wlast < wma5 <= wma10:
                                wtrend = "周线空头(跌破5/10周均线，5周<10周)"
                            elif wlast < wma5 and wma5 > wma10:
                                wtrend = "周线偏弱(跌破5周均线，5周>10周)"
                            else:
                                wtrend = "周线震荡"
                            lines.append(
                                f"- 周线趋势：{wtrend}；近4周 {fp(wchg4)}"
                                f"（周收盘 {f(wlast)}，5周均 {f(wma5)}，10周均 {f(wma10)}）"
                            )
            except Exception:
                pass

            # 60日区间位置与波动率
            try:
                recent = daily.tail(60)
                hi60 = to_float(pd.to_numeric(recent["最高"], errors="coerce").max())
                lo60 = to_float(pd.to_numeric(recent["最低"], errors="coerce").min())
                dist_hi = (
                    (hi60 - last_close) / hi60 * 100
                    if (hi60 and last_close is not None) else None
                )
                dist_lo = (
                    (last_close - lo60) / lo60 * 100
                    if (lo60 and last_close is not None) else None
                )
                ret20 = close.pct_change().tail(20).dropna()
                vol20 = (
                    float(ret20.std(ddof=0) * np.sqrt(252) * 100)
                    if len(ret20) >= 10 else None
                )
                lines.append(
                    f"- 区间与波动：近60日最高 {f(hi60)} / 最低 {f(lo60)}，"
                    f"距高点 {f(dist_hi, 1, '%')}、距低点 {f(dist_lo, 1, '%')}；"
                    f"20日年化波动率 {f(vol20, 1, '%')}"
                )
            except Exception:
                pass

            # 关键支撑/压力、ATR 与缺口
            try:
                highs_s = pd.to_numeric(daily["最高"], errors="coerce")
                lows_s = pd.to_numeric(daily["最低"], errors="coerce")
                prev_c = close.shift(1)
                tr = pd.concat(
                    [
                        (highs_s - lows_s),
                        (highs_s - prev_c).abs(),
                        (lows_s - prev_c).abs(),
                    ],
                    axis=1,
                ).max(axis=1)
                atr14 = to_float(tr.rolling(14).mean().iloc[-1]) if len(tr) >= 14 else None
                atr_pct = (atr14 / last_close * 100) if (atr14 and last_close) else None

                prev_days = daily.iloc[:-1] if len(daily) > 1 else daily
                p20 = prev_days.tail(20)
                p60 = prev_days.tail(60)
                ph20 = to_float(pd.to_numeric(p20["最高"], errors="coerce").max())
                pl20 = to_float(pd.to_numeric(p20["最低"], errors="coerce").min())
                ph60 = to_float(pd.to_numeric(p60["最高"], errors="coerce").max())
                pl60 = to_float(pd.to_numeric(p60["最低"], errors="coerce").min())
                last_high = to_float(highs_s.iloc[-1])
                last_low = to_float(lows_s.iloc[-1])

                unfilled = []
                start_i = max(1, len(daily) - 20)
                for gi in range(start_i, len(daily)):
                    ph_v = highs_s.iloc[gi - 1]
                    pl_v = lows_s.iloc[gi - 1]
                    h_v = highs_s.iloc[gi]
                    l_v = lows_s.iloc[gi]
                    if any(pd.isna(x) for x in (ph_v, pl_v, h_v, l_v)):
                        continue
                    gdate = pd.to_datetime(daily["日期"].iloc[gi]).strftime("%m-%d")
                    later = daily.iloc[gi + 1:]
                    if l_v > ph_v:
                        filled = (
                            not later.empty
                            and bool(
                                (pd.to_numeric(later["最低"], errors="coerce") <= ph_v).any()
                            )
                        )
                        if not filled:
                            unfilled.append((gdate, "向上", float(ph_v), float(l_v)))
                    elif h_v < pl_v:
                        filled = (
                            not later.empty
                            and bool(
                                (pd.to_numeric(later["最高"], errors="coerce") >= pl_v).any()
                            )
                        )
                        if not filled:
                            unfilled.append((gdate, "向下", float(h_v), float(pl_v)))
                gap_txt = "；".join(
                    f"{gd} {gt}缺口 {f(gl)}~{f(gh)}" for gd, gt, gl, gh in unfilled[-2:]
                ) or "近20日无未回补缺口"

                lines.append(
                    f"- 关键价位：前20日高/低 {f(ph20)}/{f(pl20)}，前60日高/低 {f(ph60)}/{f(pl60)}；"
                    f"今日高/低 {f(last_high)}/{f(last_low)}；ATR(14) {f(atr14)}"
                    f"（{f(atr_pct, 1, '%')}）；缺口：{gap_txt}"
                )
                if last_close is not None:
                    sup_cands = [
                        v for v in (pl20, pl60, last_ma(20), last_ma(60))
                        if v is not None and v < last_close
                    ]
                    res_cands = [
                        v for v in (ph20, ph60, last_ma(20), last_ma(60))
                        if v is not None and v > last_close
                    ]
                    sup_txt = "、".join(
                        f(v) for v in sorted(sup_cands, reverse=True)[:3]
                    ) or "--"
                    res_txt = "、".join(f(v) for v in sorted(res_cands)[:3]) or "--"
                    lines.append(f"- 关键支撑/压力参考：支撑 {sup_txt}；压力 {res_txt}")
            except Exception:
                pass

            # 相对大盘（沪深300）强弱
            try:
                bench = get_index_kline("a_index", "sh000300")
                if bench is not None and not bench.empty:
                    bclose = pd.to_numeric(
                        bench.sort_values("日期")["收盘"], errors="coerce"
                    )

                    def bchg(n):
                        if len(bclose) > n and bclose.iloc[-1 - n]:
                            return float((bclose.iloc[-1] / bclose.iloc[-1 - n] - 1) * 100)
                        return None

                    s5, s20 = chg(5), chg(20)
                    b5, b20 = bchg(5), bchg(20)
                    rel = []
                    if s5 is not None and b5 is not None:
                        rel.append(
                            f"近5日超额 {s5 - b5:+.1f}%（个股 {s5:+.1f}% vs 沪深300 {b5:+.1f}%）"
                        )
                    if s20 is not None and b20 is not None:
                        rel.append(
                            f"近20日超额 {s20 - b20:+.1f}%（个股 {s20:+.1f}% vs 沪深300 {b20:+.1f}%）"
                        )
                    if rel:
                        lines.append("- 相对强弱：" + "；".join(rel))
            except Exception:
                pass

            # 相对同行业（同花顺行业指数等权基准，含5/20日强度、连涨/资金连流入）
            try:
                industry = news_context.get_stock_industry(code, name)
                ind_st = _industry_strength_stats(industry)
                i5, i20 = ind_st.get("chg5"), ind_st.get("chg20")
                s5, s20 = chg(5), chg(20)
                base_parts = []
                if i5 is not None and i20 is not None:
                    base_parts.append(
                        f"行业[{industry}] 近5日 {i5:+.1f}%，近20日 {i20:+.1f}%"
                    )
                elif i5 is not None:
                    base_parts.append(f"行业[{industry}] 近5日 {i5:+.1f}%")
                elif i20 is not None:
                    base_parts.append(f"行业[{industry}] 近20日 {i20:+.1f}%")
                if ind_st.get("up_days") is not None:
                    base_parts.append(f"连续上涨 {ind_st['up_days']} 天")
                if ind_st.get("net_inflow_streak"):
                    base_parts.append(
                        f"资金连续净流入 {ind_st['net_inflow_streak']} 天"
                        f"（{ind_st.get('net_inflow_board', '')}）"
                    )
                ind_rel = []
                if s5 is not None and i5 is not None:
                    ind_rel.append(f"近5日相对行业超额 {s5 - i5:+.1f}%")
                if s20 is not None and i20 is not None:
                    ind_rel.append(f"近20日相对行业超额 {s20 - i20:+.1f}%")
                if base_parts or ind_rel:
                    txt = "- 行业强度与相对行业："
                    if base_parts:
                        txt += "，".join(base_parts)
                        if ind_rel:
                            txt += "；"
                    if ind_rel:
                        txt += "；".join(ind_rel)
                    lines.append(txt)
            except Exception:
                pass

            # 概念 5/20日强度与相对概念超额
            try:
                s5, s20 = chg(5), chg(20)
                shown_con = 0
                for cname in stock_concepts[:6]:
                    if shown_con >= 2:
                        break
                    ths_c = _concept_to_ths(cname)
                    if not ths_c:
                        continue
                    cst = _ths_index_stats("concept", ths_c)
                    c5, c20 = cst.get("chg5"), cst.get("chg20")
                    cup = cst.get("up_days")
                    if c5 is None and c20 is None:
                        continue
                    parts_c = [f"概念[{cname}] 近5日 {fp(c5)}，近20日 {fp(c20)}"]
                    if cup is not None:
                        parts_c.append(f"连续上涨 {cup} 天")
                    rel_c = []
                    if s5 is not None and c5 is not None:
                        rel_c.append(f"近5日超额 {s5 - c5:+.1f}%")
                    if s20 is not None and c20 is not None:
                        rel_c.append(f"近20日超额 {s20 - c20:+.1f}%")
                    if rel_c:
                        parts_c.append("个股相对概念 " + "，".join(rel_c))
                    lines.append("- 概念强度：" + "；".join(parts_c))
                    shown_con += 1
            except Exception:
                pass

            # 多策略共识（技术策略，不含 AI建议）
            try:
                buys, sells = [], []
                for sname, sfn in STRATEGY_RUNNERS.items():
                    if sname == AI_STRATEGY_NAME:
                        continue
                    try:
                        act = sfn(daily)
                    except Exception:
                        act = None
                    if act == "买":
                        buys.append(sname)
                    elif act == "卖":
                        sells.append(sname)
                total = len(STRATEGY_RUNNERS) - 1
                buy_txt = f"（{'、'.join(buys)}）" if buys else ""
                sell_txt = f"（{'、'.join(sells)}）" if sells else ""
                lines.append(
                    f"- 策略共识（基于最新日K，共 {total} 个技术策略）："
                    f"买入 {len(buys)} 个{buy_txt}，卖出 {len(sells)} 个{sell_txt}，其余无信号"
                )
            except Exception:
                pass

            tail5 = []
            for _, r in daily.tail(5).iterrows():
                d = pd.to_datetime(r["日期"]).strftime("%m-%d")
                c = to_float(r["收盘"])
                o = to_float(r["开盘"])
                cp = ((c - o) / o * 100) if (c is not None and o) else None
                tail5.append(f"{d} 收{f(c)}({fp(cp)}) 量{f(to_float(r['成交量']), 0)}")
            lines.append("- 近5个交易日：" + "；".join(tail5))
    except Exception:
        missing.append("日K数据")

    # 行业内 / 概念内相对排名（今日涨跌幅）
    try:
        if (
            not spot.empty
            and "涨跌幅" in spot.columns
            and "代码" in spot.columns
            and pct is not None
        ):
            sp2 = spot[["代码", "涨跌幅"]].copy()
            sp2["代码"] = sp2["代码"].astype(str).str.zfill(6)
            sp2["涨跌幅"] = pd.to_numeric(sp2["涨跌幅"], errors="coerce")
            ind_name = news_context.get_stock_industry(code, name)
            peers = news_context.get_industry_peers(ind_name)
            if peers:
                pdf = sp2[sp2["代码"].isin(set(peers))].dropna(subset=["涨跌幅"])
                if len(pdf) >= 5:
                    rank = int((pdf["涨跌幅"] > pct).sum()) + 1
                    better = (1 - (rank - 1) / len(pdf)) * 100
                    lines.append(
                        f"- 行业内相对位置：今日涨跌幅在[{ind_name}] {len(pdf)}只中"
                        f"排名 {rank}（优于 {better:.0f}% 同行）"
                    )
            shown = 0
            for cname in stock_concepts[:5]:
                if shown >= 2:
                    break
                cpeers = news_context.get_concept_peers(cname)
                if not cpeers:
                    continue
                pdf = sp2[sp2["代码"].isin(set(cpeers))].dropna(subset=["涨跌幅"])
                if len(pdf) < 5:
                    continue
                rank = int((pdf["涨跌幅"] > pct).sum()) + 1
                better = (1 - (rank - 1) / len(pdf)) * 100
                lines.append(
                    f"- 概念内相对位置：[{cname}] 今日涨跌幅排名 {rank}/{len(pdf)}"
                    f"（优于 {better:.0f}%）"
                )
                shown += 1
    except Exception:
        pass

    # 规则化公司公告风险扫描（无论是否勾选“结合资讯”都执行）
    try:
        if news_context.notice_cache_ready():
            ann_risks = news_context.scan_announcement_risks(code, days=7)
        else:
            ann_risks = []
            missing.append("公告风险扫描")
        if ann_risks:
            scan_parts = []
            for ar in ann_risks[:4]:
                fl = str(ar.get("flag") or "")
                dt_s = str(ar.get("date") or "")
                title_s = str(ar.get("title") or "")[:36]
                scan_parts.append(f"{fl}（{dt_s} {title_s}）")
                if fl and fl not in rule_risks:
                    rule_risks.append(fl)
            lines.append("- 公告风险扫描：" + "；".join(scan_parts))
    except Exception:
        pass

    if rule_risks:
        lines.append("- 规则风险标记：" + "、".join(dict.fromkeys(rule_risks)))
    if missing:
        lines.append("- 数据缺失/降级：" + "、".join(dict.fromkeys(missing)))
    return "\n".join(lines)


def _sentiment_score(breadth, amount_vs_ma5, amount_vs_ma20, limit_stats,
                     main_flow, market_amount) -> dict:
    """市场情绪综合分（0~100）：涨跌家数40 + 涨跌停30 + 成交额20 + 主力资金10。"""
    parts = []
    score = 0.0

    b = breadth or {}
    up = b.get("up") or 0
    down = b.get("down") or 0
    flat = b.get("flat") or 0
    total = b.get("total") or (up + down + flat) or 0
    breadth_score = (up / total * 40) if total > 0 else 20.0
    parts.append(f"涨跌家数 {breadth_score:.0f}/40")
    score += breadth_score

    ls = limit_stats or {}
    lu = ls.get("limit_up") or 0
    ld = ls.get("limit_down") or 0
    br = ls.get("broken_rate")
    lim_score = 15.0 + 0.6 * (lu - ld) - (br if br is not None else 20.0) * 0.35
    lim_score = max(0.0, min(30.0, lim_score))
    parts.append(f"涨跌停 {lim_score:.0f}/30")
    score += lim_score

    amt_pct = amount_vs_ma5 if amount_vs_ma5 is not None else amount_vs_ma20
    if amt_pct is not None:
        amt_score = max(0.0, min(20.0, 10.0 + float(amt_pct) * 0.8))
    else:
        amt_score = 10.0
    parts.append(f"成交额 {amt_score:.0f}/20")
    score += amt_score

    flow_score = 5.0
    if main_flow and market_amount:
        main_val = main_flow.get("主力")
        if main_val is not None:
            ratio = float(main_val) / float(market_amount) * 100
            flow_score = max(0.0, min(10.0, 5.0 + ratio * 8))
    parts.append(f"主力资金 {flow_score:.0f}/10")
    score += flow_score

    total_score = int(round(score))
    if total_score >= 75:
        label, color = "情绪高涨", UP_COLOR
    elif total_score >= 60:
        label, color = "偏乐观", UP_COLOR
    elif total_score >= 40:
        label, color = "中性", FLAT_COLOR
    elif total_score >= 25:
        label, color = "偏谨慎", DOWN_COLOR
    else:
        label, color = "情绪低迷", DOWN_COLOR
    return {
        "score": total_score,
        "label": label,
        "color": color,
        "detail": "、".join(parts),
    }


def _market_ai_context(snapshot: dict) -> str:
    """组织大盘与市场环境素材。"""
    lines = []
    idx = snapshot.get("index_spot", pd.DataFrame())
    if isinstance(idx, pd.DataFrame) and not idx.empty:
        parts = []
        for code, label in INDEXES:
            r = idx[idx["代码"] == code]
            if r.empty:
                continue
            p = to_float(r.iloc[0].get("最新价"))
            pct = to_float(r.iloc[0].get("涨跌幅"))
            p_txt = f"{p:.2f}" if p is not None else "--"
            pct_txt = f"{pct:+.2f}%" if pct is not None else "--"
            parts.append(f"{label} {p_txt}（{pct_txt}）")
        if parts:
            lines.append("指数：" + "；".join(parts))

    def _append_index_group(snap_key, group_items, title):
        df_ = snapshot.get(snap_key, pd.DataFrame())
        if not isinstance(df_, pd.DataFrame) or df_.empty:
            return
        parts_ = []
        for code_, label_ in group_items:
            r_ = df_[df_["代码"] == code_]
            if r_.empty:
                continue
            p_ = to_float(r_.iloc[0].get("最新价"))
            pct_ = to_float(r_.iloc[0].get("涨跌幅"))
            if p_ is not None and pct_ is not None:
                parts_.append(f"{label_} {p_:.2f}（{pct_:+.2f}%）")
            else:
                parts_.append(f"{label_} --")
        if parts_:
            lines.append(f"{title}：" + "；".join(parts_))

    _append_index_group(
        "global_spot",
        [(code_, label_) for _k, _s, code_, label_ in GLOBAL_INDEXES],
        "全球主要指数",
    )
    _append_index_group("hk_index_spot", HK_INDEXES, "港股指数")
    _append_index_group(
        "commodity_spot",
        [(sym_, label_) for sym_, _kw, label_ in COMMODITIES],
        "主要物资（黄金/白银/原油/天然气/铜）",
    )
    b = snapshot.get("breadth")
    if b:
        lines.append(
            f"涨跌家数（{snapshot.get('breadth_source', '')}）："
            f"上涨 {b['up']}，平盘 {b['flat']}，下跌 {b['down']}，共 {b['total']} 只"
        )
    amt = snapshot.get("market_amount")
    if amt:
        s = f"两市成交额：{fmt_amount(amt)}"
        d = snapshot.get("market_amount_delta")
        if d is not None:
            s += f"（较前日 {fmt_amount(d, signed=True)}）"
        m5 = snapshot.get("market_amount_vs_ma5")
        m20 = snapshot.get("market_amount_vs_ma20")
        if m5 is not None:
            s += f"，较5日均 {m5:+.1f}%"
        if m20 is not None:
            s += f"，较20日均 {m20:+.1f}%"
        pct20 = snapshot.get("market_amount_pct20")
        if pct20 is not None:
            s += f"，近20日分位 {pct20:.0f}%"
        same = snapshot.get("market_amount_same_time")
        if same and same.get("pct") is not None:
            s += (
                f"，较昨日此时 {same['pct']:+.1f}%"
                f"（截至 {same.get('cutoff', '--')}）"
            )
        lines.append(s)
    ls = snapshot.get("limit_stats")
    if ls:
        br = ls.get("broken_rate")
        br_txt = f"{br:.1f}%" if br is not None else "--"
        lim_extra = []
        if ls.get("max_board"):
            lim_extra.append(f"最高连板 {ls['max_board']} 板")
        if ls.get("promote_ratio") is not None:
            lim_extra.append(f"晋级率 {ls['promote_ratio']:.1f}%")
        if ls.get("prev_limit_up_avg_chg") is not None:
            lim_extra.append(f"昨日涨停今日平均 {ls['prev_limit_up_avg_chg']:+.2f}%")
        lines.append(
            f"涨跌停：涨停 {ls['limit_up']}，跌停 {ls['limit_down']}，"
            f"炸板 {ls['broken']}，炸板率 {br_txt}"
            + ("；" + "，".join(lim_extra) if lim_extra else "")
        )
    mf = snapshot.get("main_flow")
    if mf:
        lines.append(
            "主力资金：" + "，".join(
                f"{k}净流入 {fmt_amount(v, signed=True)}" for k, v in mf.items()
            )
        )
    hs = snapshot.get("hsgt")
    if hs:
        if hs.get("north_disclosed"):
            lines.append(f"北向资金净买额：{fmt_amount(hs['north_net'], signed=True)}")
        else:
            lines.append("北向资金净买额：未披露（2024-08 起停止实时披露）")
        if hs.get("north_up") is not None or hs.get("north_down") is not None:
            lines.append(
                f"北向标的涨跌家数（沪股通+深股通）：上涨 {hs.get('north_up') or 0}，"
                f"平盘 {hs.get('north_flat') or 0}，下跌 {hs.get('north_down') or 0}"
            )
        lines.append(f"南向资金净买额：{fmt_amount(hs['south_net'], signed=True)}")
    sectors = snapshot.get("sector_rank", pd.DataFrame())
    if isinstance(sectors, pd.DataFrame) and not sectors.empty:
        top = sectors.sort_values("涨跌幅", ascending=False).head(5)
        bottom = sectors.sort_values("涨跌幅", ascending=True).head(5)
        lines.append(
            "涨幅前5板块：" + "，".join(
                f"{r['板块']}({r['涨跌幅']:+.2f}%)" for _, r in top.iterrows()
            )
        )
        lines.append(
            "跌幅前5板块：" + "，".join(
                f"{r['板块']}({r['涨跌幅']:+.2f}%)" for _, r in bottom.iterrows()
            )
        )
        if "板块" in sectors.columns:
            tech = sectors[sectors["板块"].isin(TECH_SECTORS)]
            if not tech.empty:
                tech = tech.sort_values("涨跌幅", ascending=False)
                pieces = []
                for _, r in tech.iterrows():
                    net = r.get("净流入")
                    net_txt = f"{float(net):+.1f}亿" if pd.notna(net) else "--"
                    pieces.append(f"{r['板块']}({r['涨跌幅']:+.2f}%,{net_txt})")
                lines.append("科技主要板块：" + "、".join(pieces))
    try:
        sent = _sentiment_score(
            snapshot.get("breadth"),
            snapshot.get("market_amount_vs_ma5"),
            snapshot.get("market_amount_vs_ma20"),
            snapshot.get("limit_stats"),
            snapshot.get("main_flow"),
            snapshot.get("market_amount"),
        )
        lines.append(
            f"市场情绪综合分：{sent['score']}/100（{sent['label']}；{sent['detail']}）"
        )
    except Exception:
        pass
    try:
        macro = get_macro_snapshot()
        if macro:
            parts_mp = []
            if macro.get("cn10y") is not None:
                parts_mp.append(f"中国10年期国债收益率 {macro['cn10y']:.2f}%")
            if macro.get("us10y") is not None:
                parts_mp.append(f"美国10年期国债收益率 {macro['us10y']:.2f}%")
            if macro.get("term_spread") is not None:
                parts_mp.append(f"中国10Y-2Y利差 {macro['term_spread']:+.2f}%")
            if macro.get("usdcny") is not None:
                parts_mp.append(f"美元/人民币中间价 {macro['usdcny']:.4f}")
            if parts_mp:
                lines.append("宏观利率与汇率：" + "，".join(parts_mp))
            fut_vals = macro.get("futures") or {}
            idx_spot_m = snapshot.get("index_spot")
            if (
                fut_vals
                and isinstance(idx_spot_m, pd.DataFrame)
                and not idx_spot_m.empty
                and "代码" in idx_spot_m.columns
            ):
                def _idx_close_m(code_i):
                    row_i = idx_spot_m[idx_spot_m["代码"].astype(str) == code_i]
                    if row_i.empty:
                        return None
                    return to_float(row_i.iloc[0].get("最新价"))

                b_parts = []
                for fcode, iname, icode in (
                    ("IF0", "沪深300", "000300"),
                    ("IH0", "上证50", "000016"),
                    ("IC0", "中证500", "000905"),
                ):
                    fp_v = fut_vals.get(fcode)
                    sp_v = _idx_close_m(icode)
                    if fp_v and sp_v and sp_v > 0:
                        b_parts.append(
                            f"{fcode} {fp_v:.2f} vs {iname} {sp_v:.2f}，"
                            f"基差 {fp_v - sp_v:+.2f}（{(fp_v / sp_v - 1) * 100:+.2f}%）"
                        )
                if b_parts:
                    lines.append("股指期货基差：" + "；".join(b_parts))
    except Exception:
        pass
    try:
        dh = snapshot.get("dimension_history") or {}
        if dh:
            def _pct_txt(v):
                return f"{float(v):.0f}%" if v is not None else "--"
            hp = []
            if dh.get("sentiment_pct20") is not None or dh.get("sentiment_pct60") is not None:
                hp.append(
                    f"情绪分近20日分位 {_pct_txt(dh.get('sentiment_pct20'))}/"
                    f"近60日 {_pct_txt(dh.get('sentiment_pct60'))}"
                )
            if dh.get("max_board_pct20") is not None or dh.get("max_board_pct60") is not None:
                hp.append(
                    f"最高连板近20日分位 {_pct_txt(dh.get('max_board_pct20'))}/"
                    f"近60日 {_pct_txt(dh.get('max_board_pct60'))}"
                )
            if dh.get("volume_pct20") is not None or dh.get("volume_pct60") is not None:
                hp.append(
                    f"成交额近20日分位 {_pct_txt(dh.get('volume_pct20'))}/"
                    f"近60日 {_pct_txt(dh.get('volume_pct60'))}"
                )
            if hp:
                lines.append(
                    f"历史分位（已有 {dh.get('samples', 0)} 个历史快照）："
                    + "；".join(hp)
                )
        streaks = snapshot.get("sector_streaks") or {}
        if streaks:
            stxt = "、".join(
                f"{k} 连续净流入 {v} 天"
                for k, v in sorted(streaks.items(), key=lambda kv: -kv[1])[:5]
            )
            lines.append("资金连续净流入板块：" + stxt)
    except Exception:
        pass
    try:
        miss = []
        bd = snapshot.get("breadth") or {}
        if not (bd.get("total") or 0):
            miss.append("涨跌家数")
        if snapshot.get("market_amount") is None:
            miss.append("市场成交额")
        if not snapshot.get("limit_stats"):
            miss.append("涨跌停池")
        sr = snapshot.get("sector_rank")
        if sr is None or getattr(sr, "empty", True):
            miss.append("板块排行")
        if not snapshot.get("main_flow"):
            miss.append("主力资金")
        for key, label in (
            ("global_spot", "全球指数"),
            ("hk_index_spot", "港股指数"),
            ("commodity_spot", "主要物资"),
        ):
            v = snapshot.get(key)
            if v is None or getattr(v, "empty", True):
                miss.append(label)
        if miss:
            lines.append("- 数据缺失/降级：" + "、".join(dict.fromkeys(miss)))
    except Exception:
        pass
    return "\n".join(lines)


_HIGH_PRIORITY_MARKERS = (
    "###", "【时间与数据说明", "【数据源可靠性", "【当前模拟盘状态", "【近期复盘反馈",
    "实时：", "量能：", "资金：", "估值：", "盘中特征：", "今日涨跌停状态：",
    "日K技术", "技术指标：", "均线形态：", "周线趋势：", "关键价位：",
    "关键支撑/压力", "相对强弱：", "相对行业：", "策略共识",
    "规则风险标记：", "数据缺失/降级：", "公司公告", "个股/行业新闻",
    "宏观与突发事件快讯", "行业与事件影响", "风险", "公告", "新闻", "事件",
    "立案", "减持", "解禁", "预亏", "ST", "退市", "重大", "突发",
    "市场情绪综合分", "涨跌停：", "成交额：", "A股指数", "科技主要板块",
    "板块排行", "全球主要指数", "港股指数", "主要物资",
)


def _compact_context_text(text: str, max_chars: int = 4200) -> str:
    """控制上下文长度：优先保留持仓/价格/量能/资金/技术/相对强弱/风险事件，其次低优先级细节。"""
    if not text or len(text) <= max_chars:
        return text
    high, other = [], []
    for line in text.split("\n"):
        if any(k in line for k in _HIGH_PRIORITY_MARKERS):
            high.append(line)
        else:
            other.append(line)
    out = "\n".join(high)
    if len(out) > max_chars:
        return out[:max_chars]
    for line in other:
        if len(out) + len(line) + 1 > max_chars:
            break
        out += "\n" + line
    return out


def _build_ai_feedback_summary() -> str:
    """从近期建议历史与风控事件生成复盘摘要，注入提示词约束模型（不堆原始案例）。"""
    lines = []
    try:
        hist = _load_advice_history()[-200:]
        if hist:
            acts = [r for r in hist if r.get("action") in ("买", "卖")]
            if acts:
                confs = []
                for r in acts:
                    try:
                        confs.append(float(r.get("confidence") or 0))
                    except Exception:
                        pass
                avg_c = sum(confs) / len(confs) if confs else None
                lines.append(
                    f"近期买/卖建议 {len(acts)} 条"
                    + (f"，平均置信度 {avg_c:.2f}" if avg_c is not None else "")
                )
            flag_counts = {}
            disagree_n = 0
            for r in hist:
                if r.get("sample_disagree"):
                    disagree_n += 1
                for f in list(r.get("risk_flags") or []) + list(
                    r.get("rule_risk_flags") or []
                ):
                    fs = str(f).strip()
                    if fs:
                        flag_counts[fs] = flag_counts.get(fs, 0) + 1
            if flag_counts:
                top_flags = sorted(flag_counts.items(), key=lambda kv: -kv[1])[:5]
                lines.append(
                    "近期建议常见风险标签："
                    + "、".join(f"{k}×{v}" for k, v in top_flags)
                )
            if disagree_n:
                lines.append(
                    f"近期多次采样分歧降级 {disagree_n} 条，对高置信度结论仍需保持谨慎"
                )
    except Exception:
        pass
    try:
        events = _load_risk_events()[-100:]
        if events:
            filled = [e for e in events if e.get("status") == "filled"]
            kind_counts = {}
            for e in events:
                kd = str(e.get("guard_kind") or "unknown")
                kind_counts[kd] = kind_counts.get(kd, 0) + 1
            rp_vals = []
            for e in filled:
                try:
                    if e.get("realized_pnl") is not None:
                        rp_vals.append(float(e.get("realized_pnl")))
                except Exception:
                    pass
            rp_txt = f"{sum(rp_vals):+,.2f}" if rp_vals else "--"
            lines.append(
                "近期风控出场："
                + "、".join(f"{k} {v} 次" for k, v in kind_counts.items())
                + f"；已成交 {len(filled)} 笔，已实现盈亏合计 {rp_txt}"
            )
            loss_n = sum(1 for x in rp_vals if x < 0)
            if loss_n:
                lines.append(
                    f"其中亏损出场 {loss_n} 笔：优先避免在数据缺失、高波动、追高"
                    "或风险标签未消除时给出高置信度重仓建议"
                )
    except Exception:
        pass
    if not lines:
        return ""
    return (
        "【近期复盘反馈（自动汇总，仅供风险约束参考）】\n"
        + "\n".join("- " + x for x in lines)
    )


def _build_ai_prompt(market_text: str, stock_texts: list[str]) -> str:
    return (
        "请基于以下 A 股行情数据，对所给自选股逐一做客观分析并给出操作建议。\n"
        "要求：\n"
        "1. 每只股票使用统一结构：\n"
        "   - 结论：加仓/持有/减仓/观望 之一；置信度（0-1，按证据清单：趋势/量能/资金/"
        "相对强弱/事件催化/风险项逐项权衡）；适用周期（T+1/T+3/T+5）\n"
        "   - 依据：2-4 条，必须引用给定数据并带数值，不得编造未提供的信息\n"
        "   - 关键价位：支撑、压力、失效/止损条件\n"
        "   - 风险点与风险标记（立案/减持/解禁/业绩预亏/ST/连续涨停高位/数据缺失等）\n"
        "2. 关键数据缺失/缓存准备中时，必须明确说明并降低置信度或倾向持有/观望，不得臆测。\n"
        "3. 结合当前时间与交易阶段（盘中/尾盘/收盘后）判断；盘中日K未收盘需注明。\n"
        "4. 如提供了【公司公告】【个股/行业新闻】【宏观与突发事件快讯】【行业与事件影响】，"
        "请结合其分析并标注日期/来源，严格区分确定事实与传闻、直接与间接影响。\n"
        "5. 最后声明：仅供参考，不构成投资建议。\n\n"
        "【大盘与市场】\n" + market_text + "\n\n"
        "【自选股数据】\n" + "\n\n".join(stock_texts)
    )


def _build_ai_review_prompt(market_text: str, stock_texts: list[str],
                            first_result: str) -> str:
    """第二阶段复核提示词：对照原始数据挑错并修正结论。"""
    return (
        "你是一名审校分析师。下面是【原始行情数据】和【第一阶段分析结论】。\n"
        "请做第二阶段复核：\n"
        "1. 核对第一阶段结论与数据是否一致（数值、涨跌、估值、技术指标、公告/新闻引用）。\n"
        "2. 核对结论、置信度、支撑/压力/失效条件、风险标记是否有数据依据；"
        "若第一阶段未按「结论/置信度/周期/依据/关键价位/风险点」结构输出，请补齐或修正。\n"
        "3. 重点检查风控红线：ST/退市/停牌、立案调查/处罚、大额减持/解禁、业绩预亏/下修、"
        "连续涨停高位/炸板、流动性不足、重大事件不确定、关键数据缺失；"
        "触发时应明确标出并降低置信度。\n"
        "4. 指出明显错误、过度推断、前后矛盾或遗漏的关键风险点（如无问题请明确说明）。\n"
        "5. 对每只股票给出最终复核意见：维持/修正结论，并给出调整后的置信度（高/中/低）"
        "与适用周期（T+1/T+3/T+5）。\n"
        "6. 关键数据缺失时须降低置信度；不得引入原始数据中不存在的新事实；最后声明仅供参考。\n\n"
        "【原始行情数据】\n" + market_text + "\n\n" + "\n\n".join(stock_texts)
        + "\n\n【第一阶段分析结论】\n" + first_result
    )


def _build_ai_advice_review_prompt(market_text: str, stock_texts: list[str],
                                   codes: list[str], first_advice: dict) -> str:
    """AI建议第二阶段：独立风控审校（Risk Manager），审核买/卖建议并输出最终 JSON。"""
    return (
        "你是独立的 A股风控审校（Risk Manager），负责对第一轮可操作建议（买/卖）做红线审查。\n"
        "请逐只对照原始行情/持仓/资讯数据，核查以下风险清单：\n"
        "1) ST/退市风险、停牌；2) 立案调查/处罚/问询/诉讼；3) 大额减持/解禁；\n"
        "4) 业绩预亏/业绩下修；5) 连续涨停高位/炸板/封板资金弱；6) 流动性不足；\n"
        "7) 重大事件不确定（重组/关税/冲突等未落地）；8) 关键数据缺失或缓存准备中；\n"
        "9) 追高（接近60日高点/RSI超买/远离均线）；"
        "10) 与周线趋势/技术共识/相对行业强弱明显背离；\n"
        "11) 与当前持仓/可用资金/上次建议冲突（卖出需注意 T+1 可卖数量）。\n"
        "处理规则：\n"
        "- 买入建议命中任一红线（1~4、重大事件未落地、流动性严重不足）→ 必须否决买入，"
        "改为「持有」或「观望」，confidence ≤ 0.5，并在 risk_flags 写明原因；\n"
        "- 卖出建议不因风控否决，但数据缺失或依据不足时 confidence 下调 0.1~0.2；\n"
        "- 未触发红线但命中其他风险项 → confidence 下调 0.1~0.2，risk_flags 补充；\n"
        "- 无风险项则维持原结论与置信度。\n"
        "严格只输出最终 JSON 对象（不要任何解释或 markdown 代码块），格式与第一轮相同：\n"
        '{"股票代码": {"action": "买|卖|持有|观望", "confidence": 0.0到1.0的小数, '
        '"horizon": "T+1|T+3|T+5", "reason": "简明理由", '
        '"support": 支撑价或null, "resistance": 压力价或null, '
        '"stop_loss": 失效/止损价或null, "risk_flags": ["风险标签"], '
        '"evidence": ["关键数据依据"]}}\n'
        "必须覆盖这些可操作代码：" + "、".join(codes) + "\n"
        "不得引入原始数据中不存在的新事实。\n\n"
        "【原始行情数据】\n" + market_text + "\n\n" + "\n\n".join(stock_texts)
        + "\n\n【第一轮可操作建议 JSON】\n" + json.dumps(first_advice, ensure_ascii=False)
    )


def _ai_settings() -> tuple[int, float]:
    """读取 AI建议策略设置：请求间隔(分钟) 与 置信度阈值。"""
    cfg = load_ai_config()
    try:
        interval = int(float(cfg.get("ai_interval_min", 60)))
    except Exception:
        interval = 60
    interval = max(5, min(240, interval))
    try:
        confidence = float(cfg.get("ai_confidence", 0.6))
    except Exception:
        confidence = 0.6
    confidence = min(max(confidence, 0.0), 1.0)
    return interval, confidence


def _ai_use_news() -> bool:
    """是否让 AI 分析/建议结合个股新闻与宏观/突发快讯（默认关闭，保持原逻辑）。"""
    try:
        return bool(load_ai_config().get("ai_use_news", False))
    except Exception:
        return False


def _ai_two_stage_enabled() -> bool:
    """是否启用第二阶段复核/风控审校（默认开启；可关闭以降低耗时与成本）。"""
    try:
        return bool(load_ai_config().get("ai_two_stage", True))
    except Exception:
        return True


def _ai_exec_config() -> dict:
    """AI建议执行端风控/仓位参数（来自 ai_config.json，带默认值）。"""
    cfg = load_ai_config()

    def _b(key, default):
        try:
            return bool(cfg.get(key, default))
        except Exception:
            return default

    def _f(key, default, lo, hi):
        try:
            v = float(cfg.get(key, default))
        except Exception:
            v = default
        return min(max(v, lo), hi)

    return {
        "two_stage": _b("ai_two_stage", True),
        "dynamic_sizing": _b("ai_dynamic_sizing", True),
        "regime_filter": _b("ai_regime_filter", True),
        "risk_flag_block": _b("ai_risk_flag_block", True),
        "max_position_pct": _f("ai_max_position_pct", 25.0, 5.0, 100.0) / 100.0,
        "max_daily_trades": int(_f("ai_max_daily_trades", 10, 1, 100)),
        "flip_cooldown_min": int(_f("ai_flip_cooldown_min", 60, 0, 240)),
        "base_position_pct": _f("ai_base_position_pct", 10.0, 2.0, 50.0) / 100.0,
        "price_drift_pct": _f("ai_price_drift_pct", 3.0, 0.0, 20.0),
        "take_profit_pct": _f("ai_take_profit_pct", 50.0, 10.0, 100.0) / 100.0,
        "time_stop": _b("ai_time_stop", True),
        "signal_max_age_min": int(_f("ai_signal_max_age_min", 0, 0, 480)),
        # 账户级风控
        "max_total_position_pct": _f("ai_max_total_position_pct", 80.0, 10.0, 100.0) / 100.0,
        "max_industry_pct": _f("ai_max_industry_pct", 30.0, 5.0, 100.0) / 100.0,
        "max_industry_count": int(_f("ai_max_industry_count", 3, 1, 50)),
        "max_concept_pct": _f("ai_max_concept_pct", 40.0, 5.0, 100.0) / 100.0,
        "max_concept_count": int(_f("ai_max_concept_count", 4, 1, 50)),
        "max_drawdown_pct": _f("ai_max_drawdown_pct", 10.0, 0.0, 100.0),
        "max_daily_loss_pct": _f("ai_max_daily_loss_pct", 5.0, 0.0, 100.0),
        "consecutive_loss_n": int(_f("ai_consecutive_loss_n", 3, 0, 20)),
        "loss_cooldown_min": int(_f("ai_loss_cooldown_min", 120, 0, 1440)),
        "loss_size_factor": _f("ai_loss_size_factor_pct", 50.0, 10.0, 100.0) / 100.0,
        "min_risk_reward": _f("ai_min_risk_reward", 1.5, 0.0, 10.0),
        "risk_per_trade_pct": _f("ai_risk_per_trade_pct", 1.0, 0.0, 20.0),
    }


def _ai_sampling_config() -> dict:
    """采样/一致性/成本控制配置（ai_config.json，带默认值）。"""
    cfg = load_ai_config()

    def _f(key, default, lo, hi):
        try:
            v = float(cfg.get(key, default))
        except Exception:
            v = default
        return min(max(v, lo), hi)

    def _b(key, default):
        try:
            return bool(cfg.get(key, default))
        except Exception:
            return default

    return {
        "manual_temperature": _f("ai_manual_temperature", 0.5, 0.0, 1.5),
        "advice_temperature": _f("ai_advice_temperature", 0.2, 0.0, 1.5),
        "consistency_check": _b("ai_consistency_check", True),
        "consistency_band": _f("ai_consistency_band", 0.10, 0.0, 0.5),
        "daily_call_limit": int(_f("ai_daily_call_limit", 100, 0, 100000)),
        "daily_budget": _f("ai_daily_budget", 20.0, 0.0, 100000.0),
        "price_input_per_m": _f("ai_price_input_per_m", 2.0, 0.0, 10000.0),
        "price_output_per_m": _f("ai_price_output_per_m", 8.0, 0.0, 10000.0),
        "notify_enabled": _b("ai_notify_enabled", False),
        "notify_webhook": str(cfg.get("ai_notify_webhook", "") or "").strip(),
    }


def _rotate_jsonl_if_needed(path: Path, max_bytes: int = 2_000_000,
                            keep_lines: int = 2000) -> None:
    """JSONL 文件超过阈值时保留最近若干行，防止无限增长。"""
    try:
        if not path.exists() or path.stat().st_size <= max_bytes:
            return
        lines = path.read_text(encoding="utf-8").splitlines()
        keep = lines[-keep_lines:]
        tmp = path.parent / (path.name + ".tmp")
        tmp.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def _append_usage_log(rec: dict) -> None:
    if not rec:
        return
    try:
        AI_USAGE_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        _rotate_jsonl_if_needed(AI_USAGE_LOG_FILE)
        with AI_USAGE_LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _load_usage_log() -> list[dict]:
    try:
        if not AI_USAGE_LOG_FILE.exists():
            return []
        out = []
        for line in AI_USAGE_LOG_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except Exception:
                continue
            if isinstance(data, dict):
                out.append(data)
        return out
    except Exception:
        return []


def _ai_usage_summary(date_str: str | None = None) -> dict:
    """按日汇总 DeepSeek 调用：次数、tokens、估算费用、平均耗时与最近记录。"""
    target = date_str or dt.date.today().strftime("%Y-%m-%d")
    recs = [
        r for r in _load_usage_log()
        if str(r.get("date") or "") == target
    ]
    prompt_tokens = sum(int(r.get("prompt_tokens") or 0) for r in recs)
    completion_tokens = sum(int(r.get("completion_tokens") or 0) for r in recs)
    total_tokens = sum(int(r.get("total_tokens") or 0) for r in recs)
    cost = sum(float(r.get("cost_cny") or 0) for r in recs)
    elapsed_vals = [
        float(r.get("elapsed") or 0) for r in recs
        if r.get("elapsed") is not None
    ]
    return {
        "date": target,
        "calls": len(recs),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "cost_cny": cost,
        "avg_elapsed": (
            sum(elapsed_vals) / len(elapsed_vals) if elapsed_vals else None
        ),
        "recent": recs[-20:],
    }


def _ai_budget_block_reason() -> str | None:
    """检查每日调用次数 / 预算上限；超限返回原因，否则 None。"""
    cfg = _ai_sampling_config()
    summary = _ai_usage_summary()
    limit = int(cfg.get("daily_call_limit") or 0)
    if limit > 0 and summary["calls"] >= limit:
        return (
            f"已达到每日 DeepSeek 调用上限 {limit} 次"
            f"（今日已调用 {summary['calls']} 次）"
        )
    budget = float(cfg.get("daily_budget") or 0)
    if budget > 0 and float(summary["cost_cny"]) >= budget:
        return (
            f"已达到每日 DeepSeek 预算上限 ¥{budget:.2f}"
            f"（今日预估费用 ¥{summary['cost_cny']:.2f}）"
        )
    return None


def _record_ai_call(meta: dict) -> None:
    cfg = _ai_sampling_config()
    usage = meta.get("usage") or {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    total_tokens = int(
        usage.get("total_tokens") or (prompt_tokens + completion_tokens)
    )
    cost = (
        prompt_tokens * float(cfg.get("price_input_per_m") or 0)
        + completion_tokens * float(cfg.get("price_output_per_m") or 0)
    ) / 1_000_000
    now = dt.datetime.now()
    _append_usage_log({
        "ts": meta.get("ts") or time.time(),
        "datetime": now.strftime("%Y-%m-%d %H:%M:%S"),
        "date": now.strftime("%Y-%m-%d"),
        "model": meta.get("model") or AI_MODEL_NAME,
        "purpose": meta.get("purpose") or "",
        "temperature": meta.get("temperature"),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "cost_cny": round(cost, 6),
        "elapsed": round(float(meta.get("elapsed") or 0), 3),
    })


_NOTIFY_LAST = {}
_NOTIFY_LOCK = threading.Lock()


def _send_ai_notification(title: str, message: str, key: str | None = None,
                          cooldown_sec: int = 60) -> None:
    """系统日志 + 可选 Webhook 通知（企业微信/钉钉/Server酱/通用 JSON）。"""
    try:
        now = time.time()
        if key:
            with _NOTIFY_LOCK:
                last = float(_NOTIFY_LAST.get(key, 0) or 0)
                if now - last < cooldown_sec:
                    return
                _NOTIFY_LAST[key] = now
    except Exception:
        pass
    try:
        add_log(f"通知：{title} - {message}", "info")
    except Exception:
        pass
    try:
        cfg = load_ai_config()
        if not bool(cfg.get("ai_notify_enabled", False)):
            return
        url = str(cfg.get("ai_notify_webhook", "") or "").strip()
        if not url:
            return
        text = f"【{title}】{message}"
        if "qyapi.weixin.qq.com" in url or "oapi.dingtalk.com" in url:
            payload = {"msgtype": "text", "text": {"content": text}}
        elif "serverchan" in url or "sctapi" in url:
            payload = {"title": title, "desp": message}
        else:
            payload = {"title": title, "content": message, "text": text}

        def _post():
            try:
                import requests
                requests.post(url, json=payload, timeout=5)
            except Exception:
                pass

        threading.Thread(target=_post, daemon=True).start()
    except Exception:
        pass


_AI_RISK_BLOCK_KEYWORDS = (
    "ST", "退市", "立案", "处罚", "停牌", "预亏", "下修", "财务造假", "重大违法",
    "信息披露违规", "虚假记载", "误导性陈述",
)
_AI_RISK_HALF_KEYWORDS = (
    "减持", "解禁", "连续涨停", "炸板", "流动性", "重大事件", "不确定",
    "高波动", "数据缺失", "问询", "关注函", "监管函", "诉讼", "仲裁",
    "商誉", "减值", "质押", "冻结", "失信", "被执行",
)


def _parse_horizon_days(horizon: str) -> int | None:
    """把 T+1/T+3/T+5 等周期解析为交易日天数。"""
    m = re.search(r"(\d+)", str(horizon or "").strip())
    if not m:
        return None
    try:
        v = int(m.group(1))
    except Exception:
        return None
    if v <= 0 or v > 60:
        return None
    return v


def _ai_risk_flag_effect(risk_flags) -> tuple[bool, float]:
    """执行端 risk_flags 硬约束：返回 (是否禁止买入, 仓位缩放系数)。"""
    flags = risk_flags if isinstance(risk_flags, list) else (
        [risk_flags] if risk_flags else []
    )
    txt = " ".join(str(x) for x in flags).upper()
    if not txt.strip():
        return False, 1.0
    if any(k.upper() in txt for k in _AI_RISK_BLOCK_KEYWORDS):
        return True, 0.0
    if any(k.upper() in txt for k in _AI_RISK_HALF_KEYWORDS):
        return False, 0.5
    return False, 1.0


def _log_ai_exec_note(code: str, stock: str, action: str, message: str,
                      throttle_sec: int = 300) -> None:
    """把 AI 建议执行端被拦截/风控处理的原因写入系统日志（带节流防刷屏）。"""
    try:
        now = time.time()
        store = st.session_state.setdefault("ai_exec_note_ts", {})
        if not isinstance(store, dict):
            store = {}
            st.session_state["ai_exec_note_ts"] = store
        key = (str(code), str(action), str(message)[:80])
        if now - float(store.get(key, 0) or 0) < throttle_sec:
            return
        store[key] = now
        if len(store) > 1000:
            cutoff = now - throttle_sec
            for k in [k for k, v in store.items() if float(v or 0) < cutoff]:
                store.pop(k, None)
        add_log(f"AI建议[{code} {stock}] {action}：{message}", "info")
    except Exception:
        pass


def _rule_risk_flags_for_code(code: str, name: str = "") -> list[str]:
    """执行端规则风险标签：ST 名称 + 公告风险关键词扫描（不依赖资讯开关）。"""
    flags = []
    if "ST" in str(name).upper():
        flags.append("ST/退市风险")
    try:
        for ar in news_context.scan_announcement_risks(code, days=7):
            fl = str(ar.get("flag") or "").strip()
            if fl and fl not in flags:
                flags.append(fl)
    except Exception:
        pass
    return flags


_AI_BROAD_CONCEPTS = {
    "融资融券", "深股通", "沪股通", "富时罗素", "MSCI中国", "标准普尔",
    "QFII重仓", "基金重仓", "保险重仓", "社保重仓", "机构重仓",
    "预盈预增", "业绩预降", "次新股", "国企改革", "央企改革",
    "一带一路", "长江三角", "粤港澳", "雄安新区", "创投",
    "参股银行", "参股券商", "参股保险", "转债标的", "股权转让",
}


def _ai_specific_concepts(code: str, limit: int = 2) -> list[str]:
    """取个股的概念板块，过滤宽泛/资金属性概念，用于概念集中度风控。"""
    try:
        concepts = news_context.get_stock_concepts(code, limit=12)
    except Exception:
        return []
    out = []
    for c in concepts or []:
        cs = str(c).strip()
        if not cs or cs in _AI_BROAD_CONCEPTS:
            continue
        out.append(cs)
        if len(out) >= limit:
            break
    return out


def _read_ai_signals() -> dict:
    try:
        data = json.loads(strategy_ai.AI_SIGNALS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_ai_signals(data: dict) -> None:
    try:
        tmp = strategy_ai.AI_SIGNALS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, strategy_ai.AI_SIGNALS_FILE)
    except Exception:
        pass


def _parse_ai_advice(text: str, codes: list[str]) -> dict:
    """解析模型返回的 JSON 建议；只保留合法代码与合法 action。"""
    s = (text or "").strip()
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```$", "", s)
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        raw = json.loads(s[start:end + 1])
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for code in codes:
        item = raw.get(code)
        if not isinstance(item, dict):
            continue
        action = str(item.get("action", "")).strip()
        if action.startswith("买"):
            action = "买"
        elif action.startswith("卖"):
            action = "卖"
        elif action in ("持有", "观望", "hold", "watch"):
            action = "持有" if action in ("持有", "hold") else ("观望" if action == "watch" else action)
        else:
            continue
        try:
            conf = float(item.get("confidence", 0.0))
        except Exception:
            conf = 0.0
        if conf > 1.0:
            conf = conf / 100.0
        conf = min(max(conf, 0.0), 1.0)

        def _num_or_none(v):
            if v is None or str(v).strip().lower() in ("null", "none", "nan", ""):
                return None
            try:
                fv = float(str(v).replace("元", "").strip())
                return round(fv, 3) if fv == fv else None
            except Exception:
                return None

        horizon = str(item.get("horizon") or "").strip()[:12]
        risk_flags = item.get("risk_flags")
        if isinstance(risk_flags, str):
            risk_flags = [risk_flags]
        elif not isinstance(risk_flags, list):
            risk_flags = []
        risk_flags = [str(x)[:24] for x in risk_flags if str(x).strip()][:6]

        evidence = item.get("evidence")
        if isinstance(evidence, str):
            evidence = [evidence]
        elif not isinstance(evidence, list):
            evidence = []
        evidence = [str(x)[:140] for x in evidence if str(x).strip()][:5]

        out[str(code)] = {
            "action": action,
            "confidence": round(conf, 3),
            "reason": str(item.get("reason", ""))[:200],
            "horizon": horizon,
            "support": _num_or_none(item.get("support")),
            "resistance": _num_or_none(item.get("resistance")),
            "stop_loss": _num_or_none(item.get("stop_loss")),
            "risk_flags": risk_flags,
            "evidence": evidence,
        }
    return out


def _build_ai_advice_prompt(market_text: str, stock_texts: list[str],
                            codes: list[str]) -> str:
    return (
        "请基于以下A股行情数据，对每只自选股给出短期操作建议。\n"
        "严格只输出一个 JSON 对象（不要任何解释或 markdown 代码块），格式：\n"
        '{"股票代码": {"action": "买|卖|持有|观望", "confidence": 0.0到1.0的小数, '
        '"horizon": "T+1|T+3|T+5", "reason": "简明理由", '
        '"support": 支撑价或null, "resistance": 压力价或null, '
        '"stop_loss": 失效/止损价或null, "risk_flags": ["风险标签"], '
        '"evidence": ["关键数据依据"]}}\n'
        "必须覆盖这些代码：" + "、".join(codes) + "\n"
        "要求：\n"
        "1. confidence 需按证据清单权衡（趋势/量能/资金/相对强弱/事件催化/风险项）；"
        "关键数据缺失或显示缓存准备中/-- 时须降低置信度或给持有/观望，不得臆测。\n"
        "2. risk_flags 仅从数据中识别，可含：立案调查、减持、解禁、业绩预亏、ST/退市风险、"
        "连续涨停高位、流动性不足、重大事件不确定、高波动、数据缺失；无则空数组。\n"
        "3. support/resistance/stop_loss 尽量给出合理价位（可基于均线/区间高低点），无法判断填 null。\n"
        "4. 结合【当前模拟盘状态】：买入需考虑可用资金与集中度，卖出需考虑可卖数量（T+1）；"
        "若结论与【上次建议】相反或改变，必须给出新的明确依据。\n"
        "5. 如提供了【公司公告】【个股/行业新闻】【宏观与突发事件快讯】【行业与事件影响】，"
        "请结合其判断并简要注明依据，区分确定事实与传闻、直接与间接影响，"
        "不得编造未提供的信息。\n\n"
        "【大盘与市场】\n" + market_text + "\n\n"
        "【自选股数据】\n" + "\n\n".join(stock_texts)
    )


def _advice_portfolio_context(codes: list[str]) -> str:
    """当前 AI建议策略模拟盘持仓/可用资金与上次建议（供提示词参考）。"""
    lines = ["【当前模拟盘状态（AI建议策略，实时账本）】"]
    try:
        acc = paper_db.get_account(paper_db.MODE_LIVE, AI_STRATEGY_NAME)
    except Exception:
        acc = None
    try:
        positions = (
            paper_db.get_positions(paper_db.MODE_LIVE, AI_STRATEGY_NAME) if acc else []
        )
    except Exception:
        positions = []

    def _fmt_price(v):
        try:
            return f"{float(v):.2f}"
        except Exception:
            return "--"

    if not acc:
        lines.append("- 模拟盘账户未创建；按无持仓、资金未知处理。")
    else:
        try:
            lines.append(f"- 可用资金：{float(acc.get('cash') or 0):,.0f} 元")
        except Exception:
            lines.append("- 可用资金：--")
        pos_list = []
        held_codes = set()
        for p in positions:
            try:
                qty = int(p.get("quantity") or 0)
            except Exception:
                qty = 0
            if qty <= 0:
                continue
            code_p = str(p.get("code"))
            held_codes.add(code_p)
            avail = p.get("available")
            pos_list.append(
                f"{code_p} {p.get('stock', '')} 持仓{qty}股"
                f"（可卖{avail if avail is not None else '--'}股，"
                f"成本{_fmt_price(p.get('avg_cost'))}，现价{_fmt_price(p.get('last_price'))}）"
            )
        lines.append("- 当前持仓：" + ("；".join(pos_list) if pos_list else "无"))
        not_held = [str(c) for c in codes if str(c) not in held_codes]
        if not_held:
            lines.append("- 自选股中当前未持有：" + "、".join(not_held))

    try:
        sig = _read_ai_signals()
        prev_adv = sig.get("advice") or {}
        prev_at = str(sig.get("generated_at") or "")
        if isinstance(prev_adv, dict) and prev_adv:
            parts = []
            for c in codes:
                item = prev_adv.get(str(c))
                if isinstance(item, dict):
                    parts.append(
                        f"{c}: {item.get('action', '--')}"
                        f"（置信度 {item.get('confidence', '--')}）"
                    )
            lines.append(
                f"- 上次建议（{prev_at or '时间未知'}）："
                + ("；".join(parts) if parts else "无")
            )
        else:
            lines.append("- 上次建议：无")
    except Exception:
        lines.append("- 上次建议：无")
    lines.append(
        "- 交易约束：A股 T+1，当日买入不可卖；买入不超过可用资金；"
        "若结论与上次相反或改变，必须给出新的明确依据，避免无依据频繁反向。"
    )
    return "\n".join(lines)


def _sanitize_advice_item(item: dict, ref_price=None) -> tuple[dict, list]:
    """确定性校验 AI 建议条目：周期/置信度/价位关系；非法字段修正并降置信度。"""
    out = dict(item)
    notes = []
    hz_raw = str(out.get("horizon") or "").strip().upper().replace(" ", "")
    if hz_raw:
        m = re.search(r"(\d+)", hz_raw)
        if m and int(m.group(1)) in (1, 3, 5):
            out["horizon"] = f"T+{int(m.group(1))}"
        else:
            notes.append(f"周期无效({out.get('horizon')})→置空")
            out["horizon"] = ""
    try:
        conf = float(out.get("confidence") or 0.0)
        if conf != conf:
            raise ValueError
        conf = min(max(conf, 0.0), 1.0)
    except Exception:
        conf = 0.0
        notes.append("置信度无效→0")
    out["confidence"] = round(conf, 3)

    def _clean_price(key):
        v = out.get(key)
        if v is None:
            return None
        try:
            f = float(v)
            if f != f or f <= 0:
                notes.append(f"{key}无效→null")
                return None
            return round(f, 3)
        except Exception:
            notes.append(f"{key}无效→null")
            return None

    for key in ("support", "resistance", "stop_loss"):
        out[key] = _clean_price(key)
    rp = to_float(ref_price)
    action = str(out.get("action") or "")
    if rp and rp > 0 and action == "买":
        if out.get("support") is not None and out["support"] >= rp:
            notes.append("support>=现价→null")
            out["support"] = None
        if out.get("resistance") is not None and out["resistance"] <= rp:
            notes.append("resistance<=现价→null")
            out["resistance"] = None
        if out.get("stop_loss") is not None and out["stop_loss"] >= rp:
            notes.append("stop_loss>=现价→null")
            out["stop_loss"] = None
    if (
        out.get("support") is not None
        and out.get("resistance") is not None
        and out["support"] >= out["resistance"]
    ):
        notes.append("support>=resistance→清空支撑")
        out["support"] = None
    if (
        out.get("stop_loss") is not None
        and out.get("resistance") is not None
        and out["stop_loss"] >= out["resistance"]
    ):
        notes.append("stop_loss>=resistance→清空止损")
        out["stop_loss"] = None
    if notes:
        old_conf = out["confidence"]
        new_conf = round(max(0.0, old_conf - 0.05), 3)
        out["confidence"] = new_conf
        notes.append(f"校验修正→置信度 {old_conf:.2f}→{new_conf:.2f}")
        out["validation_notes"] = notes
    return out, notes


def _start_ai_advice_job(codes: list[str], snapshot: dict, ctx=None,
                         api_key: str | None = None) -> bool:
    """后台请求 DeepSeek 生成自选股建议并写入 ai_signals.json。"""
    if not api_key:
        api_key, _ = _get_stored_deepseek_key()
    api_key = str(api_key or "").strip()
    if not api_key:
        return False
    lock = strategy_ai.AI_SIGNALS_FILE.with_suffix(".lock")

    def worker():
        if ctx is not None:
            try:
                from streamlit.runtime.scriptrunner import add_script_run_ctx
                add_script_run_ctx(ctx=ctx)
            except Exception:
                pass
        now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        date_str = dt.date.today().strftime("%Y-%m-%d")
        timing = {}
        t_worker_start = time.time()
        try:
            try:
                news_context.prefetch_caches()
                news_context.prefetch_stock_extras(codes)
            except Exception:
                pass
            snap = snapshot or _call_with_timeout(collect_index_snapshot, 35, {}, ctx, source="market_snapshot")
            spot = _call_with_timeout(get_a_spot, 15, pd.DataFrame(), ctx, source="spot")
            flow = _call_with_timeout(get_fund_flow, 15, pd.DataFrame(), ctx, source="fund_flow")
            cap_map, main_map, val_map = _call_with_timeout(
                get_tencent_metrics, 15, ({}, {}, {}), ctx, source="tencent_metrics"
            )
            prev5_map, prev_day_map = {}, {}
            for c in codes:
                vols = _call_with_timeout(
                    lambda c=c: _recent_prior_volumes(c, 5), 12, [], ctx,
                    source="daily_kline",
                )
                prev5_map[c] = sum(vols) / len(vols) if vols else None
                prev_day_map[c] = vols[0] if vols else None
            names = (
                dict(zip(spot["代码"].astype(str), spot["名称"].astype(str)))
                if not spot.empty else {}
            )
            market_text = _time_context_text() + "\n\n" + _market_ai_context(snap)
            try:
                market_text = market_text + "\n\n" + _advice_portfolio_context(codes)
            except Exception:
                pass
            stock_texts = []
            for c in codes:
                nm = names.get(c, c)
                txt = _call_with_timeout(
                    lambda c=c, nm=nm: _stock_ai_context(
                        c, nm, spot, flow,
                        cap_map, main_map, prev5_map, prev_day_map, val_map,
                        limit_stats=snap.get("limit_stats"),
                    ),
                    30,
                    f"### {c} {nm}\n（行情上下文获取超时）",
                    ctx,
                    source="stock_context",
                )
                stock_texts.append(txt)
            references = []
            if _ai_use_news():
                def _build_news():
                    news_context.prefetch_caches()
                    m_news = news_context.build_market_news_text()
                    items = [
                        news_context.build_stock_context(c, names.get(c, c))
                        for c in codes
                    ]
                    refs = news_context.collect_references(codes, names)
                    return m_news, items, refs

                m_news, s_news, refs = _call_with_timeout(
                    _build_news, 45, ("", [], []), ctx, source="news_bundle"
                )
                if m_news:
                    market_text = market_text + "\n\n" + m_news
                if s_news and len(s_news) == len(stock_texts):
                    stock_texts = [
                        (extra + "\n\n" + txt) if extra else txt
                        for extra, txt in zip(s_news, stock_texts)
                    ]
                references = refs or []
            dq = news_context.build_data_quality_text()
            if dq:
                market_text = market_text + "\n\n" + dq
            feedback_txt = _build_ai_feedback_summary()
            if feedback_txt:
                market_text = market_text + "\n\n" + feedback_txt
            market_text = _compact_context_text(market_text, 6000)
            stock_texts = [_compact_context_text(t, 4200) for t in stock_texts]
            prompt = _build_ai_advice_prompt(market_text, stock_texts, codes)
            sampling_cfg = _ai_sampling_config()
            advice_temp = float(sampling_cfg.get("advice_temperature", 0.2))
            meta_gen = _call_deepseek_meta(
                api_key, prompt, json_mode=True,
                system="你是严谨的A股行情分析助手，只依据给定数据，严格按指定JSON格式输出，不臆造数据。",
                temperature=advice_temp, purpose="advice_generate",
            )
            timing["generate"] = round(float(meta_gen.get("elapsed") or 0), 2)
            text = meta_gen.get("content") or ""
            advice = _parse_ai_advice(text, codes)
            actionable = {
                k: v for k, v in (advice or {}).items()
                if isinstance(v, dict) and v.get("action") in ("买", "卖")
            }
            # 自适应多次采样一致性：
            # 仅对置信度落在 [阈值, 阈值+带宽] 的临界买/卖建议采样；
            # 高置信度直接通过、低于阈值不采样；二次不一致时做第三次，3次多数投票
            consistency_used = False
            sample_disagree_codes = []
            if actionable and sampling_cfg.get("consistency_check", True):
                try:
                    try:
                        conf_th = float(_ai_settings()[1])
                    except Exception:
                        conf_th = 0.6
                    band = float(
                        sampling_cfg.get("consistency_band", 0.10) or 0.10
                    )
                    borderline_codes = []
                    for ck, item in actionable.items():
                        try:
                            cval = float(item.get("confidence") or 0)
                        except Exception:
                            cval = 0.0
                        if conf_th <= cval <= conf_th + band:
                            borderline_codes.append(ck)
                    if borderline_codes:
                        consistency_used = True
                        code_index = {str(c): i for i, c in enumerate(codes)}

                        def _sample_more(sub_codes, purpose):
                            sub_texts = [
                                stock_texts[code_index[c]]
                                for c in sub_codes if c in code_index
                            ]
                            sample_prompt = _build_ai_advice_prompt(
                                market_text, sub_texts, sub_codes
                            )
                            meta_s = _call_deepseek_meta(
                                api_key, sample_prompt, json_mode=True,
                                system=(
                                    "你是严谨的A股行情分析助手，只依据给定数据独立给出判断，"
                                    "严格按指定JSON格式输出，不臆造数据。"
                                ),
                                temperature=advice_temp, purpose=purpose,
                            )
                            timing["consistency"] = round(
                                timing.get("consistency", 0.0)
                                + float(meta_s.get("elapsed") or 0),
                                2,
                            )
                            return _parse_ai_advice(
                                meta_s.get("content") or "", sub_codes
                            )

                        advice_s2 = _sample_more(
                            borderline_codes, "advice_consistency"
                        )
                        merged_s = dict(advice)
                        remaining = []
                        for ck in borderline_codes:
                            a1 = advice.get(ck)
                            a2 = advice_s2.get(ck)
                            if not isinstance(a1, dict):
                                continue
                            act1 = a1.get("action")
                            act2 = a2.get("action") if isinstance(a2, dict) else None
                            if act2 == act1 and act2 in ("买", "卖"):
                                samples = [a1, a2]
                                confs = []
                                for smp in samples:
                                    try:
                                        confs.append(float(smp.get("confidence") or 0))
                                    except Exception:
                                        pass
                                a_new = dict(a1)
                                if confs:
                                    a_new["confidence"] = round(
                                        sum(confs) / len(confs), 3
                                    )
                                flags = list(a1.get("risk_flags") or [])
                                evs = list(a1.get("evidence") or [])
                                for smp in samples[1:]:
                                    for x in (smp.get("risk_flags") or []):
                                        if x not in flags:
                                            flags.append(x)
                                    for x in (smp.get("evidence") or []):
                                        if x not in evs:
                                            evs.append(x)
                                a_new["risk_flags"] = flags
                                a_new["evidence"] = evs
                                merged_s[ck] = a_new
                            else:
                                remaining.append(ck)
                        if remaining:
                            advice_s3 = _sample_more(
                                remaining, "advice_consistency_3"
                            )
                            for ck in remaining:
                                a1 = advice.get(ck)
                                if not isinstance(a1, dict):
                                    continue
                                a2 = advice_s2.get(ck)
                                a3 = advice_s3.get(ck)
                                samples = [a1, a2, a3]
                                actions = [
                                    smp.get("action") if isinstance(smp, dict) else None
                                    for smp in samples
                                ]
                                act1 = a1.get("action")
                                same_count = (
                                    sum(1 for x in actions if x == act1)
                                    if act1 in ("买", "卖") else 0
                                )
                                if act1 in ("买", "卖") and same_count >= 2:
                                    agree_samples = [
                                        smp for smp, act in zip(samples, actions)
                                        if act == act1 and isinstance(smp, dict)
                                    ]
                                    confs = []
                                    for smp in agree_samples:
                                        try:
                                            confs.append(
                                                float(smp.get("confidence") or 0)
                                            )
                                        except Exception:
                                            pass
                                    a_new = dict(a1)
                                    if confs:
                                        a_new["confidence"] = round(
                                            sum(confs) / len(confs), 3
                                        )
                                    flags = list(a1.get("risk_flags") or [])
                                    evs = list(a1.get("evidence") or [])
                                    for smp in agree_samples[1:]:
                                        for x in (smp.get("risk_flags") or []):
                                            if x not in flags:
                                                flags.append(x)
                                        for x in (smp.get("evidence") or []):
                                            if x not in evs:
                                                evs.append(x)
                                    a_new["risk_flags"] = flags
                                    a_new["evidence"] = evs
                                    merged_s[ck] = a_new
                                else:
                                    confs = []
                                    for smp in samples:
                                        if isinstance(smp, dict):
                                            try:
                                                confs.append(
                                                    float(smp.get("confidence") or 0)
                                                )
                                            except Exception:
                                                pass
                                    min_conf = min(confs) if confs else 0.0
                                    flags = list(a1.get("risk_flags") or [])
                                    if "多次采样分歧" not in flags:
                                        flags.append("多次采样分歧")
                                    merged_s[ck] = {
                                        "action": "持有",
                                        "confidence": round(min(min_conf, 0.5), 3),
                                        "reason": (
                                            f"多次独立采样结果不一致，降级为持有/观望"
                                            f"（采样方向：{act1}/{actions[1] or '无'}/"
                                            f"{actions[2] or '无'}）；"
                                            f"原建议理由：{a1.get('reason', '')}"
                                        )[:200],
                                        "horizon": a1.get("horizon") or "",
                                        "support": a1.get("support"),
                                        "resistance": a1.get("resistance"),
                                        "stop_loss": a1.get("stop_loss"),
                                        "risk_flags": flags,
                                        "evidence": a1.get("evidence") or [],
                                    }
                                    sample_disagree_codes.append(ck)
                        advice = merged_s
                        actionable = {
                            k: v for k, v in advice.items()
                            if isinstance(v, dict) and v.get("action") in ("买", "卖")
                        }
                except Exception:
                    pass
            two_stage_used = False
            if actionable and _ai_two_stage_enabled():
                try:
                    two_stage_used = True
                    act_codes = list(actionable.keys())
                    review_prompt = _build_ai_advice_review_prompt(
                        market_text, stock_texts, act_codes, actionable
                    )
                    meta_rev = _call_deepseek_meta(
                        api_key, review_prompt, json_mode=True,
                        system=(
                            "你是独立、严格的风控审校（Risk Manager），只依据给定数据审查"
                            "买/卖建议，命中红线必须否决买入或降低置信度，严格输出JSON，"
                            "不臆造数据。"
                        ),
                        temperature=advice_temp, purpose="advice_review",
                    )
                    timing["review"] = round(
                        float(meta_rev.get("elapsed") or 0), 2
                    )
                    reviewed = _parse_ai_advice(
                        meta_rev.get("content") or "", act_codes
                    )
                    if reviewed:
                        merged = dict(advice)
                        for ck in act_codes:
                            if ck in reviewed:
                                merged[ck] = reviewed[ck]
                        advice = merged
                except Exception:
                    pass
            try:
                price_map = {}
                if not spot.empty and "最新价" in spot.columns:
                    for ck, pv in zip(
                        spot["代码"].astype(str),
                        pd.to_numeric(spot["最新价"], errors="coerce"),
                    ):
                        if pd.notna(pv) and pv > 0:
                            price_map[str(ck)] = float(pv)
                # 记录建议生成时的参考价（执行端用于价格漂移/过期校验）
                # 及规则化公告/ST 风险标签（执行端硬约束使用）
                for ck, item in (advice or {}).items():
                    if isinstance(item, dict):
                        refp = price_map.get(str(ck))
                        item["ref_price"] = refp
                        item["rule_risk_flags"] = _rule_risk_flags_for_code(
                            str(ck), names.get(str(ck), str(ck))
                        )
                        item_sanitized, _vnotes = _sanitize_advice_item(item, refp)
                        advice[ck] = item_sanitized
                try:
                    sent_now = _sentiment_score(
                        snap.get("breadth"),
                        snap.get("market_amount_vs_ma5"),
                        snap.get("market_amount_vs_ma20"),
                        snap.get("limit_stats"),
                        snap.get("main_flow"),
                        snap.get("market_amount"),
                    )
                    sent_score = sent_now.get("score")
                    regime_label = sent_now.get("label") or ""
                except Exception:
                    sent_score, regime_label = None, ""
                consensus_map = {}
                try:
                    for ck, txt in zip(codes, stock_texts):
                        m = re.search(
                            r"策略共识[^：]*：买入 (\d+) 个.*?卖出 (\d+) 个", txt
                        )
                        if m:
                            b_n, s_n = int(m.group(1)), int(m.group(2))
                            consensus_map[str(ck)] = (
                                "买" if b_n > s_n else ("卖" if s_n > b_n else "无")
                            )
                except Exception:
                    consensus_map = {}
                hist_records = []
                for code_key, item in (advice or {}).items():
                    if not isinstance(item, dict):
                        continue
                    act = item.get("action")
                    if act not in ("买", "卖", "持有", "观望"):
                        continue
                    hist_records.append({
                        "ts": time.time(),
                        "datetime": now_str,
                        "date": date_str,
                        "code": str(code_key),
                        "action": act,
                        "confidence": item.get("confidence"),
                        "reason": item.get("reason", ""),
                        "price": price_map.get(str(code_key)),
                        "horizon": item.get("horizon"),
                        "support": item.get("support"),
                        "resistance": item.get("resistance"),
                        "stop_loss": item.get("stop_loss"),
                        "risk_flags": item.get("risk_flags") or [],
                        "rule_risk_flags": item.get("rule_risk_flags") or [],
                        "validation_notes": item.get("validation_notes") or [],
                        "evidence": item.get("evidence") or [],
                        "sentiment_score": sent_score,
                        "regime": regime_label,
                        "consensus": consensus_map.get(str(code_key)),
                        "prompt_version": AI_PROMPT_VERSION,
                        "model": AI_MODEL_NAME,
                        "two_stage": bool(two_stage_used),
                        "consistency_check": bool(consistency_used),
                        "sample_disagree": str(code_key) in sample_disagree_codes,
                    })
                _append_advice_history(hist_records)
            except Exception:
                pass
            timing["total"] = round(time.time() - t_worker_start, 2)
            if advice:
                _write_ai_signals({
                    "generated_at": now_str,
                    "generated_ts": time.time(),
                    "date": date_str,
                    "advice": advice,
                    "references": references,
                    "prompt_version": AI_PROMPT_VERSION,
                    "review_prompt_version": AI_REVIEW_PROMPT_VERSION,
                    "model": AI_MODEL_NAME,
                    "two_stage": bool(two_stage_used),
                    "consistency_check": bool(consistency_used),
                    "sample_disagreements": sample_disagree_codes,
                    "timing": timing,
                    "error": "",
                    "last_error": "",
                    "last_error_at": "",
                    "retry_after_ts": 0,
                })
                try:
                    buys_n = sum(
                        1 for _it in advice.values()
                        if isinstance(_it, dict) and _it.get("action") == "买"
                    )
                    sells_n = sum(
                        1 for _it in advice.values()
                        if isinstance(_it, dict) and _it.get("action") == "卖"
                    )
                    _send_ai_notification(
                        "AI建议已更新",
                        f"自选 {len(advice)} 只：买入 {buys_n}，卖出 {sells_n}，"
                        f"生成于 {now_str}",
                        key="ai_advice_ok", cooldown_sec=60,
                    )
                except Exception:
                    pass
            else:
                old = _read_ai_signals()
                old_advice = old.get("advice") if isinstance(old, dict) else {}
                if isinstance(old_advice, dict) and old_advice:
                    payload = dict(old)
                else:
                    payload = {
                        "generated_at": now_str,
                        "generated_ts": time.time(),
                        "date": date_str,
                        "advice": {},
                        "references": references,
                    }
                err_msg = "解析失败或无有效建议"
                payload["error"] = err_msg
                payload["last_error"] = err_msg
                payload["last_error_at"] = now_str
                payload["retry_after_ts"] = time.time() + 300
                _write_ai_signals(payload)
                try:
                    _send_ai_notification(
                        "AI建议生成失败", err_msg,
                        key="ai_advice_fail", cooldown_sec=300,
                    )
                except Exception:
                    pass
        except Exception as exc:
            old = _read_ai_signals()
            old_advice = old.get("advice") if isinstance(old, dict) else {}
            if isinstance(old_advice, dict) and old_advice:
                payload = dict(old)
            else:
                payload = {
                    "generated_at": now_str,
                    "generated_ts": time.time(),
                    "date": date_str,
                    "advice": {},
                    "references": [],
                }
            payload["error"] = str(exc)
            payload["last_error"] = str(exc)
            payload["last_error_at"] = now_str
            payload["retry_after_ts"] = time.time() + 300
            _write_ai_signals(payload)
            try:
                _send_ai_notification(
                    "AI建议生成失败", str(exc)[:120],
                    key="ai_advice_fail", cooldown_sec=300,
                )
            except Exception:
                pass
        finally:
            try:
                if lock.exists():
                    lock.unlink()
            except Exception:
                pass

    try:
        lock.write_text(str(time.time()), encoding="utf-8")
    except Exception:
        pass
    threading.Thread(target=worker, daemon=True).start()
    return True


def _append_advice_history(records: list[dict]) -> None:
    if not records:
        return
    try:
        AI_HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        _rotate_jsonl_if_needed(AI_HISTORY_FILE)
        with AI_HISTORY_FILE.open("a", encoding="utf-8") as f:
            for rec in records:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _load_advice_history() -> list[dict]:
    try:
        if not AI_HISTORY_FILE.exists():
            return []
        out = []
        for line in AI_HISTORY_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except Exception:
                continue
            if isinstance(data, dict):
                out.append(data)
        return out
    except Exception:
        return []


def _append_risk_events(records: list[dict]) -> None:
    if not records:
        return
    try:
        AI_RISK_EVENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        _rotate_jsonl_if_needed(AI_RISK_EVENTS_FILE)
        with AI_RISK_EVENTS_FILE.open("a", encoding="utf-8") as f:
            for rec in records:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _load_risk_events() -> list[dict]:
    try:
        if not AI_RISK_EVENTS_FILE.exists():
            return []
        out = []
        for line in AI_RISK_EVENTS_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except Exception:
                continue
            if isinstance(data, dict):
                out.append(data)
        return out
    except Exception:
        return []


def _compute_risk_event_stats():
    """AI风控触发（止损/止盈/到期）统计：触发/成交/已实现盈亏/类型分布。"""
    events = _load_risk_events()
    if not events:
        return None
    by_kind = {}
    filled = 0
    realized_sum = 0.0
    realized_n = 0
    win_n = 0
    fill_devs = []
    for e in events[-1000:]:
        kind = str(e.get("guard_kind") or "unknown")
        k = by_kind.setdefault(
            kind, {"total": 0, "filled": 0, "skipped": 0}
        )
        k["total"] += 1
        if e.get("status") == "filled":
            k["filled"] += 1
            filled += 1
            try:
                tp_v = float(e.get("trigger_price") or 0)
                fp_v = float(e.get("fill_price") or 0)
                if tp_v > 0 and fp_v > 0:
                    fill_devs.append((fp_v - tp_v) / tp_v * 100)
            except Exception:
                pass
            rp = e.get("realized_pnl")
            try:
                if rp is not None:
                    rp_f = float(rp)
                    realized_sum += rp_f
                    realized_n += 1
                    if rp_f > 0:
                        win_n += 1
            except Exception:
                pass
        else:
            k["skipped"] += 1
    return {
        "total": sum(v["total"] for v in by_kind.values()),
        "filled": filled,
        "realized_sum": realized_sum,
        "realized_n": realized_n,
        "win_rate": (win_n / realized_n * 100) if realized_n else None,
        "avg_fill_dev_pct": (
            sum(fill_devs) / len(fill_devs) if fill_devs else None
        ),
        "worst_fill_dev_pct": min(fill_devs) if fill_devs else None,
        "by_kind": by_kind,
        "recent": events[-30:],
    }


_CONF_BUCKETS = ("<0.6", "0.6-0.7", "0.7-0.8", "≥0.8")
_HIT_HORIZONS = (1, 5, 20)


def _new_stat_agg():
    return {
        h: {
            "total": 0, "hit": 0, "ret_sum": 0.0,
            "ex_sum": 0.0, "ex_n": 0,
            "mae_sum": 0.0, "mfe_sum": 0.0, "exc_n": 0,
        }
        for h in _HIT_HORIZONS
    }


def _finalize_stat_agg(agg):
    out = {}
    for h in _HIT_HORIZONS:
        a = agg.get(h) or {}
        total = a.get("total", 0)
        if total <= 0:
            continue
        out[h] = {
            "total": total,
            "hit": a.get("hit", 0),
            "hit_rate": a.get("hit", 0) / total * 100,
            "avg_ret": a.get("ret_sum", 0.0) / total,
            "avg_excess": (a["ex_sum"] / a["ex_n"]) if a.get("ex_n") else None,
            "avg_mae": (a["mae_sum"] / a["exc_n"]) if a.get("exc_n") else None,
            "avg_mfe": (a["mfe_sum"] / a["exc_n"]) if a.get("exc_n") else None,
        }
    return out


def _conf_bucket(conf):
    try:
        c = float(conf)
    except Exception:
        return None
    if c < 0.6:
        return "<0.6"
    if c < 0.7:
        return "0.6-0.7"
    if c < 0.8:
        return "0.7-0.8"
    return "≥0.8"


@st.cache_data(ttl=300, show_spinner=False)
def _compute_advice_hit_stats():
    """统计已落盘AI建议：总体/置信度分桶/方向/行情状态/共识/MAE-MFE/相对沪深300。"""
    import bisect

    hist = _load_advice_history()
    if not hist:
        return None
    by_code = {}
    for r in hist[-1000:]:
        act = r.get("action")
        if act not in ("买", "卖"):
            continue
        code = str(r.get("code") or "").strip()
        if not code:
            continue
        by_code.setdefault(code, []).append(r)
    if not by_code:
        return None

    bench_dates, bench_closes = [], []
    try:
        bench = get_index_kline("a_index", "sh000300")
        if bench is not None and not bench.empty and "收盘" in bench.columns:
            bdf = bench.sort_values("日期")
            bench_dates = list(pd.to_datetime(bdf["日期"]).dt.date)
            bench_closes = list(pd.to_numeric(bdf["收盘"], errors="coerce"))
    except Exception:
        pass

    def _bench_close(target_date):
        if not bench_dates:
            return None
        pos = bisect.bisect_right(bench_dates, target_date) - 1
        if pos < 0:
            return None
        val = bench_closes[pos]
        return float(val) if pd.notna(val) else None

    overall = _new_stat_agg()
    by_action = {k: _new_stat_agg() for k in ("买", "卖")}
    by_conf = {b: _new_stat_agg() for b in _CONF_BUCKETS}
    by_regime = {}
    by_version = {}
    by_consensus = {k: _new_stat_agg() for k in ("一致", "不一致")}

    def _accum(agg, h, ret, hit, excess, mae, mfe):
        a = agg[h]
        a["total"] += 1
        if hit:
            a["hit"] += 1
        a["ret_sum"] += ret
        if excess is not None:
            a["ex_sum"] += excess
            a["ex_n"] += 1
        if mae is not None and mfe is not None:
            a["mae_sum"] += mae
            a["mfe_sum"] += mfe
            a["exc_n"] += 1

    today = dt.date.today()
    start = (today - dt.timedelta(days=400)).strftime("%Y%m%d")
    end = today.strftime("%Y%m%d")
    for code, recs in by_code.items():
        try:
            daily = get_kline(code, "daily", start, end)
        except Exception:
            continue
        if daily is None or daily.empty:
            continue
        try:
            daily = daily.sort_values("日期").reset_index(drop=True)
            dates = list(pd.to_datetime(daily["日期"]).dt.date)
            closes = list(pd.to_numeric(daily["收盘"], errors="coerce"))
            highs = (
                list(pd.to_numeric(daily["最高"], errors="coerce"))
                if "最高" in daily.columns else []
            )
            lows = (
                list(pd.to_numeric(daily["最低"], errors="coerce"))
                if "最低" in daily.columns else []
            )
        except Exception:
            continue
        for r in recs:
            dstr = str(r.get("date") or r.get("datetime") or "")[:10]
            try:
                rec_date = dt.datetime.strptime(dstr, "%Y-%m-%d").date()
            except Exception:
                continue
            idx = bisect.bisect_right(dates, rec_date) - 1
            if idx < 0:
                continue
            try:
                base_price = float(r.get("price") or closes[idx])
            except Exception:
                continue
            if not base_price or base_price <= 0:
                continue
            action = r.get("action")
            conf_key = _conf_bucket(r.get("confidence"))
            regime_key = str(r.get("regime") or "").strip()
            consensus = str(r.get("consensus") or "").strip()
            cons_key = None
            if consensus in ("买", "卖"):
                cons_key = "一致" if consensus == action else "不一致"
            ver = str(r.get("prompt_version") or "旧版").strip() or "旧版"
            model_v = str(r.get("model") or "").strip()
            ts_v = r.get("two_stage")
            ts_txt = "两阶段" if ts_v is True else ("单阶段" if ts_v is False else "")
            ver_parts = [ver]
            if model_v:
                ver_parts.append(model_v)
            if ts_txt:
                ver_parts.append(ts_txt)
            ver_key = "/".join(ver_parts)
            b_base = _bench_close(rec_date)
            for h in _HIT_HORIZONS:
                tgt = idx + h
                if tgt >= len(dates):
                    continue
                fut = closes[tgt]
                if fut is None or pd.isna(fut):
                    continue
                ret = (float(fut) / base_price - 1) * 100
                hit = (ret > 0) if action == "买" else (ret < 0)
                excess = None
                if b_base:
                    b_fut = _bench_close(dates[tgt])
                    if b_fut:
                        bench_ret = (b_fut / b_base - 1) * 100
                        excess = (ret - bench_ret) if action == "买" else (bench_ret - ret)
                mae = mfe = None
                if highs and lows and len(highs) > tgt:
                    try:
                        win_h = [
                            float(x) for x in highs[idx + 1: tgt + 1]
                            if pd.notna(x)
                        ]
                        win_l = [
                            float(x) for x in lows[idx + 1: tgt + 1]
                            if pd.notna(x)
                        ]
                        if win_h and win_l:
                            if action == "买":
                                mae = (min(win_l) / base_price - 1) * 100
                                mfe = (max(win_h) / base_price - 1) * 100
                            else:
                                mae = -(max(win_h) / base_price - 1) * 100
                                mfe = -(min(win_l) / base_price - 1) * 100
                    except Exception:
                        mae = mfe = None
                _accum(overall, h, ret, hit, excess, mae, mfe)
                _accum(by_action[action], h, ret, hit, excess, mae, mfe)
                if conf_key:
                    _accum(by_conf[conf_key], h, ret, hit, excess, mae, mfe)
                if regime_key:
                    if regime_key not in by_regime:
                        by_regime[regime_key] = _new_stat_agg()
                    _accum(by_regime[regime_key], h, ret, hit, excess, mae, mfe)
                if cons_key:
                    _accum(by_consensus[cons_key], h, ret, hit, excess, mae, mfe)
                if ver_key:
                    if ver_key not in by_version:
                        by_version[ver_key] = _new_stat_agg()
                    _accum(by_version[ver_key], h, ret, hit, excess, mae, mfe)

    overall_out = _finalize_stat_agg(overall)
    if not overall_out:
        return None
    return {
        "records": sum(len(v) for v in by_code.values()),
        "horizons": overall_out,
        "by_action": {k: _finalize_stat_agg(v) for k, v in by_action.items()},
        "by_confidence": {k: _finalize_stat_agg(v) for k, v in by_conf.items()},
        "by_regime": {k: _finalize_stat_agg(v) for k, v in by_regime.items()},
        "by_version": {k: _finalize_stat_agg(v) for k, v in by_version.items()},
        "by_consensus": {k: _finalize_stat_agg(v) for k, v in by_consensus.items()},
    }


_CRITICAL_FLASH_KEYWORDS = (
    "重大", "突发", "紧急", "立案", "处罚", "停牌", "复牌", "重组", "并购",
    "业绩预告", "预增", "预亏", "回购", "减持", "增持", "制裁", "关税",
    "战争", "冲突", "袭击", "降息", "降准", "加息", "退市", "风险提示",
)
_AI_EVENT_CHECK_INTERVAL = 60
_AI_EVENT_COOLDOWN = 600


def _detect_advice_event(codes: list[str]) -> bool:
    """检测自选股的「新」重大公告或关键快讯；首次运行只建基线不触发。"""
    try:
        now = time.time()
        last_check = float(st.session_state.get("ai_event_check_ts", 0) or 0)
        if now - last_check < _AI_EVENT_CHECK_INTERVAL:
            return False
        st.session_state["ai_event_check_ts"] = now
        seen_raw = st.session_state.get("ai_event_seen")
        first_run = seen_raw is None
        seen = seen_raw if isinstance(seen_raw, set) else set()
        new_event = False
        try:
            flashes = news_context.get_global_flashes(limit=10, hours=12)
        except Exception:
            flashes = []
        for f in flashes or []:
            key = "F|" + str(f.get("time", "")) + "|" + str(f.get("title", ""))[:30]
            if key in seen:
                continue
            seen.add(key)
            if not first_run:
                txt = str(f.get("title", "")) + " " + str(f.get("summary", ""))
                if any(k in txt for k in _CRITICAL_FLASH_KEYWORDS):
                    new_event = True
        try:
            for code in codes:
                for a in news_context.get_announcements(code, days=1, limit=8):
                    key = (
                        "A|" + str(code) + "|" + str(a.get("date", ""))
                        + "|" + str(a.get("title", ""))[:30]
                    )
                    if key in seen:
                        continue
                    seen.add(key)
                    if not first_run:
                        new_event = True
        except Exception:
            pass
        st.session_state["ai_event_seen"] = seen
        return new_event
    except Exception:
        return False


def _maybe_request_ai_advice(watch_snapshot: dict, idx_snapshot: dict) -> None:
    """仅交易时段 + 开启模拟交易 + 勾选AI建议 且到间隔时，后台请求 AI 建议。"""
    if not is_trading_time():
        return
    if _in_noisy_trade_window():
        return  # 避开开盘前5分钟与尾盘噪声窗口
    if not st.session_state.get("sim_running"):
        return
    if AI_STRATEGY_NAME not in selected_strategies():
        return
    codes = list(st.session_state.get("watchlist", []))
    if not codes:
        return
    api_key = (
        st.session_state.get("deepseek_api_key")
        or _get_stored_deepseek_key()[0]
    )
    api_key = str(api_key or "").strip()
    if not api_key:
        return
    interval, _ = _ai_settings()
    lock = strategy_ai.AI_SIGNALS_FILE.with_suffix(".lock")
    try:
        if lock.exists():
            if time.time() - lock.stat().st_mtime < 360:
                return  # 正在请求中
            lock.unlink()  # 过期锁
    except Exception:
        pass
    signals = _read_ai_signals()
    try:
        retry_after = float(signals.get("retry_after_ts") or 0)
    except Exception:
        retry_after = 0.0
    if retry_after and time.time() < retry_after:
        return
    try:
        last_ts = float(signals.get("generated_ts") or 0)
    except Exception:
        last_ts = 0.0
    now_ts = time.time()
    interval_due = (not last_ts) or ((now_ts - last_ts) >= interval * 60)
    event_due = False
    if not interval_due and _ai_use_news():
        try:
            if _detect_advice_event(codes):
                last_event = float(st.session_state.get("ai_event_last_ts", 0) or 0)
                if now_ts - last_event >= _AI_EVENT_COOLDOWN:
                    st.session_state["ai_event_last_ts"] = now_ts
                    event_due = True
        except Exception:
            event_due = False
    if not interval_due and not event_due:
        return
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx
        ctx = get_script_run_ctx()
    except Exception:
        ctx = None
    _start_ai_advice_job(codes, idx_snapshot or {}, ctx, api_key=api_key)


@st.cache_data(ttl=60, show_spinner=False)
def _stock_extra_preview(code: str, name: str = "") -> list[str]:
    """AI分析页「分析素材预览」：第8项新增的结构/排名/席位/事件数据。"""
    lines = []

    def _f(v, d=2, suf=""):
        return f"{float(v):.{d}f}{suf}" if v is not None else "--"

    def _fp(v, d=2):
        return f"{float(v):+.{d}f}%" if v is not None else "--"

    daily = None
    try:
        today = dt.date.today()
        start = (today - dt.timedelta(days=200)).strftime("%Y%m%d")
        end = today.strftime("%Y%m%d")
        daily = get_kline(code, "daily", start, end)
    except Exception:
        daily = pd.DataFrame()
    if daily is not None and not daily.empty:
        try:
            daily = daily.sort_values("日期").reset_index(drop=True)
            close = pd.to_numeric(daily["收盘"], errors="coerce")
            last_close = to_float(close.iloc[-1])

            def last_ma(n):
                return float(close.rolling(n).mean().iloc[-1]) if len(close) >= n else None

            # 周线趋势
            try:
                wk = _resample(daily, "W-FRI")
                wclose = pd.to_numeric(wk["收盘"], errors="coerce")
                if len(wclose) >= 10:
                    wlast = to_float(wclose.iloc[-1])
                    wma5 = to_float(wclose.rolling(5).mean().iloc[-1])
                    wma10 = to_float(wclose.rolling(10).mean().iloc[-1])
                    wbase = to_float(wclose.iloc[-5]) if len(wclose) > 4 else None
                    wchg4 = (
                        (wlast / wbase - 1) * 100 if (wlast is not None and wbase) else None
                    )
                    if None not in (wlast, wma5, wma10):
                        if wlast >= wma5 >= wma10:
                            wtrend = "周线多头(站上5/10周均线，5周>10周)"
                        elif wlast >= wma5 and wma5 < wma10:
                            wtrend = "周线偏强(站上5周均线，5周≤10周)"
                        elif wlast < wma5 <= wma10:
                            wtrend = "周线空头(跌破5/10周均线，5周<10周)"
                        elif wlast < wma5 and wma5 > wma10:
                            wtrend = "周线偏弱(跌破5周均线，5周>10周)"
                        else:
                            wtrend = "周线震荡"
                        lines.append(
                            f"- **周线趋势**：{wtrend}；近4周 {_fp(wchg4)}"
                            f"（周收盘 {_f(wlast)}，5周均 {_f(wma5)}，10周均 {_f(wma10)}）"
                        )
            except Exception:
                pass

            # 关键价位 / ATR / 缺口 / 支撑压力
            try:
                highs_s = pd.to_numeric(daily["最高"], errors="coerce")
                lows_s = pd.to_numeric(daily["最低"], errors="coerce")
                prev_c = close.shift(1)
                tr = pd.concat(
                    [
                        (highs_s - lows_s),
                        (highs_s - prev_c).abs(),
                        (lows_s - prev_c).abs(),
                    ],
                    axis=1,
                ).max(axis=1)
                atr14 = to_float(tr.rolling(14).mean().iloc[-1]) if len(tr) >= 14 else None
                atr_pct = (atr14 / last_close * 100) if (atr14 and last_close) else None
                prev_days = daily.iloc[:-1] if len(daily) > 1 else daily
                p20 = prev_days.tail(20)
                p60 = prev_days.tail(60)
                ph20 = to_float(pd.to_numeric(p20["最高"], errors="coerce").max())
                pl20 = to_float(pd.to_numeric(p20["最低"], errors="coerce").min())
                ph60 = to_float(pd.to_numeric(p60["最高"], errors="coerce").max())
                pl60 = to_float(pd.to_numeric(p60["最低"], errors="coerce").min())
                last_high = to_float(highs_s.iloc[-1])
                last_low = to_float(lows_s.iloc[-1])

                unfilled = []
                start_i = max(1, len(daily) - 20)
                for gi in range(start_i, len(daily)):
                    ph_v = highs_s.iloc[gi - 1]
                    pl_v = lows_s.iloc[gi - 1]
                    h_v = highs_s.iloc[gi]
                    l_v = lows_s.iloc[gi]
                    if any(pd.isna(x) for x in (ph_v, pl_v, h_v, l_v)):
                        continue
                    gdate = pd.to_datetime(daily["日期"].iloc[gi]).strftime("%m-%d")
                    later = daily.iloc[gi + 1:]
                    if l_v > ph_v:
                        filled = (
                            not later.empty
                            and bool(
                                (pd.to_numeric(later["最低"], errors="coerce") <= ph_v).any()
                            )
                        )
                        if not filled:
                            unfilled.append((gdate, "向上", float(ph_v), float(l_v)))
                    elif h_v < pl_v:
                        filled = (
                            not later.empty
                            and bool(
                                (pd.to_numeric(later["最高"], errors="coerce") >= pl_v).any()
                            )
                        )
                        if not filled:
                            unfilled.append((gdate, "向下", float(h_v), float(pl_v)))
                gap_txt = "；".join(
                    f"{gd} {gt}缺口 {_f(gl)}~{_f(gh)}" for gd, gt, gl, gh in unfilled[-2:]
                ) or "近20日无未回补缺口"
                lines.append(
                    f"- **关键价位**：前20日高/低 {_f(ph20)}/{_f(pl20)}，"
                    f"前60日高/低 {_f(ph60)}/{_f(pl60)}；今日高/低 {_f(last_high)}/{_f(last_low)}；"
                    f"ATR(14) {_f(atr14)}（{_f(atr_pct, 1, '%')}）；缺口：{gap_txt}"
                )
                if last_close is not None:
                    sup_cands = [
                        v for v in (pl20, pl60, last_ma(20), last_ma(60))
                        if v is not None and v < last_close
                    ]
                    res_cands = [
                        v for v in (ph20, ph60, last_ma(20), last_ma(60))
                        if v is not None and v > last_close
                    ]
                    sup_txt = "、".join(
                        _f(v) for v in sorted(sup_cands, reverse=True)[:3]
                    ) or "--"
                    res_txt = "、".join(_f(v) for v in sorted(res_cands)[:3]) or "--"
                    lines.append(f"- **关键支撑/压力**：支撑 {sup_txt}；压力 {res_txt}")
            except Exception:
                pass
        except Exception:
            pass
    else:
        lines.append("- **日K数据**：缺失，无法计算周线/关键价位")

    # 概念板块
    concepts = []
    try:
        concepts = news_context.get_stock_concepts(code)
        lines.append(
            "- **概念板块**：" + ("、".join(concepts) if concepts else "暂无/缓存准备中")
        )
    except Exception:
        lines.append("- **概念板块**：暂无")

    # 行业/概念内相对排名（今日涨跌幅）
    try:
        spot = get_a_spot()
        if (
            spot is not None
            and not spot.empty
            and "代码" in spot.columns
            and "涨跌幅" in spot.columns
        ):
            sp2 = spot[["代码", "涨跌幅"]].copy()
            sp2["代码"] = sp2["代码"].astype(str).str.zfill(6)
            sp2["涨跌幅"] = pd.to_numeric(sp2["涨跌幅"], errors="coerce")
            row = sp2[sp2["代码"] == str(code).strip().zfill(6)]
            my_pct = (
                float(row["涨跌幅"].iloc[0])
                if (not row.empty and pd.notna(row["涨跌幅"].iloc[0])) else None
            )
            if my_pct is not None:
                ind_name = news_context.get_stock_industry(code, name)
                peers = news_context.get_industry_peers(ind_name)
                if peers:
                    pdf = sp2[sp2["代码"].isin(set(peers))].dropna(subset=["涨跌幅"])
                    if len(pdf) >= 5:
                        rank = int((pdf["涨跌幅"] > my_pct).sum()) + 1
                        better = (1 - (rank - 1) / len(pdf)) * 100
                        lines.append(
                            f"- **行业排名**：今日涨跌幅在[{ind_name}] {len(pdf)}只中"
                            f"排名 {rank}（优于 {better:.0f}% 同行）"
                        )
                shown = 0
                for cname in concepts[:5]:
                    if shown >= 2:
                        break
                    cpeers = news_context.get_concept_peers(cname)
                    if not cpeers:
                        continue
                    pdf = sp2[sp2["代码"].isin(set(cpeers))].dropna(subset=["涨跌幅"])
                    if len(pdf) < 5:
                        continue
                    rank = int((pdf["涨跌幅"] > my_pct).sum()) + 1
                    better = (1 - (rank - 1) / len(pdf)) * 100
                    lines.append(
                        f"- **概念排名**：[{cname}] 今日涨跌幅排名 {rank}/{len(pdf)}"
                        f"（优于 {better:.0f}%）"
                    )
                    shown += 1
    except Exception:
        pass

    # 龙虎榜/机构席位
    try:
        lhb_txt = news_context.build_lhb_text(code, name).replace("\n", " ")
        lines.append("- **龙虎榜/机构席位**：" + lhb_txt)
    except Exception:
        lines.append("- **龙虎榜/机构席位**：获取失败")

    # 业绩预告/股东户数/解禁
    try:
        extras_txt = news_context.build_extras_text(code, name).replace("\n", " ")
        lines.append("- **业绩预告/股东户数/解禁**：" + extras_txt)
    except Exception:
        lines.append("- **业绩预告/股东户数/解禁**：获取失败")

    # 行业/概念 5/20日强度与相对超额
    s5 = s20 = None
    try:
        if daily is not None and not daily.empty:
            cl = pd.to_numeric(
                daily.sort_values("日期")["收盘"], errors="coerce"
            ).dropna().reset_index(drop=True)
            if len(cl) > 5 and cl.iloc[-6]:
                s5 = float((cl.iloc[-1] / cl.iloc[-6] - 1) * 100)
            if len(cl) > 20 and cl.iloc[-21]:
                s20 = float((cl.iloc[-1] / cl.iloc[-21] - 1) * 100)
    except Exception:
        s5 = s20 = None
    try:
        ind_name = news_context.get_stock_industry(code, name)
        ind_st = _industry_strength_stats(ind_name)
        parts = []
        if ind_st.get("chg5") is not None:
            parts.append(f"近5日 {_fp(ind_st['chg5'])}")
        if ind_st.get("chg20") is not None:
            parts.append(f"近20日 {_fp(ind_st['chg20'])}")
        if ind_st.get("up_days") is not None:
            parts.append(f"连续上涨 {ind_st['up_days']} 天")
        if ind_st.get("net_inflow_streak"):
            parts.append(f"资金连续净流入 {ind_st['net_inflow_streak']} 天")
        if s5 is not None and ind_st.get("chg5") is not None:
            parts.append(f"个股近5日超额 {s5 - ind_st['chg5']:+.1f}%")
        if s20 is not None and ind_st.get("chg20") is not None:
            parts.append(f"个股近20日超额 {s20 - ind_st['chg20']:+.1f}%")
        if parts:
            lines.append(f"- **行业强度**：[{ind_name}] " + "，".join(parts))
    except Exception:
        pass
    try:
        shown_c = 0
        for cname in concepts[:6]:
            if shown_c >= 2:
                break
            ths_c = _concept_to_ths(cname)
            if not ths_c:
                continue
            cst = _ths_index_stats("concept", ths_c)
            c5, c20 = cst.get("chg5"), cst.get("chg20")
            if c5 is None and c20 is None:
                continue
            parts = [f"近5日 {_fp(c5)}", f"近20日 {_fp(c20)}"]
            if cst.get("up_days") is not None:
                parts.append(f"连续上涨 {cst['up_days']} 天")
            if s5 is not None and c5 is not None:
                parts.append(f"个股近5日超额 {s5 - c5:+.1f}%")
            if s20 is not None and c20 is not None:
                parts.append(f"个股近20日超额 {s20 - c20:+.1f}%")
            lines.append(f"- **概念强度**：[{cname}] " + "，".join(parts))
            shown_c += 1
    except Exception:
        pass

    # 规则化公告风险扫描（与 AI 分析/建议实际使用口径一致）
    try:
        if news_context.notice_cache_ready():
            ann_risks = news_context.scan_announcement_risks(code, days=7)
            if ann_risks:
                scan_parts = []
                for ar in ann_risks[:5]:
                    fl = str(ar.get("flag") or "")
                    dt_s = str(ar.get("date") or "")
                    title_s = str(ar.get("title") or "")[:40]
                    scan_parts.append(f"{fl}（{dt_s} {title_s}）")
                lines.append("- **公告风险扫描**：" + "；".join(scan_parts))
            else:
                lines.append("- **公告风险扫描**：近7日已缓存公告未命中风险关键词")
        else:
            lines.append("- **公告风险扫描**：当日公告缓存准备中（后台抓取）")
            try:
                news_context.ensure_notice_cache_async()
            except Exception:
                pass
    except Exception:
        lines.append("- **公告风险扫描**：获取失败")
    return lines


def _render_ai_usage_stats() -> None:
    """AI分析页：今日 DeepSeek 调用次数 / token 用量 / 预估费用 / 平均耗时。"""
    try:
        summary = _ai_usage_summary()
    except Exception:
        return
    cfg = _ai_sampling_config()
    with st.container(border=True):
        st.subheader("DeepSeek 调用与成本统计（今日）")
        cols = st.columns(4)
        limit = int(cfg.get("daily_call_limit") or 0)
        cols[0].metric(
            "调用次数",
            f"{summary['calls']}" + (f" / {limit}" if limit > 0 else " / 不限"),
        )
        cols[1].metric("输入 tokens", f"{summary['prompt_tokens']:,}")
        cols[2].metric("输出 tokens", f"{summary['completion_tokens']:,}")
        budget = float(cfg.get("daily_budget") or 0)
        cost = float(summary["cost_cny"])
        cols[3].metric(
            "预估费用",
            f"¥{cost:.2f}" + (f" / ¥{budget:.2f}" if budget > 0 else ""),
        )
        avg = summary.get("avg_elapsed")
        avg_txt = f"{avg:.1f}s" if avg is not None else "--"
        st.caption(
            f"平均耗时：{avg_txt}　·　"
            f"单价：输入 ¥{cfg['price_input_per_m']:.2f}/百万 tokens，"
            f"输出 ¥{cfg['price_output_per_m']:.2f}/百万 tokens　·　"
            f"Temperature：手动 {cfg['manual_temperature']:.2f} / "
            f"AI建议 {cfg['advice_temperature']:.2f}　·　"
            f"二次采样一致性：{'开启' if cfg['consistency_check'] else '关闭'}"
        )
        recent = summary.get("recent") or []
        if recent:
            with st.expander(f"最近调用记录（{len(recent)} 条）", expanded=False):
                rows = []
                for r in reversed(recent):
                    rows.append({
                        "时间": r.get("datetime") or "",
                        "用途": r.get("purpose") or "",
                        "模型": r.get("model") or "",
                        "输入tokens": r.get("prompt_tokens"),
                        "输出tokens": r.get("completion_tokens"),
                        "预估费用¥": f"{float(r.get('cost_cny') or 0):.4f}",
                        "耗时s": r.get("elapsed"),
                        "temperature": r.get("temperature"),
                    })
                st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")


def _render_data_source_health() -> None:
    """数据源健康看板：累计成功/失败/超时与失败率。"""
    try:
        stats = news_context.get_source_stats()
    except Exception:
        stats = {}
    with st.expander("📊 数据源健康状态（累计成功/失败/超时）", expanded=False):
        if not stats:
            st.caption("暂无数据源调用记录")
            return
        rows = []
        bad_sources = []
        for src, s in sorted(stats.items()):
            ok = int(s.get("ok", 0) or 0)
            fail = int(s.get("fail", 0) or 0)
            to = int(s.get("timeout", 0) or 0)
            total = ok + fail + to
            rate = (fail + to) / total * 100 if total else 0.0
            rows.append({
                "数据源": src,
                "成功": ok,
                "失败": fail,
                "超时": to,
                "失败率": f"{rate:.0f}%",
                "最近错误": str(s.get("last_error") or "")[:60],
            })
            if total >= 3 and rate >= 50:
                bad_sources.append(src)
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        if bad_sources:
            st.warning(
                "以下数据源失败率较高（≥50%），相关分析结果可能已降级："
                + "、".join(bad_sources)
            )


def _render_latest_ai_advice(name_map: dict) -> None:
    """展示最近一次 AI建议的结构化字段表格。"""
    try:
        signals = _read_ai_signals()
    except Exception:
        signals = {}
    advice = signals.get("advice") if isinstance(signals, dict) else None
    source_note = ""
    # ai_signals.json 缺失/为空时，尝试从历史记录恢复最近一次有效建议
    if not isinstance(advice, dict) or not advice:
        try:
            hist = _load_advice_history()
        except Exception:
            hist = []
        if hist:
            latest_dt = str(
                hist[-1].get("datetime") or hist[-1].get("date") or ""
            )
            if latest_dt:
                rebuilt = {}
                for rec in reversed(hist):
                    rdt = str(rec.get("datetime") or rec.get("date") or "")
                    if rdt != latest_dt:
                        break
                    code = str(rec.get("code") or "")
                    if not code:
                        continue
                    rebuilt[code] = {
                        "action": rec.get("action"),
                        "confidence": rec.get("confidence"),
                        "horizon": rec.get("horizon"),
                        "support": rec.get("support"),
                        "resistance": rec.get("resistance"),
                        "stop_loss": rec.get("stop_loss"),
                        "risk_flags": rec.get("risk_flags") or [],
                        "rule_risk_flags": rec.get("rule_risk_flags") or [],
                        "evidence": rec.get("evidence") or [],
                        "reason": rec.get("reason") or "",
                    }
                if rebuilt:
                    advice = rebuilt
                    source_note = (
                        f"（ai_signals.json 缺失/为空，已从历史记录恢复 {latest_dt} 的建议）"
                    )
                    if not signals:
                        signals = {"generated_at": latest_dt}
    if not isinstance(advice, dict) or not advice:
        with st.container(border=True):
            st.subheader("最近一次 AI建议")
            err = (
                signals.get("last_error") or signals.get("error")
                if isinstance(signals, dict) else ""
            )
            if err:
                st.warning(f"最近一次 AI建议生成失败：{err}")
                if signals.get("last_error_at"):
                    st.caption(f"失败时间：{signals.get('last_error_at')}")
            else:
                st.info(
                    "暂无 AI建议记录：AI建议仅在交易时段、开启模拟交易并勾选"
                    "「AI建议」策略时按间隔/事件触发；当前尚未生成或 ai_signals.json 不存在。"
                )
        return

    def _fmt_price(v):
        try:
            return f"{float(v):.2f}"
        except Exception:
            return "--"

    def _esc_cell(v) -> str:
        return html.escape(str(v)).replace("\n", "<br>")

    body_rows = []
    for code, item in advice.items():
        if not isinstance(item, dict):
            continue
        conf = item.get("confidence")
        try:
            conf_txt = f"{float(conf):.2f}"
        except Exception:
            conf_txt = "--"
        model_flags = []
        rule_flags = []
        for _rf_src in (item.get("risk_flags"),):
            if isinstance(_rf_src, list):
                for _x in _rf_src:
                    if str(_x).strip() and str(_x) not in model_flags:
                        model_flags.append(str(_x))
            elif _rf_src:
                if str(_rf_src) not in model_flags:
                    model_flags.append(str(_rf_src))
        for _rf_src in (item.get("rule_risk_flags"),):
            if isinstance(_rf_src, list):
                for _x in _rf_src:
                    if str(_x).strip() and str(_x) not in rule_flags:
                        rule_flags.append(str(_x))
            elif _rf_src:
                if str(_rf_src) not in rule_flags:
                    rule_flags.append(str(_rf_src))
        rf_parts = []
        if rule_flags:
            rf_parts.append(
                "<span style='display:inline-block;background:#fee2e2;"
                "color:#b91c1c;border:1px solid #fecaca;border-radius:4px;"
                "padding:1px 6px;margin-bottom:4px;font-weight:600;"
                "font-size:0.8rem'>规则：" + _esc_cell("、".join(rule_flags)) + "</span>"
            )
        if model_flags:
            rf_parts.append(
                "<span style='display:inline-block;background:#fff7ed;"
                "color:#c2410c;border:1px solid #fed7aa;border-radius:4px;"
                "padding:1px 6px;margin-bottom:4px;font-size:0.8rem'>AI："
                + _esc_cell("、".join(model_flags)) + "</span>"
            )
        rf_html = "<br>".join(rf_parts) if rf_parts else "--"
        ev = item.get("evidence")
        if isinstance(ev, list):
            ev_txt = "；".join(str(x) for x in ev) or "--"
        else:
            ev_txt = str(ev or "--")
        action = str(item.get("action") or "--")
        action_color = (
            UP_COLOR if action == "买"
            else DOWN_COLOR if action == "卖" else "#6b7280"
        )
        name = name_map.get(str(code)) or name_map.get(code) or ""
        price_html = (
            f"支撑 {_fmt_price(item.get('support'))}<br>"
            f"压力 {_fmt_price(item.get('resistance'))}<br>"
            f"止损/失效 {_fmt_price(item.get('stop_loss'))}"
        )
        body_rows.append(
            "<tr>"
            f"<td><div style='font-weight:600'>{_esc_cell(code)}</div>"
            f"<div style='color:#6b7280;font-size:0.8rem'>{_esc_cell(name)}</div></td>"
            f"<td style='text-align:center;color:{action_color};font-weight:600'>"
            f"{_esc_cell(action)}</td>"
            f"<td style='text-align:center'>{_esc_cell(conf_txt)}</td>"
            f"<td style='text-align:center'>{_esc_cell(item.get('horizon') or '--')}</td>"
            f"<td>{price_html}</td>"
            f"<td>{rf_html}</td>"
            f"<td>{_esc_cell(ev_txt)}</td>"
            f"<td>{_esc_cell(str(item.get('reason') or '--'))}</td>"
            "</tr>"
        )
    if not body_rows:
        with st.container(border=True):
            st.subheader("最近一次 AI建议")
            st.warning("最近一次 AI建议内容为空或格式无法解析，暂无有效建议数据。")
            if isinstance(signals, dict) and signals.get("error"):
                st.caption(f"错误信息：{signals.get('error')}")
        return

    table_html = (
        "<style>"
        ".ai-advice-wrap{width:100%;}"
        ".ai-advice-table{width:100%;border-collapse:collapse;table-layout:fixed;"
        "font-size:0.86rem;line-height:1.5;}"
        ".ai-advice-table th,.ai-advice-table td{border:1px solid #e5e7eb;"
        "padding:6px 8px;vertical-align:top;text-align:left;"
        "white-space:normal;word-break:break-word;overflow-wrap:anywhere;}"
        ".ai-advice-table th{background:#f3f4f6;color:#374151;font-weight:600;}"
        "</style>"
        "<div class='ai-advice-wrap'>"
        "<table class='ai-advice-table'>"
        "<colgroup>"
        "<col style='width:11%'><col style='width:6%'><col style='width:7%'>"
        "<col style='width:6%'><col style='width:14%'><col style='width:13%'>"
        "<col style='width:22%'><col style='width:21%'>"
        "</colgroup>"
        "<thead><tr>"
        "<th>股票</th><th>方向</th><th>置信度</th><th>周期</th>"
        "<th>关键价位</th><th>风险标记</th><th>依据</th><th>理由</th>"
        "</tr></thead><tbody>"
        + "".join(body_rows)
        + "</tbody></table></div>"
    )

    with st.container(border=True):
        st.subheader("最近一次 AI建议")
        cap = f"生成时间：{signals.get('generated_at') or '--'}"
        meta = []
        if signals.get("prompt_version"):
            meta.append(f"Prompt {signals.get('prompt_version')}")
        if signals.get("model"):
            meta.append(f"模型 {signals.get('model')}")
        if signals.get("two_stage") is not None:
            meta.append("两阶段风控审校" if signals.get("two_stage") else "单阶段")
        if signals.get("consistency_check") is not None:
            meta.append(
                "二次采样一致性"
                if signals.get("consistency_check") else "未做一致性采样"
            )
        timing_sig = signals.get("timing") or {}
        if timing_sig:
            tparts = []
            if timing_sig.get("generate") is not None:
                tparts.append(f"生成 {timing_sig['generate']}s")
            if timing_sig.get("consistency") is not None:
                tparts.append(f"一致性 {timing_sig['consistency']}s")
            if timing_sig.get("review") is not None:
                tparts.append(f"风控复核 {timing_sig['review']}s")
            if timing_sig.get("total") is not None:
                tparts.append(f"总 {timing_sig['total']}s")
            if tparts:
                meta.append("耗时：" + " / ".join(tparts))
        if meta:
            cap += " · " + " · ".join(meta)
        if source_note:
            cap += " " + source_note
        if signals.get("last_error"):
            cap += f" · 上次生成失败：{signals.get('last_error')}"
        elif signals.get("error"):
            cap += f" · 提示：{signals.get('error')}"
        st.caption(cap)
        st.markdown(table_html, unsafe_allow_html=True)
        st.caption(
            "风险标记：红色「规则」=公告/ST 规则扫描标签（执行端硬约束依据）；"
            "橙色「AI」=模型识别的风险标签。"
        )
        refs = signals.get("references") or []
        if refs:
            st.caption(f"参考资讯 {len(refs)} 条")


def _render_risk_events(name_map: dict) -> None:
    """展示最近的 AI 风控触发记录（止损/止盈/到期）。"""
    events = _load_risk_events()
    with st.expander("🛡️ AI风控触发记录（自动止损/止盈/到期）", expanded=False):
        if not events:
            st.caption(
                "暂无触发记录（AI建议持仓触发止损/止盈/到期后会记录在此）。"
            )
            return
        kind_labels = {
            "stop_loss": "止损/失效",
            "take_profit": "压力位止盈",
            "time_stop": "到期时间止损",
        }

        def _fnum(v, d=2):
            try:
                return f"{float(v):.{d}f}"
            except Exception:
                return "--"

        stats = _compute_risk_event_stats()
        if stats:
            parts = []
            for k, v in stats.get("by_kind", {}).items():
                parts.append(
                    f"{kind_labels.get(k, k)} 触发{v['total']}/成交{v['filled']}"
                )
            st.caption(
                f"累计触发 {stats['total']} 次，成交 {stats['filled']} 次"
                + ("；" + "；".join(parts) if parts else "")
            )
            if stats.get("avg_fill_dev_pct") is not None:
                st.caption(
                    f"成交价相对触发价：平均 {stats['avg_fill_dev_pct']:+.2f}%，"
                    f"最差 {stats.get('worst_fill_dev_pct', 0):+.2f}%"
                    "（负值表示滑点/跳空不利成交）"
                )
        rows_html = []
        for e in reversed(events[-30:]):
            kind = kind_labels.get(
                str(e.get("guard_kind")), str(e.get("guard_kind") or "--")
            )
            filled_now = e.get("status") == "filled"
            price_txt = _fnum(
                e.get("fill_price") if filled_now else e.get("trigger_price")
            )
            qty_val = e.get("fill_qty") if filled_now else e.get("signal_qty")
            if filled_now:
                status_html = (
                    f"<span style='color:{UP_COLOR};font-weight:600'>成交</span>"
                )
                rp = e.get("realized_pnl")
                try:
                    if rp is not None:
                        rp_f = float(rp)
                        rp_color = (
                            UP_COLOR if rp_f > 0
                            else DOWN_COLOR if rp_f < 0 else "#374151"
                        )
                        status_html += (
                            f"<br><span style='color:{rp_color};font-weight:600'>"
                            f"盈亏 {rp_f:+,.2f}</span>"
                        )
                except Exception:
                    pass
            else:
                status_html = (
                    f"<span style='color:#9ca3af'>未成交："
                    f"{html.escape(str(e.get('skip_reason') or '--'))}</span>"
                )
            code_e = str(e.get("code") or "")
            stock_txt = (
                f"{code_e} {e.get('stock') or name_map.get(code_e, '')}".strip()
            )
            rows_html.append(
                "<tr>"
                f"<td>{html.escape(str(e.get('datetime') or e.get('date') or '--'))}</td>"
                f"<td>{html.escape(stock_txt)}</td>"
                f"<td>{html.escape(kind)}</td>"
                f"<td>{html.escape(str(e.get('guard_reason') or ''))}</td>"
                f"<td style='text-align:center'>{price_txt}</td>"
                f"<td style='text-align:center'>{qty_val if qty_val is not None else '--'}</td>"
                f"<td>{status_html}</td>"
                "</tr>"
            )
        table_html = (
            "<style>"
            ".ai-risk-table{width:100%;border-collapse:collapse;table-layout:fixed;"
            "font-size:0.84rem;line-height:1.5;}"
            ".ai-risk-table th,.ai-risk-table td{border:1px solid #e5e7eb;"
            "padding:6px 8px;vertical-align:top;text-align:left;"
            "white-space:normal;word-break:break-word;overflow-wrap:anywhere;}"
            ".ai-risk-table th{background:#f3f4f6;color:#374151;font-weight:600;}"
            "</style>"
            "<table class='ai-risk-table'>"
            "<colgroup><col style='width:14%'><col style='width:13%'>"
            "<col style='width:9%'><col style='width:30%'>"
            "<col style='width:8%'><col style='width:8%'>"
            "<col style='width:18%'></colgroup>"
            "<thead><tr><th>时间</th><th>股票</th><th>类型</th><th>触发原因</th>"
            "<th>价格</th><th>股数</th><th>结果</th></tr></thead><tbody>"
            + "".join(rows_html)
            + "</tbody></table>"
        )
        st.markdown(table_html, unsafe_allow_html=True)


def _wilson_ci(hits: int, n: int, z: float = 1.96):
    if n <= 0:
        return (None, None)
    p = hits / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * ((p * (1 - p) + z * z / (4 * n)) / n) ** 0.5 / denom
    return (max(0.0, center - half) * 100, min(1.0, center + half) * 100)


_CONF_BUCKET_EDGES = {
    "0.6-0.7": 0.6, "0.7-0.8": 0.7, "≥0.8": 0.8,
}


def _confidence_calibration(advice_stats: dict, horizon: int = 5,
                             min_n: int = 10):
    """按置信度分桶计算实际命中率与 Wilson 95% 置信区间，并给出阈值建议。"""
    by_conf = (advice_stats or {}).get("by_confidence") or {}
    rows = []
    buckets = []
    for b in ("<0.6", "0.6-0.7", "0.7-0.8", "≥0.8"):
        d = (by_conf.get(b) or {}).get(horizon)
        if not d:
            continue
        lo, hi = _wilson_ci(d.get("hit", 0), d.get("total", 0))
        rows.append({
            "置信度分桶": b,
            "样本数": d["total"],
            "实际命中率": f"{d['hit_rate']:.1f}%",
            "95%置信区间": f"[{lo:.1f}%, {hi:.1f}%]",
            "平均方向超额": (
                f"{d['avg_excess']:+.2f}%"
                if d.get("avg_excess") is not None else "--"
            ),
            "样本是否充足": "是" if d["total"] >= min_n else f"否(<{min_n})",
        })
        buckets.append((b, d, lo, hi))
    if not buckets:
        return rows, "暂无足够样本，无法校准"
    try:
        current_th = float(_ai_settings()[1])
    except Exception:
        current_th = 0.6

    def _bucket_for(t):
        if t < 0.6:
            return "<0.6"
        if t < 0.7:
            return "0.6-0.7"
        if t < 0.8:
            return "0.7-0.8"
        return "≥0.8"

    cur_b = _bucket_for(current_th)
    cur = next((x for x in buckets if x[0] == cur_b), None)
    if cur is None or cur[1]["total"] < min_n:
        return (
            rows,
            f"当前阈值 {current_th:.2f} 对应分桶样本不足（<{min_n}），"
            "暂不调整阈值，继续积累样本",
        )
    cur_rate = cur[1]["hit_rate"]
    if cur_rate >= 50.0:
        return (
            rows,
            f"当前阈值 {current_th:.2f}（{cur_b}）实际 T+{horizon} 命中率 "
            f"{cur_rate:.1f}%（n={cur[1]['total']}），建议维持阈值",
        )
    # 尝试提高到下一档
    next_candidates = []
    for b, d, lo, hi in buckets:
        edge = _CONF_BUCKET_EDGES.get(b)
        if edge is not None and edge > current_th and d["total"] >= min_n:
            next_candidates.append((edge, d["hit_rate"], d["total"]))
    next_candidates.sort()
    better = [x for x in next_candidates if x[1] > cur_rate + 1e-9]
    if better:
        edge, rate, n = better[0]
        return (
            rows,
            f"当前阈值 {current_th:.2f}（{cur_b}）实际命中率偏低 {cur_rate:.1f}%"
            f"（n={cur[1]['total']}），更高分桶 {edge:.2f} 命中率 {rate:.1f}%"
            f"（n={n}），建议上调阈值至 {edge:.2f}",
        )
    return (
        rows,
        f"当前阈值 {current_th:.2f}（{cur_b}）实际命中率偏低 {cur_rate:.1f}%"
        f"（n={cur[1]['total']}），且更高分桶无更优表现，建议提高阈值/减仓观望",
    )


def _version_ab_summary(advice_stats: dict, horizon: int = 5,
                        min_n: int = 20):
    """按 Prompt/模型/两阶段版本对比 T+5 命中率并给出切换建议。"""
    by_ver = (advice_stats or {}).get("by_version") or {}
    rows = []
    candidates = []
    for ver, hs in by_ver.items():
        d = (hs or {}).get(horizon) or (hs or {}).get(1)
        if not d:
            continue
        lo, hi = _wilson_ci(d.get("hit", 0), d.get("total", 0))
        rows.append({
            "版本": ver,
            "样本数": d["total"],
            "命中率": f"{d['hit_rate']:.1f}%",
            "95%置信区间": f"[{lo:.1f}%, {hi:.1f}%]",
            "平均方向超额": (
                f"{d['avg_excess']:+.2f}%"
                if d.get("avg_excess") is not None else "--"
            ),
        })
        if d["total"] >= min_n:
            candidates.append((d["hit_rate"], lo, ver, d["total"]))
    if not rows:
        return [], "暂无可对比版本"
    if not candidates:
        return rows, f"各版本 T+{horizon} 样本均不足 {min_n}，暂不做版本切换建议"
    best = max(candidates, key=lambda x: (x[0], x[1]))
    return (
        rows,
        f"样本≥{min_n}的版本中 T+{horizon} 命中率最高：{best[2]}"
        f"（{best[0]:.1f}%，n={best[3]}）；仅供参考，切换前建议继续观察",
    )


def _render_hit_stat_table(title: str, by_group: dict) -> None:
    """展示分维度命中率表格（T+1/T+5/T+20 命中率与 T+5 平均方向超额）。"""
    rows = []
    for name, hs in (by_group or {}).items():
        if not hs:
            continue
        row = {"分组": str(name)}
        for h in (1, 5, 20):
            d = hs.get(h)
            if d:
                row[f"T+{h}命中率"] = (
                    f"{d['hit_rate']:.1f}% ({d['hit']}/{d['total']})"
                )
            else:
                row[f"T+{h}命中率"] = "--"
        d_ref = hs.get(5) or hs.get(1) or next(iter(hs.values()), None)
        if d_ref and d_ref.get("avg_excess") is not None:
            row["平均方向超额"] = f"{d_ref['avg_excess']:+.2f}%"
        else:
            row["平均方向超额"] = "--"
        rows.append(row)
    if not rows:
        return
    st.caption(title)
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")


def page_ai() -> None:
    st.title("🤖 AI 分析")
    _bootstrap_state()
    try:
        news_context.prefetch_caches()  # 后台预热公告/行业/龙虎榜/概念/融资融券
    except Exception:
        pass
    try:
        news_context.prefetch_stock_extras(
            list(st.session_state.get("watchlist", []))
        )  # 后台预热业绩预告/股东户数/解禁
    except Exception:
        pass

    if "deepseek_api_key" not in st.session_state:
        key_val, key_src = _get_stored_deepseek_key()
        st.session_state["deepseek_api_key"] = key_val
        st.session_state["deepseek_key_source"] = key_src
    if "deepseek_key_input" not in st.session_state:
        st.session_state["deepseek_key_input"] = st.session_state["deepseek_api_key"]

    with st.container(border=True):
        st.subheader("DeepSeek API Key")
        api_key_input = st.text_input(
            "API Key", type="password", key="deepseek_key_input", placeholder="sk-...",
        )
        try:
            key_src_now = st.session_state.get("deepseek_key_source") or "未保存"
        except Exception:
            key_src_now = "未保存"
        st.caption(
            "读取优先级：环境变量 DEEPSEEK_API_KEY > 系统钥匙串(keyring) > ai_config.json。"
            f"当前 Key 来源：{key_src_now}。"
            "安装 keyring 后将优先保存到 macOS Keychain / Windows Credential Manager，"
            "否则回退保存到本地 ai_config.json。"
        )
        if st.button("保存 API Key", key="save_deepseek_key"):
            key = (api_key_input or "").strip()
            st.session_state["deepseek_api_key"] = key
            try:
                stored_kr = _keyring_set_secret(key) if key else False
                if stored_kr:
                    save_ai_config({
                        "deepseek_api_key": "",
                        "deepseek_key_store": "keyring",
                    })
                    st.session_state["deepseek_key_source"] = "系统钥匙串"
                    st.success("API Key 已保存到系统钥匙串（ai_config.json 不保存明文）")
                else:
                    save_ai_config({
                        "deepseek_api_key": key,
                        "deepseek_key_store": "file",
                    })
                    st.session_state["deepseek_key_source"] = "ai_config.json"
                    st.success(
                        "API Key 已保存到本地 ai_config.json"
                        "（当前环境未安装/无法访问系统钥匙串，可 pip install keyring 启用）"
                    )
            except Exception as exc:
                st.error(f"保存失败：{exc}")

    _render_ai_usage_stats()
    _render_data_source_health()

    with st.container(border=True):
        st.subheader("AI建议策略设置")
        saved_interval, saved_conf = _ai_settings()
        cur_exec_cfg = _ai_exec_config()
        cur_sampling_cfg = _ai_sampling_config()
        c1, c2 = st.columns(2)
        interval_val = c1.number_input(
            "请求间隔（分钟）", min_value=5, max_value=240,
            value=int(saved_interval), step=5, key="ai_interval_input",
        )
        conf_val = c2.number_input(
            "置信度阈值（confidence）", min_value=0.0, max_value=1.0,
            value=float(saved_conf), step=0.05, format="%.2f", key="ai_conf_input",
        )
        use_news_val = st.checkbox(
            "结合个股新闻与宏观/突发事件快讯",
            value=_ai_use_news(),
            key="ai_use_news_input",
            help=(
                "勾选后：AI分析与AI建议的提示会加入个股新闻（stock_news_em）"
                "与财联社/新浪宏观、地缘、突发快讯（关键词筛选）；"
                "不勾选则保持原有逻辑（仅行情/技术/资金）。"
            ),
        )
        with st.expander("执行端风控与仓位参数（高级）", expanded=False):
            a1, a2 = st.columns(2)
            regime_on_val = a1.checkbox(
                "情绪极端过滤（极端低迷/过热暂停买入）",
                value=bool(cur_exec_cfg["regime_filter"]),
                key="ai_regime_filter_input",
            )
            dynamic_on_val = a1.checkbox(
                "动态仓位（按置信度×波动率）",
                value=bool(cur_exec_cfg["dynamic_sizing"]),
                key="ai_dynamic_sizing_input",
            )
            two_stage_on_val = a1.checkbox(
                "启用第二阶段风控审校（增加一次调用耗时/成本）",
                value=bool(cur_exec_cfg["two_stage"]),
                key="ai_two_stage_input",
            )
            risk_block_val = a1.checkbox(
                "risk_flags 执行端硬约束（高等级禁止买入/其他减半）",
                value=bool(cur_exec_cfg["risk_flag_block"]),
                key="ai_risk_flag_block_input",
            )
            time_stop_val = a1.checkbox(
                "到期时间止损（超过 horizon 周期自动平仓）",
                value=bool(cur_exec_cfg["time_stop"]),
                key="ai_time_stop_input",
            )
            base_pos_val = a2.number_input(
                "单笔基础仓位（%）", min_value=2.0, max_value=50.0,
                value=float(round(cur_exec_cfg["base_position_pct"] * 100)),
                step=1.0, key="ai_base_pos_input",
            )
            max_pos_val = a2.number_input(
                "单股最大仓位（%）", min_value=5.0, max_value=100.0,
                value=float(round(cur_exec_cfg["max_position_pct"] * 100)),
                step=5.0, key="ai_max_pos_input",
            )
            max_daily_val = a2.number_input(
                "每日最大交易次数", min_value=1, max_value=100,
                value=int(cur_exec_cfg["max_daily_trades"]),
                step=1, key="ai_max_daily_input",
            )
            flip_cool_val = a2.number_input(
                "反向信号冷却（分钟）", min_value=0, max_value=240,
                value=int(cur_exec_cfg["flip_cooldown_min"]),
                step=5, key="ai_flip_cool_input",
            )
            price_drift_val = a2.number_input(
                "信号最大价格偏离（%，0=关闭）", min_value=0.0, max_value=20.0,
                value=float(cur_exec_cfg["price_drift_pct"]),
                step=0.5, key="ai_price_drift_input",
            )
            take_profit_val = a2.number_input(
                "压力位止盈比例（%）", min_value=10.0, max_value=100.0,
                value=float(round(cur_exec_cfg["take_profit_pct"] * 100)),
                step=10.0, key="ai_take_profit_input",
            )
            signal_age_val = a2.number_input(
                "建议有效期（分钟，0=自动2×间隔）", min_value=0, max_value=480,
                value=int(cur_exec_cfg["signal_max_age_min"]),
                step=10, key="ai_signal_age_input",
            )
            st.markdown("**账户级风控**")
            b1, b2, b3 = st.columns(3)
            max_total_pos_val = b1.number_input(
                "总仓位上限（%）", min_value=10.0, max_value=100.0,
                value=float(round(cur_exec_cfg["max_total_position_pct"] * 100)),
                step=5.0, key="ai_max_total_pos_input",
            )
            max_ind_pct_val = b1.number_input(
                "单行业仓位上限（%）", min_value=5.0, max_value=100.0,
                value=float(round(cur_exec_cfg["max_industry_pct"] * 100)),
                step=5.0, key="ai_max_ind_pct_input",
            )
            max_ind_cnt_val = b1.number_input(
                "单行业最多持股数", min_value=1, max_value=50,
                value=int(cur_exec_cfg["max_industry_count"]),
                step=1, key="ai_max_ind_cnt_input",
            )
            max_con_pct_val = b2.number_input(
                "单概念仓位上限（%）", min_value=5.0, max_value=100.0,
                value=float(round(cur_exec_cfg["max_concept_pct"] * 100)),
                step=5.0, key="ai_max_con_pct_input",
            )
            max_con_cnt_val = b2.number_input(
                "单概念最多持股数", min_value=1, max_value=50,
                value=int(cur_exec_cfg["max_concept_count"]),
                step=1, key="ai_max_con_cnt_input",
            )
            max_dd_val = b2.number_input(
                "账户回撤熔断（%，0=关闭）", min_value=0.0, max_value=100.0,
                value=float(cur_exec_cfg["max_drawdown_pct"]),
                step=1.0, key="ai_max_dd_input",
            )
            max_daily_loss_val = b3.number_input(
                "当日亏损熔断（%，0=关闭）", min_value=0.0, max_value=100.0,
                value=float(cur_exec_cfg["max_daily_loss_pct"]),
                step=1.0, key="ai_max_daily_loss_input",
            )
            consec_loss_n_val = b3.number_input(
                "连亏熔断笔数（0=关闭）", min_value=0, max_value=20,
                value=int(cur_exec_cfg["consecutive_loss_n"]),
                step=1, key="ai_consec_loss_n_input",
            )
            loss_cool_val = b3.number_input(
                "连亏冷却（分钟）", min_value=0, max_value=1440,
                value=int(cur_exec_cfg["loss_cooldown_min"]),
                step=30, key="ai_loss_cool_input",
            )
            loss_size_val = b3.number_input(
                "冷却后仓位比例（%）", min_value=10.0, max_value=100.0,
                value=float(round(cur_exec_cfg["loss_size_factor"] * 100)),
                step=10.0, key="ai_loss_size_input",
            )
            min_rr_val = b3.number_input(
                "最小风险收益比（0=关闭）", min_value=0.0, max_value=10.0,
                value=float(cur_exec_cfg["min_risk_reward"]),
                step=0.1, key="ai_min_rr_input",
            )
            risk_per_trade_val = b3.number_input(
                "单笔风险预算（%，0=关闭）", min_value=0.0, max_value=20.0,
                value=float(cur_exec_cfg["risk_per_trade_pct"]),
                step=0.1, key="ai_risk_per_trade_input",
            )
            st.markdown("**采样与成本控制**")
            d1, d2 = st.columns(2)
            manual_temp_val = d1.number_input(
                "手动分析 Temperature", min_value=0.0, max_value=1.5,
                value=float(cur_sampling_cfg["manual_temperature"]),
                step=0.05, format="%.2f", key="ai_manual_temp_input",
            )
            advice_temp_val = d2.number_input(
                "AI建议 Temperature", min_value=0.0, max_value=1.5,
                value=float(cur_sampling_cfg["advice_temperature"]),
                step=0.05, format="%.2f", key="ai_advice_temp_input",
            )
            consistency_val = d1.checkbox(
                "买/卖建议二次独立采样一致性检查（分歧降级为持有/观望）",
                value=bool(cur_sampling_cfg["consistency_check"]),
                key="ai_consistency_input",
            )
            consistency_band_val = d2.number_input(
                "一致性检查带宽（±confidence）", min_value=0.0, max_value=0.5,
                value=float(cur_sampling_cfg["consistency_band"]),
                step=0.02, format="%.2f", key="ai_consistency_band_input",
            )
            daily_limit_val = d2.number_input(
                "每日调用上限（次，0=不限）", min_value=0, max_value=100000,
                value=int(cur_sampling_cfg["daily_call_limit"]),
                step=10, key="ai_daily_limit_input",
            )
            daily_budget_val = d1.number_input(
                "每日预算上限（元，0=不限）", min_value=0.0, max_value=100000.0,
                value=float(cur_sampling_cfg["daily_budget"]),
                step=1.0, key="ai_daily_budget_input",
            )
            price_in_val = d1.number_input(
                "输入单价（元/百万tokens）", min_value=0.0, max_value=10000.0,
                value=float(cur_sampling_cfg["price_input_per_m"]),
                step=0.1, key="ai_price_in_input",
            )
            price_out_val = d2.number_input(
                "输出单价（元/百万tokens）", min_value=0.0, max_value=10000.0,
                value=float(cur_sampling_cfg["price_output_per_m"]),
                step=0.1, key="ai_price_out_input",
            )
            st.markdown("**通知（可选 Webhook）**")
            e1, e2 = st.columns([1, 2])
            notify_enabled_val = e1.checkbox(
                "开启通知（企业微信/钉钉/Server酱/通用JSON）",
                value=bool(cur_sampling_cfg.get("notify_enabled", False)),
                key="ai_notify_enabled_input",
            )
            notify_webhook_val = e2.text_input(
                "Webhook URL",
                value=str(cur_sampling_cfg.get("notify_webhook", "") or ""),
                key="ai_notify_webhook_input",
                placeholder="https://...",
            )
        if st.button("保存 AI建议策略设置", key="save_ai_strategy_cfg"):
            try:
                save_ai_config({
                    "ai_interval_min": int(interval_val),
                    "ai_confidence": float(conf_val),
                    "ai_use_news": bool(use_news_val),
                    "ai_two_stage": bool(two_stage_on_val),
                    "ai_regime_filter": bool(regime_on_val),
                    "ai_dynamic_sizing": bool(dynamic_on_val),
                    "ai_risk_flag_block": bool(risk_block_val),
                    "ai_time_stop": bool(time_stop_val),
                    "ai_base_position_pct": float(base_pos_val),
                    "ai_max_position_pct": float(max_pos_val),
                    "ai_max_daily_trades": int(max_daily_val),
                    "ai_flip_cooldown_min": int(flip_cool_val),
                    "ai_price_drift_pct": float(price_drift_val),
                    "ai_take_profit_pct": float(take_profit_val),
                    "ai_signal_max_age_min": int(signal_age_val),
                    "ai_max_total_position_pct": float(max_total_pos_val),
                    "ai_max_industry_pct": float(max_ind_pct_val),
                    "ai_max_industry_count": int(max_ind_cnt_val),
                    "ai_max_concept_pct": float(max_con_pct_val),
                    "ai_max_concept_count": int(max_con_cnt_val),
                    "ai_max_drawdown_pct": float(max_dd_val),
                    "ai_max_daily_loss_pct": float(max_daily_loss_val),
                    "ai_consecutive_loss_n": int(consec_loss_n_val),
                    "ai_loss_cooldown_min": int(loss_cool_val),
                    "ai_loss_size_factor_pct": float(loss_size_val),
                    "ai_min_risk_reward": float(min_rr_val),
                    "ai_risk_per_trade_pct": float(risk_per_trade_val),
                    "ai_manual_temperature": float(manual_temp_val),
                    "ai_advice_temperature": float(advice_temp_val),
                    "ai_consistency_check": bool(consistency_val),
                    "ai_consistency_band": float(consistency_band_val),
                    "ai_daily_call_limit": int(daily_limit_val),
                    "ai_daily_budget": float(daily_budget_val),
                    "ai_price_input_per_m": float(price_in_val),
                    "ai_price_output_per_m": float(price_out_val),
                    "ai_notify_enabled": bool(notify_enabled_val),
                    "ai_notify_webhook": str(notify_webhook_val or "").strip(),
                })
                st.success(
                    f"已保存：每 {int(interval_val)} 分钟请求一次，"
                    f"置信度阈值 {float(conf_val):.2f}，"
                    f"资讯结合：{'开启' if use_news_val else '关闭'}，"
                    f"两阶段审校：{'开启' if two_stage_on_val else '关闭'}，"
                    f"动态仓位：{'开启' if dynamic_on_val else '关闭'}"
                )
            except Exception as exc:
                st.error(f"保存失败：{exc}")
        st.caption(
            "「AI建议」策略仅在交易时段、开启模拟交易且勾选该策略时，按上述间隔（默认60分钟）"
            "请求 DeepSeek；勾选资讯时若出现新的重大公告/关键快讯会立即触发一次（10分钟冷却）；"
            "置信度低于阈值的买/卖建议不触发交易；执行端含情绪极端过滤、反向信号冷却、"
            "每日最大交易次数、单股最大仓位、动态仓位，以及账户级风控：总仓位上限、行业/概念集中度、"
            "回撤/当日亏损熔断、连亏冷却、风险收益比过滤；回放账本跳过该策略。"
        )

    try:
        advice_stats = _compute_advice_hit_stats()
    except Exception:
        advice_stats = None
    if advice_stats:
        with st.container(border=True):
            st.subheader("AI建议命中率统计")
            st.caption(
                f"基于已落盘可操作建议（买/卖）共 {advice_stats['records']} 条；"
                "命中=买后上涨 / 卖后下跌；超额为按方向相对沪深300；"
                "MAE=最大不利回撤 / MFE=最大有利浮盈（按方向）；T+N 尚需后续交易日才计入。"
            )
            stat_cols = st.columns(3)
            for col, h in zip(stat_cols, (1, 5, 20)):
                d = advice_stats["horizons"].get(h)
                if d:
                    col.metric(
                        f"T+{h} 命中率", f"{d['hit_rate']:.1f}%",
                        f"{d['hit']}/{d['total']}",
                    )
                    ex = d.get("avg_excess")
                    ex_txt = f"{ex:+.2f}%" if ex is not None else "--"
                    mae = d.get("avg_mae")
                    mfe = d.get("avg_mfe")
                    mae_txt = f"{mae:+.2f}%" if mae is not None else "--"
                    mfe_txt = f"{mfe:+.2f}%" if mfe is not None else "--"
                    col.caption(
                        f"平均涨跌 {d['avg_ret']:+.2f}% · 方向超额 {ex_txt} · "
                        f"MAE {mae_txt} · MFE {mfe_txt}"
                    )
                else:
                    col.metric(f"T+{h} 命中率", "--", "暂无样本")
            with st.expander(
                "分维度命中率（置信度分桶 / 买卖方向 / 行情状态 / 技术共识 / 版本A/B）",
                expanded=False,
            ):
                _render_hit_stat_table("按置信度分桶", advice_stats.get("by_confidence"))
                _render_hit_stat_table("按买卖方向", advice_stats.get("by_action"))
                _render_hit_stat_table(
                    "按行情状态（情绪分档，仅新记录）", advice_stats.get("by_regime")
                )
                cal_rows, cal_msg = _confidence_calibration(
                    advice_stats, horizon=5
                )
                if cal_rows:
                    st.caption("置信度校准（T+5，Wilson 95% 置信区间）")
                    st.dataframe(
                        pd.DataFrame(cal_rows), hide_index=True, width="stretch"
                    )
                    st.caption("阈值建议：" + cal_msg)
                _render_hit_stat_table(
                    "按Prompt/模型/复核版本（A/B对比）",
                    advice_stats.get("by_version"),
                )
                _, ver_msg = _version_ab_summary(advice_stats)
                st.caption("版本建议：" + ver_msg)
                _render_hit_stat_table(
                    "按12技术策略共识一致度（仅新记录）",
                    advice_stats.get("by_consensus"),
                )

    try:
        risk_stats = _compute_risk_event_stats()
    except Exception:
        risk_stats = None
    if risk_stats:
        with st.container(border=True):
            st.subheader("AI风控执行统计（自动止损/止盈/到期）")
            rc = st.columns(4)
            rc[0].metric("触发次数", f"{risk_stats['total']}")
            rc[1].metric("成交笔数", f"{risk_stats['filled']}")
            rc[2].metric(
                "合计已实现盈亏", f"{risk_stats['realized_sum']:+,.2f}"
            )
            wr = risk_stats.get("win_rate")
            rc[3].metric(
                "盈利笔数占比", f"{wr:.1f}%" if wr is not None else "--"
            )
            kind_labels = {
                "stop_loss": "止损/失效",
                "take_profit": "压力位止盈",
                "time_stop": "到期时间止损",
            }
            parts = []
            for k, v in risk_stats.get("by_kind", {}).items():
                parts.append(
                    f"{kind_labels.get(k, k)}：触发{v['total']}次/"
                    f"成交{v['filled']}次/未成交{v['skipped']}次"
                )
            if parts:
                st.caption("；".join(parts))

    st.divider()
    codes = list(st.session_state.get("watchlist", []))
    if not codes:
        st.info("自选看板为空，请先在「股市行情」页添加自选股。")
        return
    try:
        stock_index = get_stock_index()
        name_map = dict(zip(stock_index["代码"], stock_index["名称"]))
    except Exception:
        name_map = {}

    _render_latest_ai_advice(name_map)
    _render_risk_events(name_map)

    st.subheader("选择要分析的股票")
    if not isinstance(st.session_state.get("ai_selected_codes"), set):
        st.session_state["ai_selected_codes"] = set()
    saved_selected = st.session_state["ai_selected_codes"]
    for _code_init in codes:
        _pick_key = f"ai_pick_{_code_init}"
        if _pick_key not in st.session_state:
            st.session_state[_pick_key] = _code_init in saved_selected
    current_selected = {
        c for c in codes if bool(st.session_state.get(f"ai_pick_{c}"))
    }

    def _on_ai_select_all_change():
        val = bool(st.session_state.get("ai_select_all", False))
        all_codes = list(st.session_state.get("watchlist", []))
        for c_all in all_codes:
            st.session_state[f"ai_pick_{c_all}"] = val
        st.session_state["ai_selected_codes"] = set(all_codes) if val else set()

    select_col, count_col = st.columns([1, 3])
    st.session_state["ai_select_all"] = (
        bool(codes) and len(current_selected) == len(codes)
    )
    with select_col:
        st.checkbox(
            "全选", key="ai_select_all",
            on_change=_on_ai_select_all_change,
        )
    with count_col:
        st.caption(
            f"已选 {len(current_selected)} / {len(codes)} 只"
            + ("（点击全选可一次勾选/取消全部）" if codes else "")
        )

    selected = []
    cols = st.columns(3)
    for i, code in enumerate(codes):
        label = f"{name_map.get(code) or code}（{code}）"
        with cols[i % 3]:
            checked = st.checkbox(label, key=f"ai_pick_{code}")
            if checked:
                selected.append(code)
    st.session_state["ai_selected_codes"] = set(selected)

    with st.expander(
        "🔎 分析素材预览（周线/关键价位/行业概念排名/龙虎榜席位/业绩预告/解禁）",
        expanded=False,
    ):
        st.caption(
            "展示第8项新增的结构化素材；勾选后按所选股票加载（日K/行业排名/缓存数据），"
            "可能需要几秒。"
        )
        show_preview = st.checkbox(
            "加载所选股票的素材预览", key="ai_preview_show"
        )
        if show_preview:
            if not selected:
                st.info("请先勾选股票。")
            else:
                with st.spinner("正在加载素材预览…"):
                    preview_data = [
                        (
                            c,
                            name_map.get(c, c),
                            _stock_extra_preview(c, name_map.get(c, c)),
                        )
                        for c in selected
                    ]
                for c, nm, pv_lines in preview_data:
                    with st.container(border=True):
                        st.markdown(f"**{nm}（{c}）**")
                        st.markdown(
                            "\n".join(pv_lines) if pv_lines else "暂无预览数据"
                        )

    job = _read_ai_job()
    is_running = _ai_job_running(job)
    if st.button("AI分析", type="primary", key="ai_run_btn", disabled=is_running):
        api_key = (api_key_input or st.session_state.get("deepseek_api_key") or "").strip()
        if not api_key:
            st.warning("请先填写并保存 DeepSeek API Key。")
        elif not selected:
            st.warning("请至少勾选一只股票。")
        elif is_running:
            st.warning("上一轮分析仍在进行中，请稍候。")
        else:
            snapshot = st.session_state.get("index_snapshot") or {}
            now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            job_id = uuid.uuid4().hex
            _write_ai_job({
                "id": job_id,
                "status": "running",
                "result": "",
                "error": "",
                "selected": selected,
                "pid": os.getpid(),
                "started_ts": time.time(),
                "stage": "初始化",
                "started_at": now_str,
                "finished_at": "",
            })
            try:
                from streamlit.runtime.scriptrunner import get_script_run_ctx
                ctx = get_script_run_ctx()
            except Exception:
                ctx = None
            _start_ai_job(job_id, api_key, selected, snapshot, dict(name_map), ctx)
            st.rerun()

    job = _read_ai_job()
    status = job.get("status")
    if status == "running" and _ai_job_running(job):
        _poll_ai_job()
    elif status == "running":
        st.error("上一次分析超时或已中断，请重新点击「AI分析」。")
    elif status == "error":
        st.error(f"AI 分析失败：{job.get('error', '')}")
    elif status == "done" and job.get("result"):
        _render_ai_result(job)


def page_trends() -> None:
    """市场走势：所有指数与主要物资的日K线卡片；进入本页才加载数据。"""
    st.title("📈 市场走势")
    st.caption("全部指数与主要物资的日 K 线（仅进入本页时加载，数据缓存 300 秒）。")

    sections = [
        ("A股主要指数", "#e5333c", list(INDEXES)),
        ("全球指数", "#2563eb",
         [(code, label) for _kind, _symbol, code, label in GLOBAL_INDEXES]),
        ("港股指数", "#f59e0b", list(HK_INDEXES)),
        ("主要物资", "#b45309",
         [(symbol, label) for symbol, _kw, label in COMMODITIES]),
    ]

    # 阶段一：先把所有卡片与“数据加载中”占位渲染出来（按分类分段、各自换行）
    per_row = 3
    slots = []
    for sec_title, sec_color, sec_items in sections:
        if not sec_items:
            continue
        st.markdown(
            "<div style='display:flex;align-items:center;gap:8px;"
            "margin:20px 0 8px;padding-bottom:6px;border-bottom:1px solid #eee'>"
            f"<span style='display:inline-block;width:4px;height:18px;"
            f"border-radius:2px;background:{sec_color}'></span>"
            f"<span style='font-weight:700;font-size:1.05rem;color:#222'>{sec_title}</span>"
            f"<span style='color:#999;font-size:0.8rem'>{len(sec_items)} 项</span></div>",
            unsafe_allow_html=True,
        )
        for start in range(0, len(sec_items), per_row):
            chunk = sec_items[start:start + per_row]
            cols = st.columns(len(chunk))
            for col, (code, label) in zip(cols, chunk):
                source = _index_daily_source(code)
                with col:
                    with st.container(border=True, key=f"trend_card_{code}"):
                        st.markdown(
                            f"**{label}**　<span style='color:#999'>{code}</span>",
                            unsafe_allow_html=True,
                        )
                        slot = st.empty()
                        slot.info("⏳ 数据加载中，请稍候…")
                        slots.append((code, label, source, slot))

    if not slots:
        return

    # 阶段二：并发取数，每完成一个就填充对应卡片（未完成的继续显示“数据加载中”）
    from concurrent.futures import ThreadPoolExecutor, as_completed

    try:
        from streamlit.runtime.scriptrunner import (
            add_script_run_ctx, get_script_run_ctx,
        )
        ctx = get_script_run_ctx()
    except Exception:
        ctx = None

    def _fetch(source):
        if ctx is not None:
            try:
                add_script_run_ctx(ctx=ctx)
            except Exception:
                pass
        kind, symbol = source
        return get_index_kline(kind, symbol)

    slot_map = {code: (label, source, slot) for code, label, source, slot in slots}
    with ThreadPoolExecutor(max_workers=6) as pool:
        fut_map = {}
        for code, label, source, slot in slots:
            if not source:
                slot.warning("暂无该标的的K线数据源")
                continue
            fut_map[pool.submit(_fetch, source)] = code
        for fut in as_completed(fut_map):
            code = fut_map[fut]
            label, source, slot = slot_map[code]
            try:
                df = fut.result()
            except Exception as exc:
                slot.empty()
                slot.warning(f"加载失败：{exc}")
                continue
            slot.empty()
            if df is None or df.empty:
                slot.info("暂无该标的的日K数据。")
                continue
            fig = make_kline_fig(df, height=280, compact=True, unit="日")
            with slot.container():
                st.plotly_chart(
                    fig, width="stretch", key=f"trend_chart_{code}",
                    config={"displayModeBar": False},
                )
                st.markdown(ma_legend_html("日"), unsafe_allow_html=True)


def page_help() -> None:
    st.markdown(
        """<style>
[data-testid='stTab'] {
  border-radius: 10px 10px 0 0 !important;
  padding: 8px 16px !important;
  margin-right: 6px !important;
  opacity: 0.6;
  color: #ffffff !important;
}
[data-testid='stTab'][aria-selected="true"] {
  opacity: 1;
  box-shadow: inset 0 -3px 0 rgba(255, 255, 255, 0.85);
}
[data-testid='stTab'] p { color: #ffffff !important; font-weight: 600 !important; }
[data-testid='stTab']:nth-of-type(1) { background-color: #2563eb !important; }
[data-testid='stTab']:nth-of-type(2) { background-color: #dc2626 !important; }
[data-testid='stTab']:nth-of-type(3) { background-color: #16a34a !important; }
[data-testid='stTab']:nth-of-type(4) { background-color: #d97706 !important; }
[data-testid='stTab']:nth-of-type(5) { background-color: #7c3aed !important; }
[data-testid='stTab']:nth-of-type(6) { background-color: #0ea5e9 !important; }
</style>""",
        unsafe_allow_html=True,
    )
    st.title("📖 帮助 · 指标说明")
    st.caption("说明页面中各项指标的计算口径与反映的内容，供看盘参考（不构成投资建议）。")

    tab_market, tab_stock, tab_sector, tab_paper, tab_strategy, tab_ai = st.tabs(
        ["大盘与市场", "自选个股", "板块与资金", "模拟盘", "量化策略", "AI建议"]
    )

    with tab_market:
        st.markdown(
            """
**指数卡片（上证/深证/创业板/沪深300/科创50、全球、港股）**
- 最新价、涨跌额、涨跌幅：A股指数取新浪实时快照；美股/日韩台指数按最近两根日线收盘价计算涨跌；港股为新浪实时。
- 反映：市场整体涨跌方向与强弱。

**市场成交额**
- 沪市 = 上证指数成交额；深市 = 深证综指（或深证成指）成交额；北交所 = 北交所成交额；合计 = 三者之和。
- 较前日：今日总成交额 − 本地记录的上一交易日总成交额（绝对增减量）。
- 较昨日此时：用上证指数+深证综指+北证50的1分钟成交额，分别汇总「今日截至最新分钟」与「昨日同一时刻（如11:30/14:15/15:00）」的累计成交额，显示涨跌百分比、差额、昨日同期值与截止时刻；盘中对比昨日全天会失真，该项用于同日同时段更公平的放量/缩量比较。
- 较5日均 / 较20日均：(今日总成交额 ÷ 前5/20个记录日平均总成交额 − 1) × 100%。
- 反映：市场资金活跃度、放量/缩量。
- 参考阈值：较前日/较均量 ±5% 内视为平稳，≥ +10% 明显放量，≤ -10% 明显缩量（经验值）。
- 注意：历史数据自该功能启用后本地记录累积；盘中今日为累计值、均量为全天值，临近收盘更可比。

**涨跌家数**
- 上涨/下跌/平盘：按全市场A股（沪深京）涨跌幅统计，剔除停牌（成交量=0）。
- 参考：上涨家数占比 > 60% 偏普涨、< 40% 偏普跌；> 80% 或 < 20% 为极端普涨/普跌。
- 反映：普涨/普跌程度，市场广度是否健康。

**涨跌停情绪**
- 涨停/跌停/炸板家数：东财当日涨停池/跌停池/炸板池数量。
- 炸板率 = 炸板家数 ÷ (涨停家数 + 炸板家数) × 100%。
- 参考阈值：炸板率 < 20% 情绪健康（封板强）；20%~40% 一般；> 40% 情绪偏弱。
- 涨跌停幅度：主板 ±10%、创业板/科创板 ±20%、北交所 ±30%、ST ±5%。
- 反映：短线情绪强弱；炸板率越高，封板越不稳、情绪偏弱。

**大盘资金**
- 市场资金：同花顺个股资金流汇总之 流入 / 流出 / 净流入。
- 资金流向：北向净买额自 2024-08 起停止实时披露，界面标注「净买入已停止实时披露」，不再使用无效的历史/分时北向接口；替代展示**北向标的（沪股通+深股通）上涨/平盘/下跌家数**作为外资情绪代理，并保留仍披露的**南向资金净买额**；主力/超大单/大单/中单/小单净流入来自东财大盘分级资金（偶有限流）。
- 主力净占比 = 主力净流入 ÷ 全市场成交额 × 100%。
- 参考：占比 > 0 为净流入，|占比| > 5% 说明主力参与度较高（经验值）。
- 反映：主力资金动向与参与度。

**连板与晋级率（新增）**
- 最高连板：当日涨停池中「连板数」的最大值（如 4 板）。
- 晋级率 = 昨日涨停股今日继续涨停家数 ÷ 昨日涨停家数 × 100%（来自`昨日涨停池` 最新价 ≥ 涨停价 判断）。
- 昨日涨停今日平均：昨日涨停股今日平均涨跌幅，反映打板资金的隔日赚钱效应。
- 参考：晋级率高（> 30%）且昨日涨停今日平均为正，短线情绪较强；晋级率低且平均明显为负，情绪退潮。
- 反映：短线情绪高度、连板接力强度与昨日涨停溢价/亏钱效应。

**成交额近20日分位（新增）**
- 计算：今日两市总成交额在本地记录的近20个交易日成交额中的分位（高于其中多少比例的交易日）。
- 参考：≥ 80% 为近20日高位放量；≤ 20% 为近20日低位缩量。
- 反映：当前量能在近一个月中的相对位置（与「较20日均」互为补充）。

**市场情绪综合分（新增，0~100）**
- 组成：涨跌家数 40 分（上涨家数占比 × 40）+ 涨跌停 30 分（15 + 0.6 ×(涨停−跌停) − 0.35 × 炸板率，限制 0~30）+ 成交额 20 分（10 + 0.8 × 较5日均%，限制 0~20）+ 主力资金 10 分（5 + 主力净流入占成交额% × 8，限制 0~10）。
- 分档：≥75 情绪高涨；≥60 偏乐观；≥40 中性；≥25 偏谨慎；<25 情绪低迷。
- AI建议执行端过滤：情绪分 ≤25 或 ≥80 时暂停买入（只允许卖出/减仓）；25~35 或 75~80 时买入仓位打 5 折（可在 AI分析页高级参数关闭/调整阈值外默认值）。
- 反映：综合广度、涨跌停、量能与主力资金的短线市场温度。
"""
        )

    with tab_stock:
        st.markdown(
            """
**行情与估值**
- 最新价/涨跌幅：较昨收。
- 市值：总市值（腾讯行情，亿元/万亿元）。
- 最高/最低：当日最高、最低价（新浪快照）。
- 换手率：同花顺个股资金流口径，反映流通股本的交易活跃度。
- 换手率参考阈值（受流通盘/板块影响大，经验值）：< 1% 冷清；1%~3% 正常；3%~7% 活跃；7%~10% 很活跃；> 10% 高度活跃，需警惕过热（次新/小盘股常偏高）。

**量能指标**
- 量比 = (今日成交量 ÷ 已交易分钟数) ÷ (前5个交易日日均成交量 ÷ 240)。已交易分钟数按 9:30-11:30、13:00-15:00 共 240 分钟计；反映当前成交速度相对5日平均的快慢。
- 量比参考阈值：< 0.5 极度缩量；0.5~0.8 缩量；0.8~1.5 正常；1.5~2.5 温和放量；2.5~5 明显放量；> 5 巨量/异动。
- 今日量/5日均量 = 今日累计成交量 ÷ 前5个交易日平均成交量（倍数）。
- 参考：< 0.8 缩量、0.8~1.2 正常、> 1.2 放量、> 2 明显放量（盘中为累计，临近收盘更准）。
- 较前日 = (今日累计成交量 − 上一交易日全天成交量) ÷ 上一交易日全天成交量 × 100%。
- 成交额：同花顺个股当日成交额。
- 说明：成交量类指标盘中为累计值，`较前日` / `今日量/5日均量` 临近收盘更可比；`量比` 已按分钟折算，盘中可直接参考。

**资金流**
- 净流入(全部) = 流入资金 − 流出资金（同花顺即时口径，按主动性成交统计的全部资金）。
- 主力净流入 = 主力流入 − 主力流出（腾讯口径，主力 = 超大单 + 大单）。
- 主力净占比 = 主力净流入 ÷ 成交额 × 100%。
- 参考：> 5% 主力明显流入，< −5% 主力明显流出（经验值，分个股盘子大小略有差异）。
- 流入/流出：同花顺个股资金流的主动买入/卖出金额。
- 说明：不同数据源对“主力/大单”的分级门槛不同，数值会有差异。

**K线与分时**
- MA5/10/20/30：收盘价均线。
- MAVOL5/10/20：成交量均量线，用于观察放量/缩量趋势。
- 分时图：分时价、均价线、成交量柱与昨收参考线。

**估值与技术指标（AI分析素材，可在 AI分析页「分析素材预览」查看部分）**
- PE(TTM) / PB / 总市值：腾讯行情口径；PE/PB 均为负或为空时在上下文中标记缺失。
- RSI(14)：14日相对强弱指标，>70 偏超买、<30 偏超卖（经验值）。
- MACD(12,26,9)：DIF、DEA 与柱状线（(DIF−DEA)×2），反映中期动能与金叉/死叉状态。
- BOLL(20,2)：20日均线 ± 2倍标准差，给出上下轨；触及上轨偏强/超买、下轨偏弱/超卖。
- 均线形态：MA5/10/20/60 排列（短期多头/空头/交织）与站上/跌破 MA20、MA60。
- 周线趋势：周收盘 vs 5周/10周均线及近4周涨跌，用于过滤日线信号的顺/逆势。
- 区间与波动：近60日最高/最低、距高低点百分比；20日收益率标准差 × √252 = 20日年化波动率。
- 关键价位 / ATR / 缺口：前20/60日高/低、今日高/低、ATR(14)（14日真实波幅均值，衡量日常波动与止损参考）、近20日未回补缺口区间；并给出最近支撑/压力候选（MA20/MA60 与区间高低点）。
- 相对强弱：个股近5/20日涨跌幅 − 沪深300 同期涨跌幅（超额收益）。
- 相对行业：个股近5/20日涨跌幅 − 同花顺行业指数（等权多板块均值）同期涨跌幅。

**盘中特征（新增）**
- VWAP（分时均价）= 当日累计成交额 ÷ 累计成交量（兜底用典型价成交量加权）；「现价相对 VWAP」= (现价 ÷ VWAP − 1) × 100%，反映当日平均成本上方/下方。
- 5/15/30分钟动量：现价相对 N 分钟前收盘价的涨跌幅。
- 开盘30分钟涨跌：第30根分钟K收盘价相对开盘价的涨跌幅；开盘30分钟成交额占比 = 前30分钟成交额 ÷ 当日截至当前总成交额 × 100%。
- 量价关系：近30分钟涨跌幅与近30分钟均量/前30分钟均量对比，区分价涨量增/价涨量缩（量价背离）/价跌量增/价跌量缩/量平。

**基本面与事件数据（新增）**
- 财务摘要：最新报告期营收同比、净利同比、毛利率、ROE、销售净利率、资产负债率、基本EPS（同花顺财务摘要，按报告期优先，失败降级按年度）。
- 龙虎榜：近15日上榜记录（上榜日、原因、净买额、解读），以及机构席位买/卖席位数与机构净买额（无机构席位偏游资）。
- 融资融券：最近两个有数据的交易日融资余额、较前日变化、融资买入额、融券余额（深市有）。
- 业绩预告：预告类型、业绩变动幅度、预测指标、公告日期、变动原因。
- 股东户数：最新统计截止日户数、较上次增减比例、户均持股市值。
- 限售解禁：未来180日内（含近30日）解禁日期、数量、占流通市值比例、限售类型，最多展示3笔。
- 概念板块：新浪概念板块归属（最多展示8个）；行业/概念内相对排名按当日涨跌幅在同行中的排名与百分位（当日口径）。
- 数据缺失/降级：某项数据超时、缓存准备中或缺失时会在上下文末尾显式列出，供AI降低置信度参考。
"""
        )

    with tab_sector:
        st.markdown(
            """
**行业板块排行（同花顺行业板块·即时）**
- 涨跌幅：该行业板块当日涨跌幅。
- 净流入：板块资金净额 = 流入资金 − 流出资金（亿元）。
- 成交额：流入资金 + 流出资金（亿元）。
- 净占比：净流入 ÷ 成交额 × 100%。
- 涨跌前5/后5：按涨跌幅排序的涨幅最大、跌幅最大的各 5 个板块。
- 反映：市场主线与热点方向；结合成交额与净占比可看“涨得有没有量”。

**科技主要板块**
- 从同花顺行业板块中选取软件、半导体、通信、计算机、电子、自动化、传媒/游戏等科技相关行业，展示其涨跌幅、净流入、成交额与净占比。
- 说明：同花顺行业中没有独立“算力”板块（属概念板块），这里以半导体/通信/计算机等覆盖算力产业链。
"""
        )

    with tab_paper:
        st.markdown(
            """
**账户指标**
- 总资产 = 可用现金 + 持仓市值。
- 持仓市值 = Σ(持仓数量 × 最新价)。
- 可用现金 = 初始现金 − 买入花费（含费用） + 卖出收入（扣费用）。
- 浮动盈亏 = Σ(最新价 − 成本价) × 持仓数量。
- 已实现盈亏 = 卖出时累计 (卖出价 − 成本价) × 卖出数量 − 卖出费用。
- 今日盈亏（持仓表）= (最新价 − 昨收) × 持仓数量。
- 收益率 = (总资产 − 初始总资产) ÷ 初始总资产 × 100%；初始总资产 = 初始现金 + 基础持仓市值。

**交易规则与费用**
- T+1：当日买入次日方可卖出（受“可用数量”限制）。
- 涨停无法买入、跌停无法卖出（实时账本）。
- 同一「策略 + 股票 + 方向 + 交易日」只成交一次。
- 买入数量 = 每笔买入股数（资金不足时每 100 股递减，不足 100 股放弃）；卖出 = 全部可用或固定股数。
- 费用：佣金 = max(成交额×佣金率, 最低佣金)；印花税 = 成交额×印花税率（仅卖出）；过户费 = 成交额×过户费率；滑点：买入价 ×(1+滑点)，卖出价 ×(1−滑点)。

**账本与排行榜**
- 实时模拟：由实时策略信号驱动成交；回放账本：由「盘点数据」回放生成。
- 量化策略实时排行榜：按总资产降序；「持仓金额」= 持仓市值，「可用金额」= 可用现金，「今日交易次数」= 当日成交笔数，「总交易次数」= 累计成交笔数。

**交易数据 / 系统日志**
- 系统日志：实时信号、真实成交（价格/数量）或未成交原因、系统事件。
- 交易数据：开启模拟交易后记录真实成交（实际价/量）；未开启时记录策略信号（1000 股、日K收盘价）。
- 盘点回放：用所选交易日前一日的日K + 当日分钟数据逐分钟回放，首次触发时刻记为交易时间。

**AI建议执行端规则（新增，详见「AI建议」页签）**
- 动态仓位（默认开启）：AI建议买入股数 = 账户权益 × 单笔基础仓位（默认10%）× 置信度因子 × 波动率因子 × 情绪因子，再受单股最大仓位（默认25%）与可用资金限制，按100股取整；其他策略不受影响，仍用固定买入股数。
- 情绪极端过滤（默认开启）：市场情绪综合分 ≤25 或 ≥80 暂停 AI 建议买入（只允许卖出/减仓）；25~35 或 75~80 买入仓位打5折。
- 反向信号冷却（默认60分钟）：同一股票最近成交方向与当前信号相反且未过冷却时间时跳过，避免来回反向。
- 每日最大交易次数（默认10次）：当日 AI建议策略成交笔数达到上限后不再开新仓/交易。
- 止损/止盈/时间止损：AI建议买入成交后记录建议的止损价/压力位/周期；盘中跌破止损价自动卖出全部可用，达到压力位按比例（默认50%）部分止盈并上移止损保本，超过 horizon 周期到期平仓（可关闭）。
- 过期与漂移校验：建议生成时记录参考价，执行时现价偏离参考价超过阈值（默认3%）、或买入建议已跌破止损/失效价则跳过；建议有效期默认2×请求间隔（至少60分钟）。
- risk_flags 执行端硬约束：高等级风险（ST/退市、立案处罚、停牌、业绩预亏/下修）禁止买入，其他风险（减持/解禁、连续涨停高位/炸板、流动性不足、重大事件不确定、高波动、数据缺失）买入仓位减半。
- 账户级风控（默认）：总仓位上限80%；单行业仓位≤30%且最多3只；单概念仓位≤40%且最多4只（过滤宽泛概念）；账户自权益峰值回撤≥10%暂停开仓；当日亏损≥5%暂停开仓；连续亏损≥3笔冷却120分钟，冷却后仓位×50%；风险收益比 (压力−现价)/(现价−止损) < 1.5 放弃买入。均可在高级参数调整或设0关闭。
- 回放账本跳过 AI建议；实时账本仍遵循涨停无法买入、跌停无法卖出、T+1。
- 展示：AI建议持仓表新增「止损价/止盈价/建议周期/距止损%」列；AI分析页显示「AI风控触发记录」和「AI风控执行统计」；系统日志记录 AI 建议被拦截原因（同一原因5分钟内节流）。
- AI建议账户新增「AI账户资金曲线与基准对比」：净值曲线（AI账户 / 沪深300 / 自选等权）、区间收益、最大回撤、年化夏普、已平仓胜率、盈亏比、累计换手率、手续费占比/合计，以及按行情状态（情绪分档）归因表。
"""
        )

    with tab_strategy:
        st.markdown(
            """
所有策略均基于日K计算，比较**最后两根K线**的指标交叉，仅在命中时输出买/卖信号；实时信号只在 A 股交易时段产生。

| 策略 | 买入 | 卖出 | 反映 |
|---|---|---|---|
| 双均线交叉 | MA5 上穿 MA10 | MA5 下穿 MA10 | 短期趋势反转 |
| MACD 金叉死叉 | DIF 上穿 DEA | DIF 下穿 DEA | 中期动能变化 |
| RSI 超买超卖 | RSI(14) 下穿 30 | RSI(14) 上穿 70 | 超买超卖反转 |
| 布林带突破 | 收盘上穿 20日上轨(±2σ) | 下穿下轨 | 波动突破 |
| 动量轮动 | 20日涨跌幅上穿 +5% | 下穿 −5% | 趋势动量 |
| 均值回归 | 20日 Z-Score 下穿 −2 | 上穿 +2 | 偏离均值回归 |
| 网格交易 | 跌破 20日均线−3% | 升破 20日均线+3% | 震荡区间波动 |
| 海龟交易法则 | 突破前 20日最高 | 跌破前 10日最低 | 趋势突破 |
| 量价背离 | 创新低且 5日均量<20日均量 | 创新高且缩量 | 量价背离 |
| 多因子选股 | 综合评分上穿 +0.05 | 下穿 −0.05 | 动量−2×波动率 |
| 趋势跟踪 | 收盘上穿 60日均线 | 下穿 60日均线 | 长期趋势 |
| 配对交易 | 60日 Z-Score 下穿 −2 | 上穿 +2 | 长周期偏离回归 |

**AI建议（例外，详见「AI建议」页签）**
- 不基于K线交叉，而是由后台任务定期请求 DeepSeek 对自选股给出结构化建议（买/卖/持有/观望、置信度、周期、支撑/压力/止损、风险标记、依据）。
- 仅交易时段、开启模拟交易且勾选「AI建议」时，按「请求间隔（默认60分钟）」请求；勾选资讯后出现新的重大公告/关键快讯会立即触发一次（10分钟冷却），并避开 9:30-9:35 与 14:57 后噪声窗口。
- 两阶段复核（默认开启）：第一轮给出建议，第二轮独立风控审校（仅对买/卖）按红线否决买入或下调置信度，可开关。
- 只有方向为买/卖且 `confidence ≥ 阈值（默认0.6）` 才触发交易；执行端含情绪极端过滤、反向信号冷却、每日最大交易次数、单股最大仓位与动态仓位。
- 参数在「AI分析」页的「AI建议策略设置」里调整；**回放账本跳过该策略**（AI建议是当下生成的，无法用于历史回放）。
"""
        )


    with tab_ai:
        st.markdown(
            """
## AI分析与 AI建议策略指标说明

### 一、两条使用路径
- **手动 AI分析（AI分析页）**：勾选自选股后点击「AI分析」，后台汇总大盘/个股/资金/技术/估值/基本面/事件素材，调用 DeepSeek 生成分析报告；开启两阶段时再追加「第二阶段复核（审校意见）」。
- **AI建议策略（模拟盘）**：交易时段 + 开启模拟交易 + 勾选「AI建议」时，按请求间隔（默认60分钟）后台请求 DeepSeek，输出结构化买卖建议并驱动实时模拟盘；**回放账本跳过该策略**。
- **事件驱动重算**：勾选「结合资讯」时，若自选股出现新的重大公告或关键快讯，不等间隔立即触发一次 AI建议（10分钟冷却）；触发与请求避开 9:30-9:35 开盘与 14:57 后尾盘噪声窗口。
- **两阶段复核（默认开启，可关闭）**：
  - 手动分析：第二阶段审校对照原始数据挑错、核对结构与风险红线并给出修正结论；
  - AI建议：只对「买/卖」建议调用独立风控审校（Risk Manager），持有/观望不调用，节省耗时与成本。

### 二、输入指标（AI分析素材）
#### 1. 大盘与市场环境
- 指数：A股主要指数、全球主要指数、港股指数、黄金/白银/原油/天然气/铜等主要物资。
- 涨跌家数与成交额：沪深京涨跌平家数；两市总成交额、较前日增减、较5日均/20日均、**近20日分位**（今日成交额在近20日中的相对位置）。
- 涨跌停情绪：涨停/跌停/炸板家数、炸板率、**最高连板**、**晋级率**（昨日涨停今日继续涨停占比）、**昨日涨停今日平均涨跌**；个股若命中涨停/炸板/跌停池，还会给出连板数、封板资金、炸板次数、涨停统计与所属行业。
- 资金与板块：市场主力/分级资金、沪深港通、行业涨跌前5/后5、科技主要板块涨跌幅与净流入。
- **市场情绪综合分（0~100）**：涨跌家数40 + 涨跌停30 + 成交额20 + 主力资金10；分档：情绪高涨(≥75)/偏乐观(≥60)/中性(≥40)/偏谨慎(≥25)/情绪低迷(<25)。
- **每日大盘/板块快照**：每个交易日保存情绪分、涨跌家数、涨跌停/炸板/连板/晋级率、成交额、主力净流入、指数收盘与行业板块快照；据此计算情绪分/最高连板/成交额近20日与近60日分位、板块连续净流入天数（历史快照不足时显示 --）。

#### 2. 个股实时、量能与盘中特征
- 实时：最新价、涨跌幅、昨收、今开、最高、最低；成交量、量比、换手率、今日量/5日均量、较前日量、成交额。
- **盘中特征**：分时均价（VWAP）及现价相对VWAP偏离、5/15/30分钟动量、开盘30分钟涨跌与成交额占比、近30分钟量价关系（价涨量增/价涨量缩(背离)/价跌量增/价跌量缩/量平）。
- 资金：净流入(全部)、主力净流入、主力净占比。
- 估值：总市值、PE(TTM)、PB。

#### 3. 技术面与结构特征
- 指标数值：RSI(14)、MACD(12,26,9) 的 DIF/DEA/柱、BOLL(20,2) 上下轨。
- 均线与周线：MA5/10/20/60、短期多空排列、站上/跌破 MA20/MA60；**周线趋势**（周收盘与5/10周均线关系、近4周涨跌幅）。
- 区间与波动：近60日最高/最低、距高低点百分比、20日年化波动率。
- **关键价位**：前20/60日高/低、今日高/低、ATR(14) 及其占收盘价百分比、近20日未回补缺口、最近支撑/压力参考（MA20/MA60与区间高低点）。
- 相对强弱：相对沪深300 近5/20日超额；相对同花顺行业指数（多板块等权）近5/20日超额。
- 策略共识：12个技术策略（不含AI建议）当日买/卖信号数量与名单。
- 近5个交易日走势与涨跌停明细。

#### 4. 基本面、席位与事件
- 财务摘要：最新报告期营收同比、净利同比、毛利率、ROE、销售净利率、资产负债率、基本EPS。
- 龙虎榜：近15日上榜原因、净买额、解读，以及机构席位买/卖家数与机构净买额（无机构席位视为偏游资）。
- 融资融券：最近两个有数据交易日融资余额、较前日变化、融资买入额、融券余额（深市有）。
- 业绩预告：预告类型、变动幅度、预测指标、公告日期、原因。
- 股东户数：最新截止日户数、较上次增减比例、户均持股市值。
- 限售解禁：未来180日内（含近30日）最多3笔解禁日期、数量、占流通市值比例、类型。
- 概念与排名：概念板块归属；行业/概念内**当日涨跌幅排名**与优于同行百分比；**行业/概念 5/20日强度**（同花顺行业/概念指数近5/20日涨跌幅、连续上涨天数、板块资金连续净流入天数）及个股相对行业/概念指数5/20日超额（概念名自动匹配同花顺概念，匹配不到则跳过）。
- 资讯与事件（需勾选「结合资讯」）：公司公告、个股/行业新闻、宏观/地缘/突发快讯、事件→板块规则匹配、资讯情绪分；同时输出规则风险标记（ST/退市风险、连续涨停高位、炸板/跌停、营收或净利同比大幅下滑等）。
- 规则化公告风险扫描（始终执行，不依赖「结合资讯」）：对近7日已缓存公告按关键词（立案、处罚、减持、解禁、预亏、下修、退市/ST、问询/关注函/监管函、诉讼仲裁、商誉/减值、质押、冻结、失信、停牌、信息披露违规）扫描生成 `rule_risk_flags`，写入个股上下文并随 AI建议落盘；执行端与模型 `risk_flags` 合并做硬约束（高等级禁止买入、其他仓位减半）。

#### 5. 数据缺失与可靠性
- 数据超时/失败/缓存未就绪时，上下文末尾有「数据缺失/降级」标记；提示词要求模型不得臆测，关键数据缺失时降低置信度或倾向持有/观望。
- 系统累计统计各数据源的成功/失败/超时次数，并在提示词附带「数据源可靠性（累计）」失败率摘要。
- 上下文按优先级裁剪：持仓/价格/量能/资金/技术/相对强弱/风险事件优先保留，概念/龙虎榜/融资融券/财务细节等在超长时后置或裁剪。

### 三、置信度（confidence）与结构化字段
**置信度是什么**
- 模型对本次结论/操作方向的 **0~1 主观把握度**，不是严格的统计概率，也不是保证收益的胜率。
- 提示词要求按证据清单权衡：趋势、量能、资金、相对强弱、事件催化、风险项；关键数据缺失或出现风控红线时应降低。
- AI建议设置中 `置信度阈值` 默认 **0.6**：只有 `action` 为买/卖且 `confidence ≥ 阈值` 才会触发交易信号；持有/观望即使置信度高也不交易。
- 第二阶段风控审校可下调置信度（如命中风险项下调0.1~0.2；买入命中红线改为持有/观望且 `confidence ≤ 0.5`）。
- 动态仓位使用置信度：从阈值附近约0.5倍基础仓位，线性升到 confidence=1.0 时约1.5倍。
- 命中率统计按置信度分桶（<0.6 / 0.6-0.7 / 0.7-0.8 / ≥0.8）对比实际胜率，用于校准阈值。

**AI建议输出 JSON 字段**
| 字段 | 含义 |
|---|---|
| `action` | 买 / 卖 / 持有 / 观望 |
| `confidence` | 0~1 置信度（主观把握度） |
| `horizon` | 适用周期：T+1 / T+3 / T+5 |
| `reason` | 简明结论理由 |
| `support` / `resistance` | 支撑价 / 压力价（可为 null） |
| `stop_loss` | 失效/止损价（可为 null） |
| `risk_flags` | 风险标签列表：立案调查、减持、解禁、业绩预亏、ST/退市风险、连续涨停高位、流动性不足、重大事件不确定、高波动、数据缺失等 |
| `evidence` | 关键数据依据列表（引用量比、MACD、相对强弱、公告等） |

- 手动 AI分析采用固定结构：结论（加仓/持有/减仓/观望）+ 置信度 + 适用周期、依据（引用数据数值）、关键价位（支撑/压力/失效条件）、风险点与风险标记、免责声明；并附第二阶段复核意见。

### 四、AI建议执行端规则（风控）
- **情绪极端过滤**（默认开启）：市场情绪分 ≤25 或 ≥80 暂停买入（只允许卖出/减仓）；25~35 或 75~80 买入仓位打5折。
- **反向信号冷却**（默认60分钟）：同一股票最近成交方向与当前信号相反且未过冷却时间时跳过，避免频繁反向。
- **每日最大交易次数**（默认10次）：当日 AI建议策略成交笔数达到上限后不再新增交易。
- **单股最大仓位**（默认25%）：按账户总权益计算现有持仓市值，剩余空间不足100股则跳过买入。
- **动态仓位**（默认开启）：目标买入金额 = 账户权益 × 单笔基础仓位（默认10%）× 置信度因子（0.4~1.5）× 波动率因子（35%/20日年化波动率，限制0.4~1.2）× 情绪因子（1.0或0.5）× 风险因子（1.0或0.5）；再受单股最大仓位剩余空间与可用资金98%限制，按100股向下取整。
- **止损/失效价自动执行**（默认开启）：买入成交后把建议的 `stop_loss`（缺失时用 `support`）写入持仓；盘中最新价 ≤ 止损价 → 自动卖出全部可用股数；若达到 `resistance` 压力位 → 按止盈比例（默认50%）部分止盈，并把止损上移到成本价保本；超过 `horizon`（T+1/T+3/T+5）仍持有 → 到期时间止损（可关闭）。
- **过期与价格漂移校验**（默认开启）：建议生成时记录参考价；执行时若现价相对参考价偏离超过阈值（默认3%）或买入建议已跌破止损/失效价 → 跳过该信号；建议有效期默认为 2×请求间隔（至少60分钟，可配置）。
- **risk_flags 执行端硬约束**（默认开启）：命中 ST/退市、立案/处罚、停牌、业绩预亏/下修等 → 禁止买入；大额减持/解禁、连续涨停高位/炸板、流动性不足、重大事件不确定、高波动、数据缺失等 → 买入仓位减半（可关闭）。规则化公告扫描现在支持否定词/状态过滤（如“不减持”“解除质押”“撤销风险警示”不误报），并在执行时实时合并最新公告风险标签；命中高等级风险时可选 Webhook 通知。
- **风险预算仓位**（默认单笔风险 1%）：买入股数同时受 `账户权益×单笔风险% ÷ (现价−止损价)` 约束（止损有效时），取与动态仓位的较小值；止损距离过大导致不足100股时放弃买入。
- **候选买入排序**：资金/仓位受限时，AI 买入候选按「置信度 × 风险收益比 × 行业/概念强度 × 风险扣分」降序执行，卖出优先于买入。
- **行业/概念强度接入执行**：买入标的所在行业或具体概念近5日与近20日强度双弱 → 买入仓位减半（需相应强度数据已缓存）；强势行业/概念在候选排序中加分。
- **账户级风控**（默认开启，阈值可在高级参数调整，0可关闭）：
  - 总仓位上限 80%：持仓总市值+新买入不得超过账户权益的80%；
  - 行业集中度：单一行业持仓市值 ≤ 30% 且最多持有 3 只；概念集中度：单一具体概念（过滤宽泛概念）≤ 40% 且最多 4 只；
  - 回撤熔断：当前权益较历史峰值回撤 ≥ 10% 暂停买入；当日亏损 ≥ 5% 暂停买入（卖出/风控减仓不受限）；
  - 连亏冷却：最近连续 3 笔卖出为亏损时，冷却 120 分钟内暂停买入；冷却结束后恢复交易但买入仓位 × 50%，直到出现盈利卖出重置连亏计数；
  - 风险收益比过滤：(压力位 − 现价) ÷ (现价 − 止损价) < 1.5 时放弃买入（止损/压力缺失时不做该过滤）。
- 交易规则仍遵循：A股 T+1、涨停无法买入/跌停无法卖出、同一策略+股票+方向+交易日只成交一次、交易费用与滑点。
- 手动 AI分析仅生成报告，不直接下单。

### 五、命中率统计与版本 A/B
- AI分析页「AI建议命中率统计」：基于落盘历史（`ai_signals_history.jsonl`）统计 T+1/T+5/T+20：
  - 命中率（买后上涨/卖后下跌为命中）、平均涨跌、相对沪深300方向超额；
  - MAE（最大不利回撤）/ MFE（最大有利浮盈，按方向）；
  - 分维度：置信度分桶、买卖方向、行情状态（情绪分档）、12技术策略共识一致/不一致、Prompt/模型/两阶段版本 A/B。
- 记录版本字段：`prompt_version`、`model`、`two_stage`，用于对比不同提示词/模型/是否两阶段的效果。
- 未来交易日不足的样本自动跳过；样本量小时统计仅供参考。

### 六、Temperature / 自适应采样 / 成本与进度
- **Temperature**：手动分析默认 0.5，AI建议默认 0.2（可在「执行端风控与仓位参数（高级）→ 采样与成本控制」调整）。
- **自适应多次采样一致性**：高置信度（阈值+带宽以上）直接通过、低于阈值不采样；仅对置信度在 `[阈值, 阈值+带宽]` 的临界买/卖建议二次独立采样——方向一致则取均值；不一致时再采样第三次做 3 次多数投票，多数不一致则降级为持有/观望、置信度≤0.5 并标注「多次采样分歧」；带宽可在高级参数调整。
- **成本统计**：每次 DeepSeek 调用记录用途、模型、输入/输出 tokens、耗时与预估费用（按配置单价计算）；AI分析页显示今日调用次数/输入输出 tokens/预估费用/平均耗时及最近调用记录；可设置每日调用上限与预算，超限时暂停调用并报错。
- **耗时显示**：手动分析结果与最近一次 AI建议下方显示生成耗时、一致性采样耗时、风控复核耗时与总耗时。
- **分析阶段进度**：手动 AI分析进行中实时显示当前阶段（准备行情数据 → 构建大盘/个股素材 → 抓取资讯 → 生成分析阶段1 → 第二阶段复核）与已用时。
- **置信度校准 / 版本 A/B**：命中的置信度分桶显示 Wilson 95% 置信区间与样本充足性，并给出阈值调整建议；Prompt/模型/两阶段版本按 T+5 命中率对比，样本足够时给出最高版本建议。
- **自动复盘反馈**：AI分析/AI建议提示词会自动附带近期建议常见风险标签、多次采样分歧次数、风控出场类型与已实现盈亏摘要（不塞原始案例）。
- **API Key 安全**：读取优先级为 环境变量 DEEPSEEK_API_KEY > 系统钥匙串(keyring) > ai_config.json；安装 keyring 后保存 Key 不再写入明文配置。
- **通知 / 健康看板 / 日志维护**：支持 Webhook（企业微信/钉钉/Server酱/通用 JSON）通知 AI建议更新、风控触发、回撤/连亏/规则风险拦截和调用限额；AI分析页显示数据源健康状态；JSONL 日志超 2MB 自动保留最近 2000 行。

### 七、在 AI分析页哪里看
- **最近一次 AI建议**：结构化表格（方向/置信度/周期/支撑/压力/止损/风险标记/依据/理由）及生成时间、版本、参考资讯条数。
- **分析素材预览**：勾选后展开查看所选股票的周线趋势、关键价位/ATR/缺口、行业与概念排名、龙虎榜机构席位、业绩预告/股东户数/解禁。
- **AI建议命中率统计**：总体及分维度表格。
- **AI风控执行统计**：自动止损/止盈/到期的触发次数、成交笔数、合计已实现盈亏、盈利笔数占比与类型分布。
- **AI风控触发记录**：折叠区展示最近30条止损/止盈/到期触发记录（价格、股数、成交/未成交原因、已实现盈亏）。
- 模拟盘 AI建议账户的持仓表显示「止损价 / 止盈价 / 建议周期 / 距止损%」；系统日志会记录 AI 建议被拦截原因（价格偏离、risk_flags 禁止/减半、情绪极端、冷却、日上限、仓位不足等，同一原因5分钟内节流）。
- 参数在「AI建议策略设置」及「执行端风控与仓位参数（高级）」中调整。

> 说明：以上分析与建议均由模型依据给定数据生成，可能存在误差，仅供研究与模拟盘测试参考，不构成投资建议。
"""
        )


if __name__ == "__main__":
    navigation = st.navigation([
        st.Page(page_market, title="股市行情", icon=":material/candlestick_chart:", default=True),
        st.Page(page_trends, title="市场走势", icon=":material/show_chart:"),
        st.Page(page_paper, title="模拟盘", icon=":material/account_balance_wallet:"),
        st.Page(page_ai, title="AI分析", icon=":material/smart_toy:"),
        st.Page(page_help, title="帮助", icon=":material/help_outline:"),
    ])
    navigation.run()
