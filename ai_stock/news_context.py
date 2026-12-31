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
LHB_CACHE_FILE = Path(os.environ.get("AI_LHB_CACHE", _BASE / "lhb_cache.json"))
CONCEPT_CACHE_FILE = Path(os.environ.get("AI_CONCEPT_CACHE", _BASE / "concept_map.json"))
MARGIN_CACHE_FILE = Path(os.environ.get("AI_MARGIN_CACHE", _BASE / "margin_cache.json"))
EXTRAS_CACHE_FILE = Path(
    os.environ.get("AI_EXTRAS_CACHE", _BASE / "stock_extras_cache.json")
)
FORECAST_CACHE_FILE = Path(
    os.environ.get("AI_FORECAST_CACHE", _BASE / "forecast_cache.json")
)
SOURCE_STATS_FILE = Path(
    os.environ.get("AI_SOURCE_STATS_FILE", _BASE / "data_source_stats.json")
)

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


_SOURCE_STATS_LOCK = threading.Lock()


def _load_source_stats_file() -> dict:
    try:
        data = json.loads(SOURCE_STATS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def record_source_stat(source: str, status: str, error_text: str = "") -> None:
    """记录数据源调用结果：status=ok/fail/timeout（累计成功/失败/超时次数）。"""
    if not source:
        return
    try:
        with _SOURCE_STATS_LOCK:
            data = _load_source_stats_file()
            ent = data.setdefault(source, {"ok": 0, "fail": 0, "timeout": 0})
            ent[status] = int(ent.get(status, 0)) + 1
            ent["last_ts"] = time.time()
            if status != "ok":
                ent["last_error"] = str(error_text)[:120]
            try:
                tmp = SOURCE_STATS_FILE.with_suffix(".tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, SOURCE_STATS_FILE)
            except Exception:
                pass
    except Exception:
        pass


def get_source_stats() -> dict:
    with _SOURCE_STATS_LOCK:
        return _load_source_stats_file()


def build_data_quality_text(max_sources: int = 8) -> str:
    """汇总各数据源累计失败/超时率，供提示词标注数据降级。"""
    stats = get_source_stats()
    items = []
    for src, s in stats.items():
        ok = int(s.get("ok", 0))
        fail = int(s.get("fail", 0))
        to = int(s.get("timeout", 0))
        total = ok + fail + to
        if total < 2:
            continue
        bad = fail + to
        if bad <= 0:
            continue
        items.append((bad / total * 100, src, fail, to, total))
    if not items:
        return ""
    items.sort(reverse=True)
    parts = [
        f"{src} 失败率 {rate:.0f}%({fail}失败/{to}超时/{total}次)"
        for rate, src, fail, to, total in items[:max_sources]
    ]
    return "【数据源可靠性（累计）】\n" + "；".join(parts)


def _call_with_timeout(fn, timeout: float, default=None, source: str | None = None):
    """在守护子线程执行 fn，超时/异常返回 default；可选 source 记录失败/超时率。"""
    result = {"done": False, "value": default, "error": False, "err": ""}

    def target():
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
                record_source_stat(source, "timeout")
            elif result["error"]:
                record_source_stat(source, "fail", result.get("err", ""))
            else:
                record_source_stat(source, "ok")
        except Exception:
            pass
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
    df = _call_with_timeout(lambda: ak.stock_news_em(symbol=str(code)), 15, None, source="stock_news_em")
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
    df = _call_with_timeout(lambda: ak.stock_info_global_cls(symbol="全部"), 15, None, source="global_flash_cls")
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
    df = _call_with_timeout(lambda: ak.stock_info_global_sina(), 15, None, source="global_flash_sina")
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
                source="notice_report",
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


_ANNOUNCEMENT_RISK_RULES = (
    {"kw": "立案", "flag": "立案调查", "severity": "high"},
    {"kw": "行政处罚", "flag": "处罚", "severity": "high",
     "exclude": ("撤销处罚", "不予处罚")},
    {"kw": "处罚", "flag": "处罚", "severity": "high",
     "exclude": ("撤销处罚", "不予处罚")},
    {"kw": "减持", "flag": "减持", "severity": "medium",
     "exclude": ("不减持", "未减持", "终止减持", "减持计划期限届满",
                 "减持计划实施完成", "减持完成", "减持完毕")},
    {"kw": "解禁", "flag": "限售解禁", "severity": "medium"},
    {"kw": "预亏", "flag": "业绩预亏", "severity": "high"},
    {"kw": "首亏", "flag": "业绩预亏", "severity": "high"},
    {"kw": "下修", "flag": "业绩下修", "severity": "high",
     "exclude": ("上修",)},
    {"kw": "退市", "flag": "ST/退市风险", "severity": "high",
     "exclude": ("撤销退市", "撤销退市风险警示", "不触及退市")},
    {"kw": "风险警示", "flag": "ST/退市风险", "severity": "high",
     "exclude": ("撤销风险警示", "撤销退市风险警示")},
    {"kw": "ST", "flag": "ST/退市风险", "severity": "high",
     "exclude": ("撤销", "摘帽", "申请撤销")},
    {"kw": "问询", "flag": "监管问询", "severity": "medium"},
    {"kw": "关注函", "flag": "监管问询", "severity": "medium"},
    {"kw": "监管函", "flag": "监管问询", "severity": "medium"},
    {"kw": "诉讼", "flag": "诉讼仲裁", "severity": "medium",
     "exclude": ("无诉讼", "不存在诉讼", "未涉及诉讼", "不涉及诉讼")},
    {"kw": "仲裁", "flag": "诉讼仲裁", "severity": "medium",
     "exclude": ("无仲裁", "不存在仲裁", "未涉及仲裁")},
    {"kw": "商誉减值", "flag": "商誉/资产减值", "severity": "high",
     "exclude": ("不计提", "无商誉减值", "未计提")},
    {"kw": "计提减值", "flag": "商誉/资产减值", "severity": "medium",
     "exclude": ("不计提", "未计提", "无需计提")},
    {"kw": "减值准备", "flag": "商誉/资产减值", "severity": "medium",
     "exclude": ("不计提", "未计提", "无需计提", "冲回")},
    {"kw": "质押", "flag": "股东质押", "severity": "medium",
     "exclude": ("解除质押", "质押解除", "不存在质押", "无质押", "未质押")},
    {"kw": "冻结", "flag": "股份冻结", "severity": "medium",
     "exclude": ("解除冻结", "冻结解除", "解冻")},
    {"kw": "失信", "flag": "失信被执行", "severity": "high",
     "exclude": ("移出失信", "撤销失信")},
    {"kw": "被执行", "flag": "失信被执行", "severity": "medium",
     "exclude": ("解除", "已履行")},
    {"kw": "停牌", "flag": "停牌", "severity": "high",
     "exclude": ("复牌", "不停牌", "无须停牌")},
    {"kw": "财务造假", "flag": "信息披露违规", "severity": "high"},
    {"kw": "虚假记载", "flag": "信息披露违规", "severity": "high",
     "exclude": ("不存在虚假记载",)},
    {"kw": "误导性陈述", "flag": "信息披露违规", "severity": "high"},
)


def notice_cache_ready(date_str: str | None = None) -> bool:
    """当日公告缓存是否已就绪。"""
    date_str = date_str or _today_str()
    return _notice_path(date_str).exists()


def scan_announcement_risks(code: str, days: int = 7) -> list:
    """规则化扫描公司公告风险关键词（不依赖“结合资讯”开关）。

    返回 [{"flag": 风险标签, "keyword": 命中词, "title": 公告标题, "date": 日期, "type": 类型}]。
    """
    try:
        ensure_notice_cache_async()
    except Exception:
        pass
    anns = get_announcements(code, days=days, limit=60)
    out = []
    seen = set()
    for a in anns:
        text = f"{a.get('type', '')} {a.get('title', '')}"
        for rule in _ANNOUNCEMENT_RISK_RULES:
            kw = rule.get("kw") or ""
            flag = rule.get("flag") or ""
            if not kw or kw not in text:
                continue
            excludes = rule.get("exclude") or ()
            if any(ex and ex in text for ex in excludes):
                continue
            key = (flag, a.get("date"), str(a.get("title", ""))[:40])
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "flag": flag,
                "keyword": kw,
                "severity": rule.get("severity") or "medium",
                "title": str(a.get("title", ""))[:100],
                "date": str(a.get("date", "")),
                "type": str(a.get("type", "")),
            })
    out.sort(key=lambda x: str(x.get("date", "")), reverse=True)
    return out[:12]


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
                    lambda: ak.stock_sector_spot(indicator="新浪行业"), 25, None,
                    source="industry_sectors",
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
                        lambda lb=lb: ak.stock_sector_detail(sector=lb), 10, None,
                        source="industry_detail",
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
    concepts = get_stock_concepts(code)
    concept_txt = "、".join(concepts)
    hay = f"{industry} {name} {concept_txt}"
    lines = [
        "【行业与事件影响】",
        f"- 所属行业（新浪行业映射/名称推断，仅供参考）：{industry}",
        f"- 所属概念：{concept_txt or '暂无'}",
    ]
    matched_any = False
    for rule in SECTOR_EVENT_RULES:
        if not any(k in blob for k in rule["keywords"]):
            continue
        matched_any = True
        benefit = list(rule.get("benefit", ()))
        pressured = list(rule.get("pressured", ()))
        rel = "间接/情绪影响"
        if any(b in hay for b in benefit):
            rel = "可能偏受益"
        elif any(p in hay for p in pressured):
            rel = "可能偏承压"
        lines.append(
            f"- 触发事件「{rule['tag']}」：直接受益方向 "
            f"{('、'.join(benefit) or '无')}；承压方向 "
            f"{('、'.join(pressured) or '无')} → 与当前行业/概念关系：{rel}"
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
    """预取当日公告、行业映射、龙虎榜与概念板块（后台线程，不阻塞）。"""
    for fn in (
        ensure_notice_cache_async,
        ensure_industry_map_async,
        ensure_lhb_cache_async,
        ensure_concept_map_async,
        ensure_margin_cache_async,
    ):
        try:
            fn()
        except Exception:
            pass


# ---------------------------------------------------------------- 阶段P2：基本面 / 龙虎榜 / 概念板块

@st.cache_data(ttl=21600, show_spinner=False)
def get_financial_summary(code: str) -> dict:
    """最近报告期主要财务指标（同花顺财务摘要，按报告期优先）。"""
    df = None
    for indicator in ("按报告期", "按年度"):
        try:
            df = _call_with_timeout(
                lambda indicator=indicator: ak.stock_financial_abstract_ths(
                    symbol=str(code), indicator=indicator
                ),
                15,
                None,
                source="financial_abstract",
            )
        except Exception:
            df = None
        if df is not None and not df.empty:
            break
    if df is None or df.empty:
        return {}

    def _cv(val):
        s = str(val).strip()
        if s in ("", "False", "True", "None", "nan", "--"):
            return None
        return s

    try:
        if "报告期" in df.columns:
            df = df.sort_values("报告期")
    except Exception:
        pass
    row = df.iloc[-1]
    out = {
        "period": _cv(row.get("报告期")),
        "revenue_growth": _cv(row.get("营业总收入同比增长率")),
        "profit_growth": _cv(row.get("净利润同比增长率")),
        "gross_margin": _cv(row.get("销售毛利率")),
        "roe": _cv(row.get("净资产收益率")),
        "debt_ratio": _cv(row.get("资产负债率")),
        "net_margin": _cv(row.get("销售净利率")),
        "eps": _cv(row.get("基本每股收益")),
    }
    return out if any(out.values()) else {}


def build_financial_text(code: str, name: str = "") -> str:
    fin = get_financial_summary(code)
    head = f"【基本面财务（{name or code}）】"
    if not fin:
        return head + "\n暂无可用财务数据。"
    mapping = [
        ("period", "报告期"), ("revenue_growth", "营收同比"),
        ("profit_growth", "净利同比"), ("gross_margin", "毛利率"),
        ("roe", "ROE"), ("net_margin", "销售净利率"),
        ("debt_ratio", "资产负债率"), ("eps", "基本EPS"),
    ]
    parts = [f"{label} {fin[k]}" for k, label in mapping if fin.get(k)]
    return head + "\n- " + "，".join(parts)


_LHB_LOCK = threading.Lock()
_LHB_FETCHING = {"flag": False}
_LHB_FAIL_TS = {"ts": 0.0}


def _load_lhb_cache_all() -> dict:
    try:
        data = json.loads(LHB_CACHE_FILE.read_text(encoding="utf-8"))
        if str(data.get("date")) == _today_str() and isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _load_lhb_rows() -> list:
    rows = _load_lhb_cache_all().get("rows") or []
    return rows if isinstance(rows, list) else []


def _load_lhb_jg_rows() -> list:
    rows = _load_lhb_cache_all().get("jg_rows") or []
    return rows if isinstance(rows, list) else []


def _fetch_jg_rows(start: str, end: str) -> list:
    df = _call_with_timeout(
        lambda: ak.stock_lhb_jgmmtj_em(start_date=start, end_date=end),
        30,
        None,
        source="lhb_jg",
    )
    if df is None or df.empty:
        return []
    out = []
    for _, r in df.iterrows():
        code = str(r.get("代码") or "").strip().zfill(6)
        if not code or code == "000000":
            continue

        def _n(k):
            try:
                v = r.get(k)
                return float(v) if v is not None and pd.notna(v) else 0.0
            except Exception:
                return 0.0

        out.append({
            "code": code,
            "date": str(r.get("上榜日期") or ""),
            "buy_count": int(_n("买方机构数")),
            "sell_count": int(_n("卖方机构数")),
            "inst_buy": _n("机构买入总额"),
            "inst_sell": _n("机构卖出总额"),
            "inst_net": _n("机构买入净额"),
            "reason": _clean(r.get("上榜原因"), 60),
        })
    return out


def ensure_lhb_cache_async() -> None:
    """若当日龙虎榜缓存缺失或不完整，后台抓取近15日明细+机构席位统计。"""
    data = _load_lhb_cache_all()
    if data.get("rows") and ("jg_rows" in data):
        return
    if time.time() - float(_LHB_FAIL_TS.get("ts", 0) or 0) < 600:
        return
    with _LHB_LOCK:
        if _LHB_FETCHING["flag"]:
            return
        _LHB_FETCHING["flag"] = True

    def worker():
        try:
            today = dt.date.today()
            start = (today - dt.timedelta(days=15)).strftime("%Y%m%d")
            end = today.strftime("%Y%m%d")
            rows = data.get("rows") if isinstance(data.get("rows"), list) else []
            if not rows:
                df = _call_with_timeout(
                    lambda: ak.stock_lhb_detail_em(start_date=start, end_date=end),
                    30,
                    None,
                    source="lhb_detail",
                )
                if df is None:
                    _LHB_FAIL_TS["ts"] = time.time()
                    return
                if not df.empty:
                    for _, r in df.iterrows():
                        code = str(r.get("代码") or "").strip().zfill(6)
                        if not code or code == "000000":
                            continue
                        net = r.get("龙虎榜净买额")
                        try:
                            net = float(net) if pd.notna(net) else None
                        except Exception:
                            net = None
                        rows.append({
                            "code": code,
                            "date": str(r.get("上榜日") or ""),
                            "reason": _clean(r.get("上榜原因"), 60),
                            "net": net,
                            "interpret": _clean(r.get("解读"), 30),
                        })
            jg_rows = _fetch_jg_rows(start, end)
            try:
                tmp = LHB_CACHE_FILE.with_suffix(".tmp")
                tmp.write_text(
                    json.dumps(
                        {
                            "date": _today_str(),
                            "fetched_ts": time.time(),
                            "rows": rows,
                            "jg_rows": jg_rows,
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                os.replace(tmp, LHB_CACHE_FILE)
            except Exception:
                pass
        finally:
            with _LHB_LOCK:
                _LHB_FETCHING["flag"] = False

    threading.Thread(target=worker, daemon=True).start()


def get_lhb_recent(code: str, limit: int = 3) -> list:
    code = str(code).strip().zfill(6)
    rows = [r for r in _load_lhb_rows() if str(r.get("code", "")).zfill(6) == code]
    rows.sort(key=lambda r: str(r.get("date", "")), reverse=True)
    return rows[:limit]


def _date_norm(v) -> str:
    return str(v or "").strip()[:10].replace("/", "-")


def build_lhb_text(code: str, name: str = "") -> str:
    try:
        ensure_lhb_cache_async()
    except Exception:
        pass
    code = str(code).strip().zfill(6)
    rows = get_lhb_recent(code)
    head = f"【龙虎榜（{name or code}，近15日）】"
    if not rows:
        if not LHB_CACHE_FILE.exists():
            return head + "\n龙虎榜缓存准备中，暂无数据。"
        return head + "\n近期无龙虎榜上榜记录。"
    jg_map = {}
    try:
        for j in _load_lhb_jg_rows():
            if str(j.get("code", "")).zfill(6) == code:
                jg_map[_date_norm(j.get("date"))] = j
    except Exception:
        jg_map = {}
    lines = [head]
    for i, r in enumerate(rows, start=1):
        net = r.get("net")
        net_txt = f"{float(net) / 1e8:+.2f}亿" if net is not None else "--"
        seat_txt = ""
        j = jg_map.get(_date_norm(r.get("date")))
        if j is not None:
            bc, sc = j.get("buy_count", 0), j.get("sell_count", 0)
            ins_net = j.get("inst_net")
            if bc or sc:
                seat_txt = (
                    f"；机构席位 买{bc}/卖{sc}，机构净买 "
                    f"{float(ins_net) / 1e8:+.2f}亿"
                )
            else:
                seat_txt = "；无机构专用席位（偏游资）"
        lines.append(
            f"{i}. [{r.get('date', '')}] {r.get('reason', '')}；"
            f"净买额 {net_txt}；{r.get('interpret', '')}{seat_txt}"
        )
    return "\n".join(lines)[:1500]


_CONCEPT_LOCK = threading.Lock()
_CONCEPT_FETCHING = {"flag": False}


def _load_concept_cache() -> dict:
    try:
        data = json.loads(CONCEPT_CACHE_FILE.read_text(encoding="utf-8"))
        if time.time() - float(data.get("fetched_ts") or 0) < 7 * 86400:
            m = data.get("map") or {}
            return m if isinstance(m, dict) else {}
    except Exception:
        pass
    return {}


def ensure_concept_map_async() -> None:
    """若概念板块映射缓存缺失/过旧，后台用新浪概念成分构建 代码→概念列表。"""
    if _load_concept_cache():
        return
    with _CONCEPT_LOCK:
        if _CONCEPT_FETCHING["flag"]:
            return
        _CONCEPT_FETCHING["flag"] = True

    def worker():
        try:
            mapping = {}
            labels = []
            lb_to_name = {}
            try:
                spot = _call_with_timeout(
                    lambda: ak.stock_sector_spot(indicator="概念"), 25, None,
                    source="concept_sectors",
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
                        lambda lb=lb: ak.stock_sector_detail(sector=lb), 10, None,
                        source="concept_detail",
                    )
                    if d is None or d.empty:
                        continue
                    cname = lb_to_name.get(lb, lb)
                    for _, r in d.iterrows():
                        code = str(r.get("code") or "").strip().zfill(6)
                        if not code or code == "000000":
                            continue
                        lst = mapping.setdefault(code, [])
                        if cname not in lst and len(lst) < 15:
                            lst.append(cname)
                except Exception:
                    continue
            if mapping:
                try:
                    tmp = CONCEPT_CACHE_FILE.with_suffix(".tmp")
                    tmp.write_text(
                        json.dumps(
                            {"fetched_ts": time.time(), "map": mapping},
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    os.replace(tmp, CONCEPT_CACHE_FILE)
                except Exception:
                    pass
        finally:
            with _CONCEPT_LOCK:
                _CONCEPT_FETCHING["flag"] = False

    threading.Thread(target=worker, daemon=True).start()


def get_stock_concepts(code: str, limit: int = 8) -> list:
    mapping = _load_concept_cache()
    lst = mapping.get(str(code).strip().zfill(6))
    if isinstance(lst, list):
        return [str(x) for x in lst[:limit]]
    return []


def get_industry_peers(industry: str) -> list:
    """同行业股票代码列表（新浪行业映射缓存）。"""
    target = str(industry or "")
    if not target:
        return []
    mapping = _load_industry_cache()
    return [
        str(c).strip().zfill(6)
        for c, ind in mapping.items()
        if str(ind) == target
    ]


def get_concept_peers(concept: str) -> list:
    """同概念股票代码列表（新浪概念映射缓存）。"""
    target = str(concept or "")
    if not target:
        return []
    mapping = _load_concept_cache()
    out = []
    for c, lst in mapping.items():
        if isinstance(lst, list) and target in lst:
            out.append(str(c).strip().zfill(6))
    return out


# ---------------------------------------------------------------- 阶段P2：融资融券

_MARGIN_LOCK = threading.Lock()
_MARGIN_FETCHING = {"flag": False}
_MARGIN_FAIL_TS = {"ts": 0.0}


def _recent_weekdays(n: int) -> list[str]:
    days = []
    d = dt.date.today()
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d.strftime("%Y%m%d"))
        d -= dt.timedelta(days=1)
    return days


def _load_margin_cache() -> dict:
    try:
        data = json.loads(MARGIN_CACHE_FILE.read_text(encoding="utf-8"))
        if time.time() - float(data.get("fetched_ts") or 0) < 21600:
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def _fetch_margin_snapshot(date_str: str) -> dict:
    """抓取某日两市融资融券明细，返回 {code: {fin, buy, rq}}。"""
    sse = _call_with_timeout(
        lambda: ak.stock_margin_detail_sse(date=date_str), 15, None,
        source="margin_sse",
    )
    szse = _call_with_timeout(
        lambda: ak.stock_margin_detail_szse(date=date_str), 15, None,
        source="margin_szse",
    )

    def _num(v):
        try:
            f = float(v)
            return f if f == f else None
        except Exception:
            return None

    out = {}
    if sse is not None and not sse.empty:
        for _, r in sse.iterrows():
            code = str(r.get("标的证券代码") or "").strip().zfill(6)
            if not code or code == "000000":
                continue
            out[code] = {
                "fin": _num(r.get("融资余额")),
                "buy": _num(r.get("融资买入额")),
                "rq": None,  # 上交所明细无融券余额
            }
    if szse is not None and not szse.empty:
        for _, r in szse.iterrows():
            code = str(r.get("证券代码") or "").strip().zfill(6)
            if not code or code == "000000":
                continue
            out[code] = {
                "fin": _num(r.get("融资余额")),
                "buy": _num(r.get("融资买入额")),
                "rq": _num(r.get("融券余额")),
            }
    return out


def ensure_margin_cache_async() -> None:
    """若融资融券缓存缺失/过旧，后台抓取最近两个有数据交易日的两市明细。"""
    if _load_margin_cache():
        return
    if time.time() - float(_MARGIN_FAIL_TS.get("ts", 0) or 0) < 600:
        return
    with _MARGIN_LOCK:
        if _MARGIN_FETCHING["flag"]:
            return
        _MARGIN_FETCHING["flag"] = True

    def worker():
        try:
            snaps = []
            for date_str in _recent_weekdays(10):
                snap = _fetch_margin_snapshot(date_str)
                if snap:
                    snaps.append((date_str, snap))
                    if len(snaps) >= 2:
                        break
            if not snaps:
                _MARGIN_FAIL_TS["ts"] = time.time()
                return
            latest_date, latest = snaps[0]
            prev_date, prev = snaps[1] if len(snaps) > 1 else ("", {})
            data = {
                "fetched_ts": time.time(),
                "date": latest_date,
                "prev_date": prev_date,
                "latest": {
                    k: [v.get("fin"), v.get("buy"), v.get("rq")]
                    for k, v in latest.items()
                },
                "prev_fin": {k: v.get("fin") for k, v in prev.items()},
            }
            try:
                tmp = MARGIN_CACHE_FILE.with_suffix(".tmp")
                tmp.write_text(
                    json.dumps(data, ensure_ascii=False), encoding="utf-8"
                )
                os.replace(tmp, MARGIN_CACHE_FILE)
            except Exception:
                pass
        finally:
            with _MARGIN_LOCK:
                _MARGIN_FETCHING["flag"] = False

    threading.Thread(target=worker, daemon=True).start()


def get_margin_info(code: str) -> dict:
    cache = _load_margin_cache()
    code = str(code).strip().zfill(6)
    vals = (cache.get("latest") or {}).get(code)
    if not isinstance(vals, list) or not vals:
        return {}
    fin = vals[0] if len(vals) > 0 else None
    buy = vals[1] if len(vals) > 1 else None
    rq = vals[2] if len(vals) > 2 else None
    prev_fin = (cache.get("prev_fin") or {}).get(code)
    return {
        "date": cache.get("date"),
        "prev_date": cache.get("prev_date"),
        "fin_balance": fin,
        "fin_buy": buy,
        "rq_balance": rq,
        "fin_balance_prev": prev_fin,
    }


def build_margin_text(code: str, name: str = "") -> str:
    try:
        ensure_margin_cache_async()
    except Exception:
        pass
    info = get_margin_info(code)
    head = f"【融资融券（{name or code}）】"
    if not info:
        if not MARGIN_CACHE_FILE.exists():
            return head + "\n融资融券缓存准备中，暂无数据。"
        return head + "\n暂无该股融资融券数据。"

    def _yi(v):
        try:
            return f"{float(v) / 1e8:.2f}亿" if v is not None else "--"
        except Exception:
            return "--"

    fin = info.get("fin_balance")
    prev = info.get("fin_balance_prev")
    buy = info.get("fin_buy")
    rq = info.get("rq_balance")
    txt = f"截至 {info.get('date') or '--'}：融资余额 {_yi(fin)}"
    try:
        if fin is not None and prev is not None and float(prev) > 0:
            chg = float(fin) - float(prev)
            pct = chg / float(prev) * 100
            txt += f"（较前日 {chg / 1e8:+.2f}亿，{pct:+.2f}%）"
    except Exception:
        pass
    if buy is not None:
        txt += f"，融资买入额 {_yi(buy)}"
    if rq is not None:
        txt += f"，融券余额 {_yi(rq)}"
    return head + "\n- " + txt


# ---------------------------------------------------------------- 阶段P3：业绩预告 / 股东户数 / 解禁

_EXTRAS_FILE_LOCK = threading.Lock()
_EXTRAS_LOCK = threading.Lock()
_EXTRAS_INFLIGHT: set = set()
_EXTRAS_FAIL_TS: dict = {}
_EXTRAS_SEM = threading.Semaphore(2)
_FORECAST_LOCK = threading.Lock()


def _num_or_none(v):
    try:
        f = float(v)
        return f if f == f else None
    except Exception:
        return None


def _quarter_end_candidates(n: int = 3) -> list:
    today = dt.date.today()
    y = today.year
    qq = (today.month - 1) // 3
    out = []
    for _ in range(n):
        qm = qq * 3 + 3
        day = 31 if qm in (3, 12) else 30
        out.append(f"{y}{qm:02d}{day}")
        qq -= 1
        if qq < 0:
            qq = 3
            y -= 1
    return out


def _load_forecast_cache() -> dict:
    try:
        data = json.loads(FORECAST_CACHE_FILE.read_text(encoding="utf-8"))
        if str(data.get("date")) == _today_str():
            m = data.get("map") or {}
            return m if isinstance(m, dict) else {}
    except Exception:
        pass
    return {}


def _get_forecast_map() -> dict:
    m = _load_forecast_cache()
    if m:
        return m
    with _FORECAST_LOCK:
        m = _load_forecast_cache()
        if m:
            return m
        rows_map = {}
        for qend in _quarter_end_candidates(3):
            df = _call_with_timeout(
                lambda qend=qend: ak.stock_yjyg_em(date=qend), 20, None,
                source="earnings_forecast",
            )
            if df is None or df.empty:
                continue
            for _, r in df.iterrows():
                code = str(r.get("股票代码") or "").strip().zfill(6)
                if not code or code == "000000":
                    continue
                pct_v = r.get("业绩变动幅度")
                try:
                    pct_txt = f"{float(pct_v):+.2f}%" if pd.notna(pct_v) else "--"
                except Exception:
                    pct_txt = "--"
                rows_map.setdefault(code, []).append({
                    "metric": _clean(r.get("预测指标"), 40),
                    "change": _clean(r.get("业绩变动"), 100),
                    "pct": pct_txt,
                    "type": _clean(r.get("预告类型"), 20),
                    "date": str(r.get("公告日期") or ""),
                    "reason": _clean(r.get("业绩变动原因"), 80),
                })
            break
        if rows_map:
            try:
                tmp = FORECAST_CACHE_FILE.with_suffix(".tmp")
                tmp.write_text(
                    json.dumps(
                        {"date": _today_str(), "fetched_ts": time.time(), "map": rows_map},
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                os.replace(tmp, FORECAST_CACHE_FILE)
            except Exception:
                pass
        return rows_map


def _load_extras_cache() -> dict:
    try:
        data = json.loads(EXTRAS_CACHE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _fetch_stock_extras(code: str) -> dict:
    out = {}
    # 股东户数
    try:
        df = _call_with_timeout(
            lambda: ak.stock_zh_a_gdhs_detail_em(symbol=code), 20, None,
            source="holder_count",
        )
        if df is not None and not df.empty and "股东户数统计截止日" in df.columns:
            d2 = df.sort_values("股东户数统计截止日")
            r = d2.iloc[-1]
            out["holders"] = {
                "date": _clean(r.get("股东户数统计截止日"), 20),
                "current": _num_or_none(r.get("股东户数-本次")),
                "change_ratio": _num_or_none(r.get("股东户数-增减比例")),
                "avg_mv": _num_or_none(r.get("户均持股市值")),
            }
    except Exception:
        pass
    # 限售解禁
    try:
        df = _call_with_timeout(
            lambda: ak.stock_restricted_release_queue_em(symbol=code), 15, None,
            source="restricted_unlock",
        )
        if df is not None and not df.empty and "解禁时间" in df.columns:
            today = dt.date.today()
            rows = []
            for _, r in df.iterrows():
                ds = str(r.get("解禁时间") or "")[:10]
                try:
                    ud = dt.datetime.strptime(ds, "%Y-%m-%d").date()
                except Exception:
                    continue
                delta = (ud - today).days
                if -30 <= delta <= 180:
                    shares = _num_or_none(r.get("实际解禁数量"))
                    if shares is None:
                        shares = _num_or_none(r.get("解禁数量"))
                    ratio = _num_or_none(r.get("占流通市值比例"))
                    rows.append({
                        "date": ds,
                        "days": delta,
                        "shares": shares,
                        "ratio": ratio,
                        "type": _clean(r.get("限售股类型"), 30),
                    })
            rows.sort(key=lambda x: x["date"])
            out["unlock"] = rows[:3]
    except Exception:
        pass
    # 业绩预告
    try:
        fmap = _get_forecast_map()
        out["forecast"] = (fmap.get(code) or [])[:2]
    except Exception:
        out["forecast"] = []
    return out


def ensure_stock_extras_async(code: str) -> bool:
    """后台抓取单只股票的业绩预告/股东户数/解禁（缓存1天）。"""
    code = str(code).strip().zfill(6)
    cache = _load_extras_cache()
    ent = cache.get(code)
    if ent and time.time() - float(ent.get("fetched_ts") or 0) < 86400:
        return False
    if time.time() - float(_EXTRAS_FAIL_TS.get(code, 0) or 0) < 600:
        return False
    with _EXTRAS_LOCK:
        if code in _EXTRAS_INFLIGHT:
            return False
        _EXTRAS_INFLIGHT.add(code)

    def worker():
        try:
            with _EXTRAS_SEM:
                extra = _fetch_stock_extras(code)
            if not extra or (
                not extra.get("holders")
                and not extra.get("unlock")
                and not extra.get("forecast")
            ):
                _EXTRAS_FAIL_TS[code] = time.time()
                return
            with _EXTRAS_FILE_LOCK:
                all_data = _load_extras_cache()
                ent_new = dict(all_data.get(code) or {})
                ent_new.update(extra)
                ent_new["fetched_ts"] = time.time()
                all_data[code] = ent_new
                try:
                    tmp = EXTRAS_CACHE_FILE.with_suffix(".tmp")
                    tmp.write_text(
                        json.dumps(all_data, ensure_ascii=False), encoding="utf-8"
                    )
                    os.replace(tmp, EXTRAS_CACHE_FILE)
                except Exception:
                    pass
        finally:
            with _EXTRAS_LOCK:
                _EXTRAS_INFLIGHT.discard(code)

    threading.Thread(target=worker, daemon=True).start()
    return True


def prefetch_stock_extras(codes: list[str]) -> None:
    for c in codes or []:
        try:
            ensure_stock_extras_async(c)
        except Exception:
            pass


def build_extras_text(code: str, name: str = "") -> str:
    code = str(code).strip().zfill(6)
    cache = _load_extras_cache()
    ent = cache.get(code)
    stale = not ent or time.time() - float(ent.get("fetched_ts") or 0) > 86400
    if stale:
        try:
            ensure_stock_extras_async(code)
        except Exception:
            pass
    head = f"【业绩预告/股东户数/解禁（{name or code}）】"
    if not ent:
        return head + "\n缓存准备中，暂无数据。"
    lines = [head]
    forecast = ent.get("forecast") or []
    if forecast:
        f = forecast[0]
        parts = []
        if f.get("type"):
            parts.append(f"预告类型 {f['type']}")
        if f.get("pct"):
            parts.append(f"变动幅度 {f['pct']}")
        if f.get("metric"):
            parts.append(f"指标 {f['metric']}")
        if f.get("date"):
            parts.append(f"公告日期 {f['date']}")
        if f.get("reason"):
            parts.append(f"原因 {f['reason']}")
        lines.append("- 业绩预告：" + "，".join(parts))
    else:
        lines.append("- 业绩预告：近期无业绩预告")
    holders = ent.get("holders")
    if holders:
        cur = holders.get("current")
        chg = holders.get("change_ratio")
        avg_mv = holders.get("avg_mv")
        parts = [
            f"截至 {holders.get('date') or '--'}：股东户数 {int(cur):,} 户"
            if cur is not None else "股东户数 --"
        ]
        if chg is not None:
            parts.append(f"较上次 {chg:+.2f}%")
        if avg_mv is not None:
            parts.append(f"户均持股市值 {avg_mv / 1e4:.1f}万")
        lines.append("- 股东户数：" + "，".join(parts))
    unlock = ent.get("unlock")
    if unlock:
        ups = []
        for u in unlock:
            shares = u.get("shares")
            ratio = u.get("ratio")
            share_txt = f"{shares / 1e8:.2f}亿股" if shares is not None else "--"
            ratio_txt = f"占流通市值 {ratio * 100:.2f}%" if ratio is not None else ""
            ups.append(
                f"{u.get('date')} 解禁 {share_txt} {ratio_txt}（{u.get('type', '')}）"
            )
        lines.append("- 限售解禁：" + "；".join(ups))
    else:
        lines.append("- 限售解禁：未来180日无新增解禁记录")
    return "\n".join(lines)[:1400]
