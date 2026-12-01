import json
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from quant_agents.config import Config
from quant_agents.data_client import DataClient
from quant_agents import data_client


class FakeFrame:
    def __init__(self, records):
        self.records = records
        self.empty = not records

    def to_json(self, **kwargs):
        return json.dumps(self.records)


class FakePro:
    def __init__(self, failures=0):
        self.failures = failures
        self.calls = 0

    def daily(self, **params):
        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError("temporary provider failure")
        return FakeFrame(
            [
                {
                    "ts_code": params["ts_code"],
                    "trade_date": "20250102",
                    "close": 10.0,
                    "pct_chg": 1.0,
                }
            ]
        )


class DataClientTests(unittest.TestCase):
    def test_retries_then_uses_cache(self):
        old_retries = Config.TUSHARE_MAX_RETRIES
        old_delay = Config.TUSHARE_RETRY_BASE_SECONDS
        old_ttl = Config.TUSHARE_CACHE_TTL_HOURS
        try:
            Config.TUSHARE_MAX_RETRIES = 3
            Config.TUSHARE_RETRY_BASE_SECONDS = 0
            Config.TUSHARE_CACHE_TTL_HOURS = 24
            with tempfile.TemporaryDirectory() as directory:
                provider = FakePro(failures=2)
                client = DataClient(pro=provider, cache_dir=directory, sleep_fn=lambda _: None)
                first = client.get_daily("TEST.SZ", "20250101", "20250131")
                self.assertEqual(provider.calls, 3)
                self.assertEqual(first[0]["ts_code"], "TEST.SZ")

                second_provider = FakePro()
                cached_client = DataClient(
                    pro=second_provider,
                    cache_dir=directory,
                    sleep_fn=lambda _: None,
                )
                second = cached_client.get_daily("TEST.SZ", "20250101", "20250131")
                self.assertEqual(second_provider.calls, 0)
                self.assertEqual(second, first)
                self.assertTrue(cached_client.request_log[0]["cache_hit"])
        finally:
            Config.TUSHARE_MAX_RETRIES = old_retries
            Config.TUSHARE_RETRY_BASE_SECONDS = old_delay
            Config.TUSHARE_CACHE_TTL_HOURS = old_ttl

    def test_membership_query_reaches_before_the_warmup_start(self):
        from datetime import datetime, timedelta

        codes = ["000001.SZ", "000002.SZ"]
        dates = []
        cursor = datetime.strptime("20241101", "%Y%m%d")
        end = datetime.strptime("20250228", "%Y%m%d")
        while cursor <= end:
            if cursor.weekday() < 5:
                dates.append(cursor.strftime("%Y%m%d"))
            cursor += timedelta(days=1)
        snapshots = ["20241101", "20241202", "20250102", "20250203"]
        index_weight_queries = []
        trade_cal_queries = []

        def records(endpoint, params, use_cache=True):
            start = params.get("start_date", "")
            finish = params.get("end_date", "99999999")
            if endpoint == "index_weight":
                index_weight_queries.append((start, finish))
                return [
                    {"trade_date": date, "con_code": code, "weight": 50.0}
                    for date in snapshots
                    if start <= date <= finish
                    for code in codes
                ]
            if endpoint == "trade_cal":
                trade_cal_queries.append((start, finish))
                return [{"cal_date": date} for date in dates if start <= date <= finish]
            if endpoint == "suspend_d":
                return []
            if endpoint in {"daily", "adj_factor", "stk_limit"}:
                rows = []
                for date in dates:
                    if not (start <= date <= finish):
                        continue
                    row = {"ts_code": params["ts_code"], "trade_date": date}
                    if endpoint == "daily":
                        row.update({"close": 10.0, "pct_chg": 0.1, "amount": 1000000})
                    elif endpoint == "adj_factor":
                        row["adj_factor"] = 1.0
                    else:
                        row.update({"up_limit": 11.0, "down_limit": 9.0})
                    rows.append(row)
                return rows
            return []

        with tempfile.TemporaryDirectory() as directory:
            client = DataClient(
                pro=object(), cache_dir=directory, sleep_fn=lambda _: None
            )
            with patch.object(client, "_query_records", side_effect=records):
                dataset = client.collect_csi500_research_data(
                    "20250101", "20250228", research_universe_size=2
                )
        fetch_start = dataset["fetch_start"]
        self.assertEqual(fetch_start, "20241102")
        self.assertLessEqual(index_weight_queries[0][0], fetch_start)
        self.assertTrue(trade_cal_queries)
        self.assertLessEqual(trade_cal_queries[0][0], fetch_start)
        self.assertEqual(trade_cal_queries[0][1], "20250228")
        self.assertEqual(dataset["trade_calendar"][0], "20241104")
        self.assertEqual(dataset["trade_calendar"][-1], "20250228")
        self.assertIn("20250101", dataset["trade_calendar"])
        earliest_snapshot = min(
            row["trade_date"] for row in dataset["research_membership"]
        )
        self.assertLessEqual(earliest_snapshot, fetch_start)
        self.assertEqual(earliest_snapshot, "20241101")

    def test_explicit_token_does_not_call_set_token(self):
        calls = {}

        class ExplicitApi:
            def __init__(self, token, timeout=30):
                calls["init"] = (token, timeout)

        client_mod = types.ModuleType("tushare.pro.client")
        client_mod.DataApi = ExplicitApi
        pro_mod = types.ModuleType("tushare.pro")
        pro_mod.client = client_mod
        tushare_mod = types.ModuleType("tushare")

        def set_token(token):
            calls["set_token"] = token

        tushare_mod.set_token = set_token
        tushare_mod.pro_api = lambda *_args, **_kwargs: calls.setdefault("pro_api", True)
        with patch.object(data_client, "_TUSHARE_INSTALLED", True), patch.object(
            data_client, "ts", tushare_mod
        ), patch.dict(
            sys.modules,
            {
                "tushare": tushare_mod,
                "tushare.pro": pro_mod,
                "tushare.pro.client": client_mod,
            },
        ):
            client = DataClient(token="explicit-token-value")
        self.assertEqual(calls["init"], ("explicit-token-value", 30))
        self.assertNotIn("set_token", calls)
        self.assertNotIn("pro_api", calls)
        self.assertIsInstance(client._pro, ExplicitApi)


if __name__ == "__main__":
    unittest.main()
