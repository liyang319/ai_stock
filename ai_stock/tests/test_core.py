"""核心逻辑冒烟测试：快照/连续净流入、模拟盘风控字段、公告风险扫描、AI建议解析。

运行：venv/bin/python -m unittest discover -s tests -v
"""
import datetime as dt
import json
import pathlib
import tempfile
import time
import unittest


class CoreTests(unittest.TestCase):
    def test_market_snapshot_and_sector_streak(self):
        import db_log
        old = db_log.MAIN_DB
        with tempfile.TemporaryDirectory() as td:
            db_log.MAIN_DB = pathlib.Path(td) / "test.db"
            try:
                db_log.ensure_database()
                db_log.save_market_snapshot(
                    "2026-12-30",
                    {"sentiment_score": 62, "max_board": 4, "market_amount": 1.2e12},
                    [{"sector": "半导体", "net_inflow": 1e8}],
                )
                db_log.save_market_snapshot(
                    "2026-12-31",
                    {"sentiment_score": 70, "max_board": 5, "market_amount": 1.3e12},
                    [{"sector": "半导体", "net_inflow": 2e8}],
                )
                rows = db_log.get_market_snapshots(10)
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[-1]["sentiment_score"], 70.0)
                streak = db_log.get_sector_streak("半导体")
                self.assertEqual(streak["days"], 2)
            finally:
                db_log.MAIN_DB = old

    def test_paper_db_risk_fields_and_partial_sell(self):
        import paper_db
        old = paper_db.PAPER_DB
        with tempfile.TemporaryDirectory() as td:
            paper_db.PAPER_DB = pathlib.Path(td) / "paper.db"
            try:
                paper_db.ensure_database()
                res = paper_db.execute_signals(
                    paper_db.MODE_LIVE,
                    [{
                        "strategy": "AI建议", "code": "600519", "stock": "测试",
                        "action": "买", "price": 50.0, "quantity": 1000,
                        "use_entry_qty": True, "time": "10:00:00",
                        "date": "2026-12-30", "prev_close": 49.0,
                        "stop_loss": 46.0, "take_profit": 60.0,
                        "advice_date": "2026-12-30", "advice_horizon": "T+5",
                        "advice_price": 50.0,
                    }],
                    {"600519": 50.0},
                )
                self.assertEqual(res[0]["quantity"], 1000)
                pos = paper_db.get_positions(paper_db.MODE_LIVE, "AI建议")[0]
                self.assertEqual(pos["stop_loss"], 46.0)
                self.assertEqual(pos["advice_horizon"], "T+5")
                res2 = paper_db.execute_signals(
                    paper_db.MODE_LIVE,
                    [{
                        "strategy": "AI建议", "code": "600519", "stock": "测试",
                        "action": "卖", "price": 60.0, "quantity": 500,
                        "use_entry_qty": True, "time": "10:00:00",
                        "date": "2026-12-31", "prev_close": 50.0,
                    }],
                    {"600519": 60.0},
                )
                self.assertEqual(res2[0]["quantity"], 500)
                self.assertGreater(res2[0]["realized_pnl"], 0)
                sells = paper_db.get_recent_sell_orders(
                    paper_db.MODE_LIVE, "AI建议", 5
                )
                self.assertEqual(len(sells), 1)
                self.assertEqual(len(paper_db.get_equity_history(
                    paper_db.MODE_LIVE, "AI建议"
                )), 2)
            finally:
                paper_db.PAPER_DB = old

    def test_announcement_risk_scan_with_exclusions(self):
        import news_context as nc
        old_dir = nc.NOTICE_CACHE_DIR
        with tempfile.TemporaryDirectory() as td:
            nc.NOTICE_CACHE_DIR = pathlib.Path(td)
            try:
                day = dt.date.today().strftime("%Y-%m-%d")
                rows = [
                    {"code": "600519", "name": "测试",
                     "title": "关于收到中国证监会立案告知书的公告",
                     "type": "其他", "date": day},
                    {"code": "600519", "name": "测试",
                     "title": "关于控股股东不减持公司股份的承诺公告",
                     "type": "其他", "date": day},
                    {"code": "600519", "name": "测试",
                     "title": "关于2026年度业绩预亏的公告",
                     "type": "业绩预告", "date": day},
                ]
                path = pathlib.Path(td) / f"notices_{day.replace('-', '')}.json"
                path.write_text(json.dumps({
                    "date": day, "fetched_ts": time.time(), "rows": rows
                }, ensure_ascii=False), encoding="utf-8")
                risks = nc.scan_announcement_risks("600519", days=1)
                flags = {r["flag"] for r in risks}
                self.assertIn("立案调查", flags)
                self.assertIn("业绩预亏", flags)
                self.assertNotIn("减持", flags)
            finally:
                nc.NOTICE_CACHE_DIR = old_dir


if __name__ == "__main__":
    unittest.main()
