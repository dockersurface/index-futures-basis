from __future__ import annotations

import datetime as dt
import unittest
from unittest.mock import Mock, patch

import pandas as pd

from scripts import fetch_basis as fetch


class FuyaoDailyDataTests(unittest.TestCase):
    def test_futures_contract_code_uses_cffex_suffix(self) -> None:
        self.assertEqual(fetch.futures_thscode("IC2612"), "IC2612.CFE")
        self.assertEqual(fetch.futures_thscode("IC2612.CFE"), "IC2612.CFE")

    def test_futures_daily_close_maps_millisecond_timestamps(self) -> None:
        timestamp = int(pd.Timestamp("2026-12-15", tz=fetch.CN_TZ).timestamp() * 1000)
        client = Mock()
        client.call_tool.return_value = {
            "item": [
                {"timestamp": timestamp, "close_price": 6558.2},
                {"timestamp": timestamp + 86_400_000, "close_price": None},
            ]
        }

        result = fetch.fetch_futures_daily_close("IC2612", client)

        client.call_tool.assert_called_once_with(
            "get_futures_prices_daily", {"thscode": "IC2612.CFE"}
        )
        self.assertEqual(result, {dt.date(2026, 12, 15): 6558.2})

    def test_spot_daily_close_uses_index_history_tool(self) -> None:
        timestamp = int(pd.Timestamp("2026-12-15", tz=fetch.CN_TZ).timestamp() * 1000)
        client = Mock()
        client.call_tool.return_value = {
            "item": [{"date_ms": timestamp, "close_price": 6556.75}]
        }
        now = dt.datetime(2026, 12, 15, 16, 0, tzinfo=fetch.CN_TZ)

        with patch.object(fetch, "polite_sleep"):
            result = fetch.fetch_spot_daily_closes(
                ["000905"], client, now, min_delay=0, max_delay=0
            )

        call = client.call_tool.call_args
        self.assertEqual(call.args[0], "get_a_share_index_prices_historical")
        self.assertEqual(call.args[1]["thscode"], "000905.SH")
        self.assertEqual(call.args[1]["interval"], "1d")
        self.assertEqual(result, {"000905": {dt.date(2026, 12, 15): 6556.75}})

    def test_build_payload_aligns_fuyao_daily_prices(self) -> None:
        dates = [dt.date(2026, 12, 11), dt.date(2026, 12, 14), dt.date(2026, 12, 15)]
        index_client = Mock()
        futures_client = Mock()

        def index_tool(name: str, arguments: dict) -> dict:
            if name == "get_a_share_index_prices_snapshot":
                return {
                    "item": [
                        {"thscode": thscode, "last_price": 6000.0 + index}
                        for index, thscode in enumerate(fetch.INDEX_THSCODE_MAP.values())
                    ]
                }
            code_index = list(fetch.INDEX_THSCODE_MAP.values()).index(arguments["thscode"])
            return {
                "item": [
                    {
                        "date_ms": int(pd.Timestamp(day, tz=fetch.CN_TZ).timestamp() * 1000),
                        "close_price": 1000.0 + code_index + offset,
                    }
                    for offset, day in enumerate(dates)
                ]
            }

        def futures_tool(name: str, arguments: dict) -> dict:
            contract = arguments["thscode"].split(".")[0]
            return {
                "item": [
                    {
                        "timestamp": int(pd.Timestamp(day, tz=fetch.CN_TZ).timestamp() * 1000),
                        "close_price": 1010.0 + len(contract) + offset,
                    }
                    for offset, day in enumerate(dates)
                ]
            }

        index_client.call_tool.side_effect = index_tool
        futures_client.call_tool.side_effect = futures_tool
        now = dt.datetime(2026, 12, 15, 16, 0, tzinfo=fetch.CN_TZ)

        with (
            patch.object(fetch, "FuyaoMCPClient", side_effect=[futures_client, index_client]),
            patch.object(fetch, "polite_sleep"),
        ):
            payload, csv_df, daily_df = fetch.build_payload(
                2612, now, min_delay=0, max_delay=0
            )

        self.assertEqual(payload["data_granularity"], "daily")
        self.assertEqual(payload["trading_dates"], [day.isoformat() for day in dates])
        self.assertEqual(len(payload["groups"]), 4)
        self.assertEqual(payload["groups"][0]["latest_spot_snapshot"], 6000.0)
        self.assertGreater(len(csv_df), 0)
        self.assertGreater(len(daily_df), 0)
        self.assertEqual(
            payload["groups"][0]["series"]["IH2612"]["points"][-1][0],
            "2026-12-15 15:00",
        )


if __name__ == "__main__":
    unittest.main()
