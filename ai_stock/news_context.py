"""AI 资讯上下文（阶段1-3）：个股新闻、宏观/突发快讯、公司公告、行业映射、事件与情绪。

- 阶段1：个股新闻（东财）+ 宏观/突发快讯（财联社优先/新浪兜底，关键词过滤）
- 阶段2：公司公告按日缓存（东财全量，后台抓取，按代码/重要类型过滤）
- 阶段3：股票→行业映射（新浪行业，后台缓存 + 名称关键词兜底）、事件→板块规则、情绪打分
- 所有外部请求失败均静默降级，不阻塞主流程。
"""

import datetime as dt
import html
import json
import os
import re
import threading
import time
from pathlib import Path

import akshare as ak
import pandas as pd
import streamlit as st

_BASE = Path(__file__).resolve().parent
NOTICE_CACHE_DIR = Path(os.environ.get("AI_NOTICE_CACHE_DIR", _BASE / "notice_cache"))
INDUSTRY_CACHE_FILE = Path(os.environ.get("AI_INDUSTRY_CACHE", _BASE / "industry_map.json"))

GLOBAL_EVENT_KEYWORDS = (
    "战争", "冲突", "袭击", "导弹", "军事", "停火", "谈判", "制裁", "封锁",
    "出口管制", "关税", "地缘", "反垄断", "监管", "政策", "补贴",
    "降准", "降息", "加息", "LPR", "美联储", "CPI", "PMI", "GDP", "财政", "专项债",
    "稀土", "芯片", "半导体", "原油", "OPEC", "能源", "汇率", "人民币", "美债", "国债",
)

IMPORTANT_NOTICE_KEYWORDS = (
    "业绩", "预告", "快报", "回购", "减持", "增持", "重组", "并购", "收购", "中标",
    "合同", "订单", "诉讼", "仲裁", "停牌", "复牌", "分红", "分配", "配股", "定增",
    "可转债", "质押", "问询", "立案", "处罚", "退市", "风险提示", "董事会", "股东大会",
    "关联交易", "担保", "投资", "产能", "签约",
)

POSITIVE_WORDS = (
    "利好", "增长", "预增", "扭亏", "盈利", "中标", "签约", "回购", "增持", "分红",
    "突破", "超预期", "获批", "投产", "涨价", "提价", "降准", "降息", "补贴", "减税",
    "订单", "扩产", "合作",
)
NEGATIVE_WORDS = (
    "利空", "亏损", "预亏", "下滑", "减持", "处罚", "立案", "诉讼", "仲裁", "退市",
    "风险", "停产", "召回", "制裁", "关税", "冲突", "战争", "袭击", "大跌", "暴跌",
    "违规", "问询", "冻结", "质押", "爆雷", "失败",
)

# 事件 → 板块规则（benefit 受益方向 / pressured 承压方向）
SECTOR_EVENT_RULES = (
    {
        "tag": "地缘/战争",
        "keywords": ("战争", "冲突", "袭击", "导弹", "军事", "停火", "地缘", "封锁", "美军"),
        "benefit": ("黄金", "原油", "石油", "油气", "军工", "航天", "航运", "港口", "有色"),
        "pressured": ("航空", "旅游", "消费", "出口"),
    },
    {
        "tag": "制裁/出口管制/关税",
        "keywords": ("制裁", "出口管制", "关税", "反倾销", "实体清单", "禁令"),
        "benefit": ("半导体", "芯片", "国产替代", "稀土", "军工", "信创", "软件"),
        "pressured": ("消费电子", "出口", "光伏", "家电", "汽车零部件"),
    },
    {
        "tag": "货币宽松",
        "keywords": ("降准", "降息", "LPR", "专项债", "宽松"),
        "benefit": ("银行", "地产", "房地产", "券商", "证券", "基建", "建筑"),
        "pressured": (),
    },
    {
        "tag": "紧缩/利率上行",
        "keywords": ("加息", "美联储", "美债", "收益率上升"),
        "benefit": ("黄金", "银行"),
        "pressured": ("科技", "半导体", "成长", "医药", "软件"),
    },
    {
        "tag": "能源价格",
        "keywords": ("原油", "OPEC", "天然气", "油价", "能源"),
        "benefit": ("石油", "油气", "油服", "煤炭", "油运"),
        "pressured": ("航空", "化工", "物流"),
    },
    {
        "tag": "资源品/稀土",
        "keywords": ("稀土", "小金属", "锂", "钴", "铜", "镍"),
        "benefit": ("稀土", "有色", "小金属", "资源"),
        "pressured": (),
    },
)

# 名称关键词 → 行业（行业映射缓存不可用时的兜底）
INDUSTRY_KEYWORD_RULES = (
    ("半导体", ("半导体", "芯片", "集成电路", "微电子", "晶圆", "封测")),
    ("软件/信创", ("软件", "信息", "数据", "云", "人工智能", "网络", "安全")),
    ("通信/算力", ("通信", "5G", "光模块", "光纤", "运营商", "算力", "服务器")),
    ("消费电子", ("电子", "光学", "面板", "声学", "精密")),
    ("医药生物", ("医药", "药业", "生物", "医疗", "制药", "疫苗", "器械")),
    ("银行", ("银行",)),
    ("非银金融", ("证券", "保险", "信托", "期货", "金融")),
    ("白酒/食品饮料", ("酒", "食品", "饮料", "乳", "调味")),
    ("能源/煤炭/石油", ("煤", "石油", "油气", "天然气", "能源", "油服")),
    ("有色金属/稀土", ("有色", "黄金", "稀土", "锂", "钴", "铜", "铝", "钢")),
    ("电力设备/新能源", ("电力", "电网", "光伏", "风电", "储能", "电池", "锂电", "电气")),
    ("汽车", ("汽车", "整车", "零部件", "轮胎")),
    ("军工", ("军工", "航天", "兵器", "船舶", "国防")),
    ("房地产/建筑", ("地产", "房地产", "建筑", "建材", "水泥", "装修")),
    ("机械/设备", ("机械", "设备", "重工", "工程", "机床")),
    ("化工", ("化工", "化学", "材料", "塑料", "橡胶", "化纤")),
    ("交通运输", ("航运", "港口", "物流", "铁路", "公路", "机场", "航空", "运输")),
    ("农林牧渔", ("农业", "种业", "养殖", "饲料", "渔", "林")),
    ("传媒/游戏", ("传媒", "游戏", "影视", "文化", "出版", "广告")),
    ("家电", ("家电", "电器", "空调", "厨电")),
    ("纺织/服装", ("纺织", "服装", "鞋", "家纺")),
    ("商贸零售", ("零售", "商贸", "百货", "超市", "电商")),
)


def _clean(text, limit: int) -> str:
    s = html.unescape(str(text or ""))
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


def _call_with_timeout(fn, timeout: float, default=None):
    """在守护子线程执行 fn，超时/异常返回 default，避免网络调用无限阻塞。"""
    result = {"done": False, "value": default}

    def target():
        try:
            result["value"] = fn()
        except Exception:
            result["value"] = default
        result["done"] = True

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout)
    return result["value"] if result["done"] else default


def _parse_ts(value) -> dt.datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return pd.to_datetime(text).to_pydatetime()
    except Exception:
        return None


# ---------------------------------------------------------------- 阶段1：新闻 / 快讯

@st.cache_data(ttl=600, show_spinner=False)
def get_stock_news(code: str, limit: int = 8, hours: int = 48) -> list:
    """个股/行业新闻（东财）。返回 [{title, summary, time, source}]，按时间过滤/截断。"""
    df = _call_with_timeout(lambda: ak.stock_news_em(symbol=str(code)), 15, None)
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
    return [{k: x[k] for k in ("title", "summary", "time", "source")} for x in chosen[:limit]]


def _fetch_cls_flashes() -> list:
    """财联社电报；字段 标题/内容/发布日期/发布时间。"""
    df = _call_with_timeout(lambda: ak.stock_info_global_cls(symbol="全部"), 15, None)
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
    df = _call_with_timeout(lambda: ak.stock_info_global_sina(), 15, None)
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


# ---------------------------------------------------------------- 阶段2：公告（按日缓存）

_NOTICE_LOCK = threading.Lock()
_NOTICE_FETCHING: set = set()
_NOTICE_FAIL_TS: dict = {}


def _notice_path(date_str: str) -> Path:
    return NOTICE_CACHE_DIR / f"notices_{date_str.replace('-', '')}.json"


def _today_str() -> str:
    return dt.date.today().strftime("%Y-%m-%d")


def ensure_notice_cache_async(date_str: str | None = None) -> bool:
    """若当日公告缓存缺失/过旧，后台抓取全量公告并落盘（不阻塞调用方）。"""
    date_str = date_str or _today_str()
    path = _notice_path(date_str)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if time.time() - float(data.get("fetched_ts") or 0) < 7200:
                return False
        except Exception:
            pass
    if time.time() - float(_NOTICE_FAIL_TS.get(date_str, 0) or 0) < 600:
        return False
    with _NOTICE_LOCK:
        if date_str in _NOTICE_FETCHING:
            return False
        _NOTICE_FETCHING.add(date_str)

    def worker():
        try:
            rows = []
            df = _call_with_timeout(
                lambda: ak.stock_notice_report(
                    symbol="全部", date=date_str.replace("-", "")
                ),
                150,
                None,
            )
            if df is None:
                _NOTICE_FAIL_TS[date_str] = time.time()
                return
            if not df.empty:
                for _, r in df.iterrows():
                    code = str(r.get("代码") or "").strip().zfill(6)
                    if not code or code == "000000":
                        continue
                    rows.append({
                        "code": code,
                        "name": _clean(r.get("名称"), 20),
                        "title": _clean(r.get("公告标题"), 100),
                        "type": _clean(r.get("公告类型"), 30),
                        "date": str(r.get("公告日期") or date_str),
                        "url": str(r.get("网址") or ""),
                    })
            try:
                NOTICE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(
                    json.dumps(
                        {"date": date_str, "fetched_ts": time.time(), "rows": rows},
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                os.replace(tmp, path)
            except Exception:
                pass
        finally:
            with _NOTICE_LOCK:
                _NOTICE_FETCHING.discard(date_str)

    threading.Thread(target=worker, daemon=True).start()
    return True


def get_announcements(code: str, days: int = 7, limit: int = 8) -> list:
    """按代码读取近 days 日已缓存的公司公告；重要类型优先、按日期降序。"""
    code = str(code).strip().zfill(6)
    today = dt.date.today()
    rows = []
    for i in range(days):
        d = (today - dt.timedelta(days=i)).strftime("%Y-%m-%d")
        path = _notice_path(d)
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            for r in data.get("rows") or []:
                if str(r.get("code", "")).zfill(6) == code:
                    rows.append(r)
        except Exception:
            continue
    if not rows:
        return []
    seen = set()
    uniq = []
    for r in rows:
        key = (r.get("title", "")[:40], str(r.get("date", "")))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(r)

    def _important(r):
        text = f"{r.get('type', '')} {r.get('title', '')}"
        return 1 if any(k in text for k in IMPORTANT_NOTICE_KEYWORDS) else 0

    uniq.sort(
        key=lambda r: (_important(r), str(r.get("date", ""))), reverse=True
    )
    return uniq[:limit]


def build_announcements_text(code: str, name: str = "") -> str:
    try:
        ensure_notice_cache_async()
    except Exception:
        pass
    anns = get_announcements(code)
    head = f"【公司公告（{name or code}，近7日已缓存）】"
    if not anns:
        if not _notice_path(_today_str()).exists():
            return head + "\n当日公告缓存准备中（后台抓取），暂无可用公告。"
        return head + "\n暂无可用公告。"
    lines = [head]
    for i, r in enumerate(anns, start=1):
        typ = f"（{r.get('type', '')}）" if r.get("type") else ""
        lines.append(f"{i}. [{r.get('date', '')}] {r.get('title', '')}{typ}")
    return "\n".join(lines)[:1800]


# ---------------------------------------------------------------- 阶段3：行业映射 / 事件 / 情绪

_INDUSTRY_LOCK = threading.Lock()
_INDUSTRY_FETCHING = {"flag": False}


def _load_industry_cache() -> dict:
    try:
        data = json.loads(INDUSTRY_CACHE_FILE.read_text(encoding="utf-8"))
        if time.time() - float(data.get("fetched_ts") or 0) < 7 * 86400:
            m = data.get("map") or {}
            return m if isinstance(m, dict) else {}
    except Exception:
        pass
    return {}


def ensure_industry_map_async() -> None:
    """若行业映射缓存缺失/过旧，后台用新浪行业成分构建 股票代码→行业 并落盘。"""
    if _load_industry_cache():
        return
    with _INDUSTRY_LOCK:
        if _INDUSTRY_FETCHING["flag"]:
            return
        _INDUSTRY_FETCHING["flag"] = True

    def worker():
        try:
            mapping = {}
            labels = []
            lb_to_name = {}
            try:
                spot = _call_with_timeout(
                    lambda: ak.stock_sector_spot(indicator="新浪行业"), 25, None
                )
                if spot is not None and not spot.empty and "label" in spot.columns:
                    labels = [str(x) for x in spot["label"].tolist()]
                    if "板块" in spot.columns:
                        lb_to_name = dict(
                            zip(spot["label"].astype(str), spot["板块"].astype(str))
                        )
            except Exception:
                labels = []
            for lb in labels:
                try:
                    d = _call_with_timeout(
                        lambda lb=lb: ak.stock_sector_detail(sector=lb), 10, None
                    )
                    if d is None or d.empty:
                        continue
                    sector_name = lb_to_name.get(lb, lb)
                    for _, r in d.iterrows():
                        code = str(r.get("code") or "").strip().zfill(6)
                        if code and code != "000000":
                            mapping[code] = sector_name
                except Exception:
                    continue
            if mapping:
                try:
                    tmp = INDUSTRY_CACHE_FILE.with_suffix(".tmp")
                    tmp.write_text(
                        json.dumps(
                            {"fetched_ts": time.time(), "map": mapping},
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    os.replace(tmp, INDUSTRY_CACHE_FILE)
                except Exception:
                    pass
        finally:
            with _INDUSTRY_LOCK:
                _INDUSTRY_FETCHING["flag"] = False

    threading.Thread(target=worker, daemon=True).start()


def get_stock_industry(code: str, name: str = "") -> str:
    """股票所属行业：新浪行业缓存优先，名称关键词兜底。"""
    mapping = _load_industry_cache()
    ind = mapping.get(str(code).strip().zfill(6))
    if ind:
        return str(ind)
    text = str(name or "")
    for ind_name, kws in INDUSTRY_KEYWORD_RULES:
        if any(k in text for k in kws):
            return ind_name
    return "未知行业"


def score_sentiment(texts) -> dict:
    """简单规则情绪打分：利好/利空关键词计数差。"""
    blob = " ".join(str(t or "") for t in texts)
    pos = sum(1 for w in POSITIVE_WORDS if w in blob)
    neg = sum(1 for w in NEGATIVE_WORDS if w in blob)
    score = pos - neg
    label = "偏正面" if score > 0 else ("偏负面" if score < 0 else "中性")
    return {"score": score, "pos": pos, "neg": neg, "label": label}


def build_event_impact_text(code: str, name: str = "") -> str:
    """结合行业归属、快讯/新闻中的事件规则与情绪分给出事件影响提示。"""
    industry = get_stock_industry(code, name)
    flashes = get_global_flashes()
    news = get_stock_news(code)
    texts = [f"{x.get('title', '')} {x.get('summary', '')}" for x in flashes] + [
        f"{x.get('title', '')} {x.get('summary', '')}" for x in news
    ]
    blob = " ".join(texts)
    lines = [
        "【行业与事件影响】",
        f"- 所属行业（新浪行业映射/名称推断，仅供参考）：{industry}",
    ]
    matched_any = False
    for rule in SECTOR_EVENT_RULES:
        if not any(k in blob for k in rule["keywords"]):
            continue
        matched_any = True
        benefit = list(rule.get("benefit", ()))
        pressured = list(rule.get("pressured", ()))
        rel = "间接/情绪影响"
        if any(b in industry or b in str(name) for b in benefit):
            rel = "可能偏受益"
        elif any(p in industry or p in str(name) for p in pressured):
            rel = "可能偏承压"
        lines.append(
            f"- 触发事件「{rule['tag']}」：直接受益方向 "
            f"{('、'.join(benefit) or '无')}；承压方向 "
            f"{('、'.join(pressured) or '无')} → 与当前行业[{industry}]关系：{rel}"
        )
    if not matched_any:
        lines.append("- 近期快讯/新闻未命中预置事件规则。")
    sent = score_sentiment(texts)
    lines.append(
        f"- 资讯情绪分：{sent['label']}（{sent['score']:+d}；"
        f"利好词 {sent['pos']} 个，利空词 {sent['neg']} 个）"
    )
    return "\n".join(lines)[:1600]


def build_market_news_text() -> str:
    """大盘资讯上下文：全球快讯 + 快讯整体情绪。"""
    text = build_global_flash_text()
    flashes = get_global_flashes()
    if flashes:
        sent = score_sentiment(
            [f"{x.get('title', '')} {x.get('summary', '')}" for x in flashes]
        )
        text += f"\n（快讯整体情绪：{sent['label']}，{sent['score']:+d}）"
    return text


def build_stock_context(code: str, name: str = "") -> str:
    """单只股票完整资讯上下文：公告 + 个股新闻 + 行业/事件/情绪。"""
    parts = [
        build_announcements_text(code, name),
        build_stock_news_text(code, name),
        build_event_impact_text(code, name),
    ]
    return "\n\n".join(p for p in parts if p)


def collect_references(codes: list[str], name_map: dict | None = None) -> list:
    """收集本次分析用到的参考资讯条目（用于结果页展示）。"""
    refs = []
    for f in get_global_flashes():
        refs.append({
            "kind": "快讯", "code": "", "time": str(f.get("time", "")),
            "title": str(f.get("title", "")), "source": str(f.get("source", "")),
        })
    for code in codes:
        for n in get_stock_news(code):
            refs.append({
                "kind": "新闻", "code": code, "time": str(n.get("time", "")),
                "title": str(n.get("title", "")), "source": str(n.get("source", "")),
            })
        for a in get_announcements(code):
            refs.append({
                "kind": "公告", "code": code, "time": str(a.get("date", "")),
                "title": str(a.get("title", "")), "source": "公告",
            })
    return refs[:80]


def prefetch_caches() -> None:
    """预取当日公告与行业映射（后台线程，不阻塞）。"""
    try:
        ensure_notice_cache_async()
    except Exception:
        pass
    try:
        ensure_industry_map_async()
    except Exception:
        pass
