"""AI建议策略：读取定期生成的 DeepSeek 建议缓存，映射为买/卖信号。

AI 建议由后台任务在交易时段且开启模拟交易时按间隔生成，写入 ai_signals.json；
本策略函数只读缓存，不直接发起网络请求（保证实时/回放循环轻量）。
"""

import datetime as dt
import json
import os
import time
from pathlib import Path

AI_CONFIG_FILE = Path(
    os.environ.get("AI_CONFIG_FILE", Path(__file__).with_name("ai_config.json"))
)
AI_SIGNALS_FILE = Path(
    os.environ.get("AI_SIGNALS_FILE", Path(__file__).with_name("ai_signals.json"))
)


def _config_value(key: str, default):
    try:
        cfg = json.loads(AI_CONFIG_FILE.read_text(encoding="utf-8"))
        return cfg.get(key, default)
    except Exception:
        return default


def _confidence_threshold() -> float:
    try:
        value = float(_config_value("ai_confidence", 0.6))
    except Exception:
        value = 0.6
    return min(max(value, 0.0), 1.0)


def _interval_minutes() -> int:
    try:
        value = int(float(_config_value("ai_interval_min", 30)))
    except Exception:
        value = 30
    return max(5, min(240, value))


def ai_signal(df=None, code: str | None = None):
    """按股票代码读取当日有效的 AI 建议：买/卖 且置信度达标才返回信号。"""
    if not code:
        return None
    try:
        data = json.loads(AI_SIGNALS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None
    if str(data.get("date")) != dt.date.today().strftime("%Y-%m-%d"):
        return None
    try:
        generated_ts = float(data.get("generated_ts") or 0)
    except Exception:
        return None
    if generated_ts <= 0:
        return None
    max_age = max(_interval_minutes() * 3, 120) * 60
    if time.time() - generated_ts > max_age:
        return None
    item = (data.get("advice") or {}).get(str(code))
    if not isinstance(item, dict):
        return None
    action = item.get("action")
    if action not in ("买", "卖"):
        return None
    try:
        confidence = float(item.get("confidence", 0.0))
    except Exception:
        return None
    if confidence < _confidence_threshold():
        return None
    return action
