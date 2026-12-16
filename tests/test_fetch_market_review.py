from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import fetch_market_review as review


class FuyaoMarketReviewTests(unittest.TestCase):
    def test_index_rows_use_fuyao_daily_history_and_calculate_moving_averages(self) -> None:
        history = {
            "000001.SH": [
                {"date": dt.date(2026, 12, day), "close": close, "open": close - 1, "high": close + 1, "low": close - 2, "pct_chg": 0.1}
                for day, close in ((11, 100), (14, 110), (15, 120))
            ]
        }
        index_rows, latest_date = review._build_index_rows(history, {}, None)

        self.assertEqual(latest_date, dt.date(2026, 12, 15))
        self.assertEqual(index_rows[0]["name"], "上证指数")
        self.assertEqual(index_rows[0]["ma5"], 110)
        self.assertEqual(index_rows[0]["ma10"], 110)
        self.assertEqual(index_rows[0]["ma20"], 110)
        self.assertEqual(index_rows[0]["pct_chg"], 0.1)

    def test_turnover_uses_ths_today_previous_predicted_and_existing_history(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / "turnover_history.json"
            cache.write_text(
                json.dumps({"2026-12-14": {"沪市": 4000, "深市": 5000, "北交": 1000, "total": 10000}}),
                encoding="utf-8",
            )

            output = review._build_market_turnover(
                dt.date(2026, 12, 15),
                Path(directory),
                {"today": 12000, "prev": 11000, "predicted": 12500, "source": "10jqka"},
                exchange_amounts={"沪市": 6000, "深市": 5000},
            )
            saved = json.loads(cache.read_text(encoding="utf-8"))

        self.assertEqual(output["source"], "10jqka")
        self.assertEqual(output["today"], 12000.0)
        self.assertEqual(output["prev"], 11000.0)
        self.assertEqual(output["ma5"], 11000.0)
        self.assertEqual(output["predicted"], 12500.0)
        self.assertEqual(output["breakdown"], {"沪市": 6000, "深市": 5000, "北交": 1000})
        self.assertIn("2026-12-15", saved)
        self.assertEqual(saved["2026-12-15"]["source"], "10jqka")

    def test_eastmoney_special_pool_uses_original_upstream_endpoints(self) -> None:
        response = Mock()
        response.read.return_value = json.dumps(
            {"rc": 0, "data": {"pool": [{"n": "Example", "lbc": 4}]}}
        ).encode("utf-8")
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        with patch.object(review.urllib.request, "urlopen", return_value=response) as urlopen:
            rows, data = review._fetch_special_pool("zt_non_st", "20261215")

        request = urlopen.call_args.args[0]
        self.assertIn("getTopicZTPool", request.full_url)
        self.assertIn("date=20261215", request.full_url)
        self.assertEqual(rows[0]["lbc"], 4)
        self.assertEqual(data["total"], 1)
        self.assertEqual(review._non_st_count(rows, data), 1)
        self.assertEqual(review._pool_max_streak(rows, data), 4)

    def test_sentiment_uses_ths_breadth_and_eastmoney_pool_counts(self) -> None:
        rows_by_pool = {
            "zt_non_st": ([{"n": "Example", "lbc": 5}], {"total": 1}),
            "dt_non_st": ([{"n": "Example"}], {"total": 1}),
            "zb_count": ([{"n": "Example"}, {"n": "Example2"}], {"total": 2}),
        }
        with (
            patch.object(review, "fetch_ths_up_down", return_value={"up": 10, "down": 5, "flat": 1, "up_ratio": 62.5}),
            patch.object(review, "_fetch_special_pool", side_effect=lambda name, date: rows_by_pool[name]) as pool_fetch,
            patch.object(review, "_sleep"),
        ):
            result = review.fetch_sentiment(dt.date(2026, 12, 15), 0, 0)

        self.assertEqual(result["breadth_source"], "10jqka_fallback")
        self.assertEqual(result["up"], 10)
        self.assertEqual(result["zt_non_st"], 1)
        self.assertEqual(result["dt_non_st"], 1)
        self.assertEqual(result["zb_count"], 2)
        self.assertEqual(result["max_consecutive"], 5)
        self.assertEqual(pool_fetch.call_args_list[0].args, ("zt_non_st", "20261215"))
        self.assertNotIn("prev_zt_perf", result)


if __name__ == "__main__":
    unittest.main()
