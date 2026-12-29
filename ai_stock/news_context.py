"""阶段1资讯上下文：个股新闻 + 宏观/突发快讯（财联社优先，新浪兜底）。

供 AI 分析/建议的提示拼接使用；失败静默降级，返回空/“暂无”。
"""

import datetime as dt
import html
import re

import akshare as ak
import pandas as pd
import streamlit as st

# 宏观 / 地缘 / 突发事件筛选关键词
GLOBAL_EVENT_KEYWORDS = (
    "战争", "冲突", "袭击", "导弹", "军事", "停火", "谈判", "制裁", "封锁",
    "出口管制", "关税", "地缘", "反垄断", "监管", "政策", "补贴",
    "降准", "降息", "加息", "LPR", "美联储", "CPI", "PMI", "GDP", "财政", "专项债",
    "稀土", "芯片", "半导体", "原油", "OPEC", "能源", "汇率", "人民币", "美债", "国债",
)


def _clean(text, limit: int) -> str:
    s = html.unescape(str(text or ""))
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


def _parse_ts(value) -> dt.datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return pd.to_datetime(text).to_pydatetime()
    except Exception:
        return None


@st.cache_data(ttl=600, show_spinner=False)
def get_stock_news(code: str, limit: int = 8, hours: int = 48) -> list:
    """个股/行业新闻（东财）。返回 [{title, summary, time, source}]，按时间过滤/截断。"""
    try:
        df = ak.stock_news_em(symbol=str(code))
    except Exception:
        return []
    if df is None or df.empty:
        return []
    now = dt.datetime.now()
    rows = []
    for _, r in df.iterrows():
        title = _clean(r.get("新闻标题"), 80)
        if not title:
            continue
        pub = str(r.get("发布时间") or "").strip()
        rows.append({
            "title": title,
            "summary": _clean(r.get("新闻内容"), 160),
            "time": pub,
            "source": _clean(r.get("文章来源"), 20),
            "ts": _parse_ts(pub),
        })
    if not rows:
        return []
    recent = [
        x for x in rows
        if x["ts"] is not None and (now - x["ts"]).total_seconds() <= hours * 3600
    ]
    chosen = recent if recent else rows
    out = []
    for x in chosen[:limit]:
        out.append({k: x[k] for k in ("title", "summary", "time", "source")})
    return out


def _fetch_cls_flashes() -> list:
    """财联社电报；字段 标题/内容/发布日期/发布时间。"""
    df = ak.stock_info_global_cls(symbol="全部")
    if df is None or df.empty:
        return []
    out = []
    for _, r in df.iterrows():
        title = _clean(r.get("标题"), 100)
        content = _clean(r.get("内容"), 140)
        if not title and not content:
            continue
        if not title:
            title = content[:60]
        pub = f"{r.get('发布日期') or ''} {r.get('发布时间') or ''}".strip()
        out.append({
            "title": title, "summary": content, "time": pub,
            "source": "财联社", "ts": _parse_ts(pub),
        })
    return out


def _fetch_sina_flashes() -> list:
    """新浪全球快讯（兜底）；字段 时间/内容。"""
    df = ak.stock_info_global_sina()
    if df is None or df.empty:
        return []
    out = []
    for _, r in df.iterrows():
        content = _clean(r.get("内容"), 160)
        if not content:
            continue
        pub = str(r.get("时间") or "").strip()
        out.append({
            "title": content[:60], "summary": content, "time": pub,
            "source": "新浪财经", "ts": _parse_ts(pub),
        })
    return out


@st.cache_data(ttl=600, show_spinner=False)
def get_global_flashes(limit: int = 10, hours: int = 24) -> list:
    """宏观/地缘/突发事件快讯：财联社优先、新浪兜底，关键词过滤 + 去重。"""
    rows = []
    for fetcher in (_fetch_cls_flashes, _fetch_sina_flashes):
        try:
            rows = fetcher()
        except Exception:
            rows = []
        if rows:
            break
    if not rows:
        return []
    now = dt.datetime.now()
    recent = [
        x for x in rows
        if x["ts"] is None or (now - x["ts"]).total_seconds() <= hours * 3600
    ]
    if not recent:
        recent = rows
    matched = [
        x for x in recent
        if any(k in (x["title"] + x["summary"]) for k in GLOBAL_EVENT_KEYWORDS)
    ]
    chosen = matched if matched else recent
    seen = set()
    out = []
    for x in chosen:
        key = x["title"][:30]
        if key in seen:
            continue
        seen.add(key)
        out.append({k: x[k] for k in ("title", "summary", "time", "source")})
        if len(out) >= limit:
            break
    return out


def build_stock_news_text(code: str, name: str = "") -> str:
    """组织单只股票的新闻上下文文本。"""
    news = get_stock_news(code)
    head = f"【个股/行业新闻（{name or code}，近48小时）】"
    if not news:
        return head + "\n暂无可用新闻资讯。"
    lines = [head]
    for i, item in enumerate(news, start=1):
        src = f"（{item['source']}）" if item.get("source") else ""
        lines.append(
            f"{i}. [{item['time']}] {item['title']}{src}：{item['summary']}"
        )
    return "\n".join(lines)[:2200]


def build_global_flash_text() -> str:
    """组织宏观/地缘/突发事件快讯上下文文本。"""
    flashes = get_global_flashes()
    head = "【宏观与突发事件快讯（近24小时，按关键词筛选）】"
    if not flashes:
        return head + "\n暂无可用快讯。"
    lines = [head]
    for i, item in enumerate(flashes, start=1):
        src = f"（{item['source']}）" if item.get("source") else ""
        lines.append(
            f"{i}. [{item['time']}] {item['title']}{src}：{item['summary']}"
        )
    return "\n".join(lines)[:2000]
