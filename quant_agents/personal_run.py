from __future__ import annotations

import copy
import inspect
import json
import math
import os
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable

from .audit import build_file_manifest, write_json_atomic
from .config import PROJECT_ROOT, Config
from .data_client import DataClient
from .input_validation import validate_research_input


class PersonalRunError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        gaps: list[str] | None = None,
        spent_usd: float | None = None,
    ):
        super().__init__(message)
        self.gaps = list(gaps or [])
        self.spent_usd = spent_usd


ARTIFACTS = (
    "command.json",
    "parameters.json",
    "sample_window.json",
    "nav.json",
    "positions.json",
    "cost_ledger.json",
    "oos_metrics.json",
    "ai_risk_summary.json",
    "diagnostics.json",
)
RESEARCH_DISCLAIMER = "研究模拟，不是实盘交易，也不会生成下单指令。"
MOCK_MARKER = "[MOCK]"
# A short risk critique. The output cap is written into Pi's models.json for
# this run's private agent dir, so the provider request itself is bounded. Its
# peak price plus the bounded input price is the amount reserved before the
# call, allowing a second call once the first charge is known.
PERSONAL_RISK_MAX_OUTPUT_TOKENS = 2048
# A critique below this token count is not usable; refuse before the call.
PERSONAL_RISK_MIN_OUTPUT_TOKENS = 64
# The critique input is this run's metrics JSON. Refuse to send a prompt above
# this fixed bound so the reserved per-call cost stays enforceable.
PERSONAL_RISK_PROMPT_MAX_BYTES = 64_000
# Upper bound for waiting on the cross-process budget lock.
BUDGET_LOCK_TIMEOUT_SECONDS = 60.0


def run_personal_cli(args: Any) -> int:
    result = run_personal(
        input_path=args.input,
        mock=bool(args.mock),
        argv=list(sys.argv),
    )
    _print_result(result)
    if result["exit_code"] != 0:
        print(f"\nFATAL: {result['error']}", file=sys.stderr)
    return int(result["exit_code"])


def run_personal(
    input_path: str,
    mock: bool,
    runs_root: str = "runs",
    argv: list[str] | None = None,
    env_paths: list[str] | None = None,
    budget_path: str | None = None,
    load_env: bool | None = None,
    ai_caller: Callable[[str, str, int], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run one personal backtest into its own runs/<run-id>/ directory.

    Institutional source-review, G1, and external-evidence gates are not evaluated.
    Python computes the backtest; a model is asked for a risk critique only after
    that result exists. Mock runs do not call a model or a data vendor.
    """
    run_id = "personal_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    run_dir = os.path.join(runs_root, run_id)
    os.makedirs(run_dir, exist_ok=True)
    should_load_env = (not mock) if load_env is None else load_env
    secrets: list[str] = []
    stage = "environment"
    try:
        if should_load_env:
            for path in _env_paths(env_paths):
                load_local_env(path)
        secrets = _secret_values()
        command = {
            "schema_version": 1,
            "argv": list(argv or ["python", "-m", "quant_agents", "run"]),
            "input_path": input_path,
            "personal": True,
            "mock": bool(mock),
            "live_trading": False,
            "disclaimer": RESEARCH_DISCLAIMER,
        }
        _write_json(os.path.join(run_dir, "command.json"), command, secrets)
        stage = "input"
        input_data = _read_input(input_path)
        validate_personal_research_input(input_data)
        _write_parameters(run_dir, input_data, mock)
        stage = "data"
        dataset = (
            _build_mock_dataset(input_data)
            if mock
            else _load_real_dataset(input_data)
        )
        _enforce_data_gates(dataset, input_data)
        _write_market_data(run_dir, dataset, mock, secrets)
        stage = "backtest"
        result, robustness, resolved = _run_engine(dataset, input_data)
        _label_engine_result(result, dataset, mock)
        _write_backtest_artifacts(
            run_dir,
            dataset,
            result,
            robustness,
            resolved,
            mock,
        )
        stage = "ai_risk_summary"
        ai_summary = _write_ai_summary(
            run_dir,
            result,
            robustness,
            mock=mock,
            budget_path=budget_path or _default_budget_path(),
            ai_caller=ai_caller,
            secrets=secrets,
        )
        diagnostics = _diagnostics(
            run_dir=run_dir,
            status="completed",
            exit_code=0,
            stage="completed",
            mock=mock,
            dataset=dataset,
            result=result,
            robustness=robustness,
            ai_summary=ai_summary,
            error="",
        )
        _write_json(os.path.join(run_dir, "diagnostics.json"), diagnostics, secrets)
        return {
            "exit_code": 0,
            "run_id": run_id,
            "run_dir": run_dir,
            "error": "",
            "mock": bool(mock),
            "diagnostics": diagnostics,
        }
    except Exception as exc:
        error = _redact(str(exc), secrets or _secret_values())
        diagnostics = _diagnostics(
            run_dir=run_dir,
            status="failed",
            exit_code=2,
            stage=stage,
            mock=mock,
            dataset=None,
            result=None,
            robustness=None,
            ai_summary=_read_json_object(os.path.join(run_dir, "ai_risk_summary.json")),
            error=error,
            data_gaps=list(getattr(exc, "gaps", []) or []),
        )
        _write_json(os.path.join(run_dir, "diagnostics.json"), diagnostics, secrets)
        return {
            "exit_code": 2,
            "run_id": run_id,
            "run_dir": run_dir,
            "error": error,
            "mock": bool(mock),
            "diagnostics": diagnostics,
        }


def load_local_env(path: str) -> list[str]:
    """Load KEY=VALUE pairs without overriding the process environment."""
    loaded: list[str] = []
    if not path or not os.path.isfile(path):
        return loaded
    try:
        with open(path, "rb") as file:
            text = file.read().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PersonalRunError(
            f"cannot read environment file {os.path.basename(path)}: invalid UTF-8"
        ) from exc
    except OSError as exc:
        raise PersonalRunError(
            f"cannot read environment file {os.path.basename(path)}: {exc.__class__.__name__}"
        ) from exc
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not _env_key_ok(key) or key in os.environ:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ[key] = value
        loaded.append(key)
    return loaded


def validate_personal_research_input(payload: dict[str, Any]) -> None:
    """Keep the strategy shape and out-of-sample contract, and skip two institutional blocks.

    The original pipeline still calls validate_research_input, which requires
    human review and a parameter search count of zero. Personal runs accept
    those two fields and continue to reject a malformed strategy.
    """
    if not isinstance(payload, dict):
        raise PersonalRunError("input must be a JSON object")
    relaxed = copy.deepcopy(payload)
    governance = relaxed.get("governance")
    if isinstance(governance, dict):
        governance["human_review_required"] = True
    controls = relaxed.get("validation_controls")
    if isinstance(controls, dict):
        # The shared validator still requires the institutional preset. The
        # original payload keeps the declared policy and search count.
        controls["parameter_search_count"] = 0
        controls["parameter_selection_policy"] = "pre_registered_no_search"
    try:
        validate_research_input(relaxed)
    except ValueError as exc:
        raise PersonalRunError(str(exc)) from exc


def _run_engine(
    dataset: dict[str, Any],
    input_data: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    from .backtest_validation import run_robustness_validation
    from .research_engine import run_momentum_backtest

    resolved = _resolved_engine_settings(input_data)
    engine_kwargs = {
        "records": dataset["prices"],
        "start_date": resolved["start_date"],
        "end_date": resolved["end_date"],
        "max_positions": resolved["max_positions"],
        "lookback_days": resolved["lookback_trade_days"],
        "rebalance_days": resolved["rebalance_trade_days"],
        "cost_model": input_data.get("execution_controls", {}).get("cost_model"),
        "membership_records": dataset["research_membership"],
        "limit_records": dataset["limits"],
        "suspension_records": dataset["suspensions"],
        "suspension_source_present": dataset.get("suspension_source_present") is True,
        "minimum_daily_amount_cny": float(
            input_data.get("execution_controls", {}).get(
                "minimum_daily_amount_cny", 50_000_000
            )
        ),
        "simulation_notional_cny": float(
            input_data.get("execution_controls", {}).get(
                "simulation_notional_cny", 10_000_000
            )
        ),
        "max_participation_rate": float(
            input_data.get("execution_controls", {}).get("max_participation_rate", 0.05)
        ),
        "require_tradeability_data": True,
        "execution_price_policy": "prior_close_after_signal_lag",
        "price_limit_fill_policy": "directional_close_conservative",
        "order_time_in_force": "DAY",
        "unfilled_order_policy": "cancel_at_session_end_recompute_next_rebalance",
        "round_lot_enforced": True,
        "t_plus_one_enforced": True,
        "signal_to_execution_lag_trade_days": 1,
    }
    result = run_momentum_backtest(**engine_kwargs)
    robustness = run_robustness_validation(
        baseline=result,
        validation_controls=input_data.get("validation_controls", {}),
        engine_kwargs=engine_kwargs,
        enforce_parameter_preregistration=False,
    )
    return result, robustness, resolved


def _build_mock_dataset(input_data: dict[str, Any]) -> dict[str, Any]:
    resolved = _resolved_engine_settings(input_data)
    start = datetime.strptime(resolved["start_date"], "%Y%m%d")
    end = datetime.strptime(resolved["end_date"], "%Y%m%d")
    warmup_days = max(60, resolved["lookback_trade_days"] * 3)
    dates = _weekdays(start - timedelta(days=warmup_days), end)
    if len(dates) <= resolved["lookback_trade_days"] + 30:
        raise PersonalRunError(
            "mock date range cannot cover warmup, holdout, and walk-forward windows"
        )
    universe = resolved["research_universe_size"]
    codes = [f"{index:06d}.SZ" for index in range(1, universe + 1)]
    prices: list[dict[str, Any]] = []
    limits: list[dict[str, Any]] = []
    factors: list[dict[str, Any]] = []
    for code_index, code in enumerate(codes):
        close = round(10.0 + code_index * 0.37, 2)
        daily_return = 0.00035 + (universe - code_index) * 0.00003
        for trade_date in dates:
            close = round(close * (1.0 + daily_return), 2)
            prices.append(
                {
                    "ts_code": code,
                    "trade_date": trade_date,
                    "close": close,
                    "pct_chg": round(daily_return * 100.0, 6),
                    "amount": 200_000,
                }
            )
            limits.append(
                {
                    "ts_code": code,
                    "trade_date": trade_date,
                    "up_limit": round(close * 1.1, 2),
                    "down_limit": round(close * 0.9, 2),
                }
            )
            factors.append(
                {"ts_code": code, "trade_date": trade_date, "adj_factor": 1.0}
            )
    membership = []
    for trade_date in _month_snapshots(dates):
        for code in codes:
            membership.append(
                {
                    "trade_date": trade_date,
                    "ts_code": code,
                    "weight": round(100.0 / universe, 4),
                }
            )
    in_window = [value for value in dates if resolved["start_date"] <= value <= resolved["end_date"]]
    return {
        "data_mode": "MOCK",
        "marker": MOCK_MARKER,
        "index_code": Config.TUSHARE_INDEX_CODE,
        "requested_start": resolved["start_date"],
        "requested_end": resolved["end_date"],
        "fetch_start": dates[0],
        "actual_start": in_window[0],
        "actual_end": in_window[-1],
        "expected_latest_trade_date": in_window[-1],
        "freshness_lag_trade_days": 0,
        "trade_calendar": dates,
        "trade_date_count": len(in_window),
        "universe_size": universe,
        "selected_universe_size": universe,
        "successful_price_codes": universe,
        "constituent_snapshot_count": len({row["trade_date"] for row in membership}),
        "coverage_ratio": 1.0,
        "limit_coverage_ratio": 1.0,
        "data_quality": "GOOD",
        "constituents": membership,
        "research_membership": membership,
        "prices": prices,
        "limits": limits,
        "suspensions": [],
        "adjustment_factors": factors,
        "daily_basic": [],
        "request_log": [
            {
                "endpoint": "mock",
                "params": {
                    "since": resolved["start_date"],
                    "until": resolved["end_date"],
                },
                "cache_hit": False,
                "rows": len(prices),
                "note": "[MOCK] synthetic bars; no Tushare request was made",
            }
        ],
        "errors": [],
        "notes": [
            "[MOCK] 行情、成分、涨跌停和复权因子均为确定性合成数据。",
            "点时成分、信号滞后、T+1、停牌、涨跌停和交易成本仍由 Python 引擎执行。",
        ],
    }


def _load_real_dataset(input_data: dict[str, Any]) -> dict[str, Any]:
    token = os.environ.get("TUSHARE_TOKEN") or Config.TUSHARE_TOKEN
    if not token:
        raise PersonalRunError(
            "TUSHARE_TOKEN is not set. Add it to the local .env or the process "
            "environment. Personal real mode does not invent market data."
        )
    resolved = _resolved_engine_settings(input_data)
    client = DataClient(token=token)
    if not client.available():
        raise PersonalRunError(
            "Tushare is unavailable. The pinned client package is missing or the "
            "credential was rejected before a research snapshot could be built."
        )
    try:
        dataset = client.collect_csi500_research_data(
            start_date=resolved["start_date"],
            end_date=resolved["end_date"],
            research_universe_size=resolved["research_universe_size"],
            lookback_trade_days=resolved["lookback_trade_days"],
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise PersonalRunError(
            "Tushare research data is insufficient: " + _redact(str(exc), _secret_values())
        ) from exc
    if not dataset.get("prices") or not dataset.get("research_membership"):
        detail = "; ".join(str(item) for item in dataset.get("errors", [])[-3:]) or (
            "prices or point-in-time membership came back empty"
        )
        raise PersonalRunError("Tushare research data is insufficient: " + detail)
    dataset["data_mode"] = "REAL_TUSHARE"
    dataset["marker"] = None
    dataset["notes"] = [
        "Point-in-time CSI 500 membership comes from monthly index_weight snapshots.",
        "No broker connection is used. This is research simulation only.",
    ]
    return dataset


def _request_errors(dataset: dict[str, Any], endpoint: str) -> list[dict[str, Any]]:
    rows = []
    for row in dataset.get("request_log") or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("endpoint") or "") != endpoint:
            continue
        if row.get("error"):
            rows.append(row)
    return rows


def _critical_data_gaps(dataset: dict[str, Any]) -> list[str]:
    """Name query failures and missing point-in-time or adjustment coverage.

    An empty suspension list without a suspend_d error is a normal empty
    calendar. The same empty list with an error is a failed query.
    """
    gaps: list[str] = []
    for endpoint, label in (
        ("adj_factor", "复权因子 adj_factor"),
        ("suspend_d", "停牌 suspend_d"),
        ("index_weight", "成分快照 index_weight"),
        ("daily", "日线 daily"),
        ("trade_cal", "交易日历 trade_cal"),
    ):
        errors = _request_errors(dataset, endpoint)
        if not errors:
            continue
        detail = "; ".join(str(row.get("error")) for row in errors)
        note = (
            "（带 error 的空记录是查询失败，不是正常的空响应）"
            if endpoint == "suspend_d"
            else ""
        )
        gaps.append(f"{label} 查询失败（{detail}）。{note}")
    prices = [row for row in dataset.get("prices") or [] if isinstance(row, dict)]
    factors = [
        row for row in dataset.get("adjustment_factors") or [] if isinstance(row, dict)
    ]
    positive_factors = {
        (str(row.get("ts_code")), str(row.get("trade_date")))
        for row in factors
        if row.get("ts_code")
        and row.get("trade_date")
        and _positive_number(row.get("adj_factor"))
    }
    price_keys = {
        (str(row.get("ts_code")), str(row.get("trade_date")))
        for row in prices
        if row.get("ts_code") and row.get("trade_date")
    }
    if not price_keys:
        gaps.append("行情为空，无法核对预热和回测窗口的点时数据。")
    else:
        covered = len(price_keys & positive_factors)
        if covered < len(price_keys):
            gaps.append(
                "复权覆盖 "
                f"{covered}/{len(price_keys)}，"
                f"{len(price_keys) - covered} 个证券交易日没有有效且为正的 adj_factor。"
                "不能用无法验证的原价计算收益。"
            )
    membership = [
        row for row in dataset.get("research_membership") or [] if isinstance(row, dict)
    ]
    member_codes = {str(row.get("ts_code")) for row in membership if row.get("ts_code")}
    priced_codes = {str(row.get("ts_code")) for row in prices if row.get("ts_code")}
    missing_codes = sorted(member_codes - priced_codes)
    if missing_codes:
        gaps.append("在库证券缺少行情：" + ", ".join(missing_codes[:8]))
    snapshots = sorted(
        {str(row.get("trade_date")) for row in membership if row.get("trade_date")}
    )
    price_dates = sorted(
        {str(row.get("trade_date")) for row in prices if row.get("trade_date")}
    )
    fetch_start = str(dataset.get("fetch_start") or dataset.get("requested_start") or "")
    requested_start = str(dataset.get("requested_start") or fetch_start)
    requested_end = str(dataset.get("requested_end") or "")
    calendar = sorted(
        {str(value) for value in dataset.get("trade_calendar") or [] if value}
    )
    if not calendar:
        gaps.append("交易日历为空，无法核对预热和回测窗口的日线覆盖。")
    elif price_dates:
        coverage_start = fetch_start or price_dates[0]
        coverage_end = price_dates[-1]
        expected_dates = [
            value for value in calendar if coverage_start <= value <= coverage_end
        ]
        price_date_set = set(price_dates)
        missing_dates = [
            value for value in expected_dates if value not in price_date_set
        ]
        if missing_dates:
            shown = ", ".join(missing_dates[:8])
            suffix = "" if len(missing_dates) <= 8 else " ..."
            gaps.append(
                "日线缺少交易日："
                f"{shown}{suffix}（共 {len(missing_dates)} 个）。"
                "全市场日线缺口会在净值中被静默跳过。"
            )
    if not snapshots:
        gaps.append("点时成分快照为空，预热和样本内外都没有可生效的成分。")
    else:
        earliest = snapshots[0]
        if fetch_start and earliest > fetch_start:
            gaps.append(
                "预热起点之前没有已生效成分快照："
                f"最早快照={earliest}，预热起点={fetch_start}。"
            )
        if requested_start and earliest > requested_start:
            gaps.append(
                "样本内外没有可覆盖的点时成分："
                f"最早快照={earliest}，样本起点={requested_start}，样本终点={requested_end or 'missing'}。"
            )
        if requested_start and snapshots[-1] < requested_start:
            gaps.append(
                "样本内外没有已生效的点时成分快照："
                f"最新快照={snapshots[-1]}，样本起点={requested_start}，样本终点={requested_end or 'missing'}。"
            )
        if price_dates and earliest > price_dates[0]:
            gaps.append(
                "行情早于最早成分快照："
                f"最早行情={price_dates[0]}，最早快照={earliest}。"
            )
    return gaps


def _enforce_data_gates(dataset: dict[str, Any], input_data: dict[str, Any]) -> None:
    controls = input_data.get("data_controls", {})
    minimum_quality = str(controls.get("minimum_data_quality", "GOOD")).upper()
    quality_rank = {"POOR": 0, "PARTIAL": 1, "GOOD": 2}
    if quality_rank.get(str(dataset.get("data_quality")), -1) < quality_rank.get(
        minimum_quality, 2
    ):
        raise PersonalRunError(
            "data quality gate failed: "
            f"{dataset.get('data_quality')} < {minimum_quality}"
        )
    max_staleness = int(controls.get("max_staleness_trade_days", 0))
    lag = int(dataset.get("freshness_lag_trade_days", 0))
    if lag > max_staleness:
        raise PersonalRunError(
            "data freshness gate failed: "
            f"actual_end={dataset.get('actual_end')}, "
            f"expected_end={dataset.get('expected_latest_trade_date')}, "
            f"lag={lag} trade days, allowed={max_staleness}"
        )
    dataset["suspension_source_present"] = not _request_errors(dataset, "suspend_d")
    gaps = _critical_data_gaps(dataset)
    if gaps:
        raise PersonalRunError(
            "关键行情不足，已在计算指标和调用 AI 之前停止：" + " | ".join(gaps),
            gaps=gaps,
        )


def _write_market_data(
    run_dir: str,
    dataset: dict[str, Any],
    mock: bool,
    secrets: list[str] | None = None,
) -> None:
    market_dir = os.path.join(run_dir, "market_data")
    os.makedirs(market_dir, exist_ok=True)
    record_files = {
        "prices.json": dataset["prices"],
        "constituents.json": dataset["constituents"],
        "research_membership.json": dataset["research_membership"],
        "daily_basic.json": dataset.get("daily_basic", []),
        "limits.json": dataset["limits"],
        "suspensions.json": dataset["suspensions"],
        "adjustment_factors.json": dataset.get("adjustment_factors", []),
        "data_requests.json": dataset.get("request_log", []),
    }
    for filename, records in record_files.items():
        _write_json(
            os.path.join(market_dir, filename),
            {
                "schema_version": 1,
                "data_mode": "MOCK" if mock else "REAL_TUSHARE",
                "marker": MOCK_MARKER if mock else None,
                "records": records,
            },
            secrets,
        )
    summary = {
        "schema_version": 1,
        "data_mode": "MOCK" if mock else "REAL_TUSHARE",
        "marker": MOCK_MARKER if mock else None,
        "data_quality": dataset.get("data_quality"),
        "coverage": {
            "requested_start": dataset.get("requested_start"),
            "requested_end": dataset.get("requested_end"),
            "fetch_start": dataset.get("fetch_start"),
            "actual_start": dataset.get("actual_start"),
            "actual_end": dataset.get("actual_end"),
            "trade_date_count": dataset.get("trade_date_count"),
            "coverage_ratio": dataset.get("coverage_ratio"),
            "limit_coverage_ratio": dataset.get("limit_coverage_ratio"),
            "freshness_lag_trade_days": dataset.get("freshness_lag_trade_days"),
            "selected_universe_size": dataset.get("selected_universe_size"),
            "constituent_snapshot_count": dataset.get("constituent_snapshot_count"),
        },
        "notes": dataset.get("notes", []),
        "disclaimer": RESEARCH_DISCLAIMER,
    }
    _write_json(os.path.join(market_dir, "manifest.json"), summary, secrets)
    snapshot = build_file_manifest(
        market_dir,
        list(record_files),
        metadata={
            "provider": "MOCK" if mock else "Tushare Pro",
            "index_code": dataset.get("index_code") or Config.TUSHARE_INDEX_CODE,
            "requested_start": dataset.get("requested_start"),
            "requested_end": dataset.get("requested_end"),
            "fetch_start": dataset.get("fetch_start"),
            "point_in_time_membership": True,
            "row_counts": {name: len(records) for name, records in record_files.items()},
        },
    )
    _write_json(os.path.join(market_dir, "snapshot_manifest.json"), snapshot, secrets)
    dataset["snapshot_id"] = snapshot["snapshot_id"]


def _label_engine_result(
    result: dict[str, Any],
    dataset: dict[str, Any],
    mock: bool,
) -> None:
    result["snapshot_id"] = dataset.get("snapshot_id")
    result["live_trading"] = False
    result["disclaimer"] = RESEARCH_DISCLAIMER
    if mock:
        result["data_mode"] = "MOCK"
        result["marker"] = MOCK_MARKER
        result["metrics_source"] = "PYTHON_ENGINE_ON_SYNTHETIC_BARS"
        summary = str(result.get("summary", "")).strip()
        if not summary.startswith(MOCK_MARKER):
            result["summary"] = f"{MOCK_MARKER} {summary}".strip()
    else:
        result["data_mode"] = "REAL_TUSHARE"
        result["marker"] = None
        result["metrics_source"] = "PYTHON_ENGINE_ON_TUSHARE"


def _write_backtest_artifacts(
    run_dir: str,
    dataset: dict[str, Any],
    result: dict[str, Any],
    robustness: dict[str, Any],
    resolved: dict[str, Any],
    mock: bool,
) -> None:
    mode = "MOCK" if mock else "REAL_TUSHARE"
    marker = MOCK_MARKER if mock else None
    split = robustness.get("chronological_split", {})
    _write_json(
        os.path.join(run_dir, "sample_window.json"),
        {
            "schema_version": 1,
            "data_mode": mode,
            "marker": marker,
            "requested": {
                "since": dataset.get("requested_start"),
                "until": dataset.get("requested_end"),
            },
            "fetch_start": dataset.get("fetch_start"),
            "actual_start": dataset.get("actual_start"),
            "actual_end": dataset.get("actual_end"),
            "trade_date_count": dataset.get("trade_date_count"),
            "performance_period": result.get("backtest_period"),
            "chronological_split": split,
            "resolved": resolved,
            "point_in_time_membership": True,
            "disclaimer": RESEARCH_DISCLAIMER,
        },
    )
    initial_notional = float(resolved["simulation_notional_cny"])
    _write_json(
        os.path.join(run_dir, "nav.json"),
        {
            "schema_version": 1,
            "data_mode": mode,
            "marker": marker,
            "initial_notional_cny": initial_notional,
            "total_return": result.get("total_return"),
            "annualized_return": result.get("annualized_return"),
            "sharpe_ratio": result.get("sharpe_ratio"),
            "max_drawdown": result.get("max_drawdown"),
            "turnover": result.get("turnover"),
            "trade_count": result.get("trade_count"),
            "points": [
                {
                    "trade_date": row.get("trade_date"),
                    "nav": round(initial_notional * float(row.get("strategy_index", 0.0)), 4),
                    "strategy_index": row.get("strategy_index"),
                    "benchmark_index": row.get("benchmark_index"),
                    "invested_ratio": row.get("invested_ratio"),
                    "transaction_cost_ratio": row.get("transaction_cost_ratio"),
                }
                for row in result.get("equity_curve", [])
                if isinstance(row, dict)
            ],
            "disclaimer": RESEARCH_DISCLAIMER,
        },
    )
    _write_json(
        os.path.join(run_dir, "positions.json"),
        {
            "schema_version": 1,
            "data_mode": mode,
            "marker": marker,
            "snapshots": [
                {
                    "signal_window_end": row.get("signal_window_end"),
                    "execution_date": row.get("execution_date"),
                    "effective_date": row.get("effective_date"),
                    "membership_as_of": row.get("membership_as_of"),
                    "selected_codes": row.get("selected_codes", []),
                    "position_count": row.get("position_count"),
                    "invested_ratio": row.get("invested_ratio"),
                    "turnover": row.get("turnover"),
                }
                for row in result.get("rebalance_log", [])
                if isinstance(row, dict)
            ],
            "disclaimer": RESEARCH_DISCLAIMER,
        },
    )
    _write_json(
        os.path.join(run_dir, "cost_ledger.json"),
        {
            "schema_version": 1,
            "data_mode": mode,
            "marker": marker,
            "snapshot_id": result.get("snapshot_id"),
            "cost_summary": result.get("cost_summary", {}),
            "records": result.get("cost_ledger", []),
            "disclaimer": RESEARCH_DISCLAIMER,
        },
    )
    scenarios = {
        row.get("scenario_id"): row
        for row in robustness.get("scenarios", [])
        if isinstance(row, dict)
    }
    holdout = scenarios.get("holdout_baseline", {})
    _write_json(
        os.path.join(run_dir, "oos_metrics.json"),
        {
            "schema_version": 1,
            "data_mode": mode,
            "marker": marker,
            "decision": robustness.get("decision"),
            "chronological_split": split,
            "holdout_metrics": holdout.get("metrics", {}),
            "failed_checks": robustness.get("failed_checks", []),
            "walk_forward": {
                "decision": robustness.get("walk_forward", {}).get("decision"),
                "fold_count": robustness.get("walk_forward", {}).get("fold_count"),
                "passing_fold_count": robustness.get("walk_forward", {}).get(
                    "passing_fold_count"
                ),
                "scenario_count": robustness.get("walk_forward", {}).get("scenario_count"),
            },
            "disclaimer": RESEARCH_DISCLAIMER,
        },
    )
    stored_result = dict(result)
    stored_result["robustness_validation"] = {
        "decision": robustness.get("decision"),
        "chronological_split": split,
        "failed_checks": robustness.get("failed_checks", []),
    }
    _write_json(os.path.join(run_dir, "backtest_result.json"), stored_result)


def _write_ai_summary(
    run_dir: str,
    result: dict[str, Any],
    robustness: dict[str, Any],
    mock: bool,
    budget_path: str,
    ai_caller: Callable[[str, str, int], dict[str, Any]] | None,
    secrets: list[str],
) -> dict[str, Any]:
    timeout_seconds = _configured_timeout_seconds()
    daily_budget_usd = _configured_daily_budget_usd()
    token_cap = _configured_token_cap()
    base = {
        "schema_version": 1,
        "role": "risk_critique_after_python_backtest",
        "timeout_seconds": timeout_seconds,
        "timeout_env": "PI_TIMEOUT_SECONDS",
        "daily_budget_usd": daily_budget_usd,
        "daily_budget_env": "MAX_LLM_COST_USD_PER_RUN",
        "max_total_tokens": token_cap,
        "max_output_tokens": PERSONAL_RISK_MAX_OUTPUT_TOKENS,
        "live_trading": False,
        "disclaimer": RESEARCH_DISCLAIMER,
    }
    if mock:
        payload = {
            **base,
            "status": "skipped_mock",
            "data_mode": "MOCK",
            "marker": MOCK_MARKER,
            "model_called": False,
            "summary": (
                "[MOCK] 未调用模型。合成回测只证明个人入口已接通 Python 引擎；"
                "收益、回撤、换手和样本外指标不能当作真实市场结论。"
            ),
            "challenges": [
                "[MOCK] 没有使用 Tushare 点时行情，不能外推到真实中证 500。",
                "[MOCK] 成本、停牌和涨跌停只在合成路径上被执行，不能代替真实成交。",
            ],
        }
        _write_json(os.path.join(run_dir, "ai_risk_summary.json"), payload, secrets)
        return payload

    # The provider does not quote a call until after it is sent. Under the
    # ledger lock, price billable input first, take the smaller of the
    # remaining daily balance and MAX_LLM_COST_USD_PER_CALL (when set), and
    # derive the largest output cap that budget can pay for. The same cap is
    # written to Pi's models.json so the provider request itself is bounded.
    system_prompt = _risk_system_prompt()
    user_prompt = json.dumps(_risk_metrics(result, robustness), ensure_ascii=False)
    prompt_bytes = len(system_prompt.encode("utf-8")) + len(user_prompt.encode("utf-8"))
    if prompt_bytes > PERSONAL_RISK_PROMPT_MAX_BYTES:
        raise PersonalRunError(
            "risk critique prompt exceeds the fixed request bound: "
            f"{prompt_bytes} > {PERSONAL_RISK_PROMPT_MAX_BYTES} bytes"
        )
    per_call_limit = _configured_call_limit_usd(daily_budget_usd)
    base["per_call_limit_usd"] = round(float(per_call_limit), 8)
    base["request_cost_cap_usd"] = 0.0
    try:
        plan = _reserve_planned_call(
            budget_path,
            prompt_bytes,
            daily_budget_usd,
            per_call_limit,
        )
    except PersonalRunError as exc:
        snapshot = _budget_snapshot(budget_path)
        spent = exc.spent_usd if exc.spent_usd is not None else snapshot["spent_usd"]
        _write_json(
            os.path.join(run_dir, "ai_risk_summary.json"),
            {
                **base,
                "status": "budget_exceeded",
                "data_mode": "REAL_TUSHARE",
                "marker": None,
                "model_called": False,
                "max_output_tokens": 0,
                "summary": str(exc),
                "challenges": [],
                "usage": _usage_amounts(
                    spent_usd=float(spent),
                    reserved_usd=float(snapshot["reserved_usd"]),
                ),
            },
            secrets,
        )
        raise

    maximum_call = float(plan["reserved_usd"])
    request_output_tokens = int(plan["max_output_tokens"])
    reservation_id = str(plan["reservation_id"])
    base["max_output_tokens"] = request_output_tokens
    base["request_cost_cap_usd"] = maximum_call
    base["budget_date"] = plan["reservation_date"]
    base["billable_input_tokens"] = plan["input_tokens"]

    api_key = os.environ.get("DEEPSEEK_API_KEY") or Config.DEEPSEEK_API_KEY
    if not api_key:
        _settle_call_budget(
            budget_path,
            maximum_call,
            0.0,
            reservation_id=reservation_id,
        )
        raise PersonalRunError(
            "DEEPSEEK_API_KEY is not set. Add it to the local .env or the process "
            "environment. The Python backtest was kept; no model call was made."
        )
    os.environ["DEEPSEEK_API_KEY"] = api_key
    caller = ai_caller or _pi_risk_critique_caller(run_dir)
    try:
        model_result = _invoke_risk_caller(
            caller,
            system_prompt,
            user_prompt,
            timeout_seconds,
            request_output_tokens,
        )
    except Exception as exc:
        snapshot = _budget_snapshot(budget_path)
        _write_json(
            os.path.join(run_dir, "ai_risk_summary.json"),
            {
                **base,
                "status": "call_unreconciled",
                "data_mode": "REAL_TUSHARE",
                "marker": None,
                "model_called": True,
                "summary": _redact(str(exc), secrets),
                "challenges": [],
                "usage": _usage_amounts(
                    spent_usd=float(snapshot["spent_usd"]),
                    reserved_usd=float(snapshot["reserved_usd"]),
                ),
            },
            secrets,
        )
        raise PersonalRunError(
            "AI risk summary failed and its cost could not be reconciled; "
            "the reserved daily budget was kept: " + _redact(str(exc), secrets)
        ) from exc
    if not isinstance(model_result, dict):
        model_result = {"ok": False, "error": "model result was not an object"}
    usage_payload = model_result.get("usage")
    if _has_reported_usage(usage_payload):
        report = _usage_report(usage_payload)
        reported = float(report.get("budget_cost_usd") or 0.0)
        # A non-finite provider charge is treated as unknown: the reservation
        # is kept instead of writing an unreadable ledger amount.
        actual: float | None = (
            reported if math.isfinite(reported) and reported >= 0 else None
        )
    else:
        report = {"total_tokens": 0, "budget_cost_usd": 0.0}
        actual = None
    state = _settle_call_budget(
        budget_path,
        maximum_call,
        actual,
        reservation_id=reservation_id,
    )
    parsed = model_result.get("parsed") if isinstance(model_result.get("parsed"), dict) else {}
    summary = str(parsed.get("summary") or model_result.get("result_text") or "").strip()
    challenges = parsed.get("challenges") if isinstance(parsed.get("challenges"), list) else []
    over_tokens = int(report.get("total_tokens", 0) or 0) > token_cap
    held = float(state["spent_usd"]) + float(state["reserved_usd"])
    over_daily = held > daily_budget_usd + 1e-9
    if not model_result.get("ok"):
        status = "failed"
    elif actual is None or over_tokens or over_daily:
        status = "budget_exceeded"
    else:
        status = "completed"
    payload = {
        **base,
        "status": status,
        "data_mode": "REAL_TUSHARE",
        "marker": None,
        "model_called": True,
        "provider": model_result.get("provider"),
        "model": model_result.get("model"),
        "elapsed_s": model_result.get("elapsed_s"),
        "overall_risk_level": parsed.get("overall_risk_level"),
        "challenges": [str(item) for item in challenges],
        "summary": summary,
        "budget_date": state.get("date"),
        "reservation_exceeded": bool(
            actual is not None and actual > maximum_call + 1e-9
        ),
        "usage": _usage_amounts(
            spent_usd=float(state["spent_usd"]),
            reserved_usd=float(state["reserved_usd"]),
            total_tokens=int(report.get("total_tokens", 0) or 0),
            budget_cost_usd=0.0 if actual is None else float(actual),
        ),
        "budget_gate": "passed" if status == "completed" else "failed",
    }
    _write_json(os.path.join(run_dir, "ai_risk_summary.json"), payload, secrets)
    if not model_result.get("ok"):
        raise PersonalRunError(
            "AI risk summary failed: "
            + _redact(str(model_result.get("error", "unknown model error")), secrets)
        )
    if status != "completed":
        raise PersonalRunError(
            "personal LLM budget exceeded after the risk critique: "
            f"daily_spent_usd={state['spent_usd']} reserved_usd={state['reserved_usd']} "
            f"limit_usd={daily_budget_usd} "
            f"total_tokens={report.get('total_tokens', 0)} cap={token_cap}"
        )
    return payload


def _positive_number(value: Any) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and number > 0


def _invoke_risk_caller(
    caller: Callable[..., dict[str, Any]],
    system_prompt: str,
    user_prompt: str,
    timeout: int,
    max_output_tokens: int,
) -> dict[str, Any]:
    try:
        parameters = inspect.signature(caller).parameters
    except (TypeError, ValueError):
        parameters = {}
    if "max_output_tokens" in parameters:
        return caller(
            system_prompt,
            user_prompt,
            timeout,
            max_output_tokens=max_output_tokens,
        )
    return caller(system_prompt, user_prompt, timeout)


def _pi_risk_critique_caller(run_dir: str) -> Callable[..., dict[str, Any]]:
    """Bind the request cap to a per-run Pi config directory."""

    def call(
        system_prompt: str,
        user_prompt: str,
        timeout: int,
        max_output_tokens: int = PERSONAL_RISK_MAX_OUTPUT_TOKENS,
    ) -> dict[str, Any]:
        from .pi_client import PiClient

        return PiClient(
            timeout=timeout,
            state_dir=os.path.join(run_dir, "pi_runtime"),
        ).agent_turn_json(
            "personal-risk-critique",
            system_prompt,
            user_prompt,
            timeout=timeout,
            max_output_tokens=max_output_tokens,
        )

    return call


def _planned_call(
    prompt_bytes: int,
    remaining_usd: float,
    per_call_limit_usd: float,
    hard_output_cap: int = PERSONAL_RISK_MAX_OUTPUT_TOKENS,
) -> dict[str, Any]:
    """Price billable input, then derive the output cap this budget can pay for.

    The spendable amount is min(remaining daily balance, per-call limit). Input
    cost is charged first from that amount; the rest buys output tokens at the
    approved output rate. UTF-8 bytes / 2 is a conservative token estimate for
    mixed English/Chinese JSON; 512 tokens cover Pi's request framing. The
    contingency multiplier is part of both the reservation and the cap so the
    ledger and the request limit use the same envelope.
    """
    remaining = float(remaining_usd)
    per_call = float(per_call_limit_usd)
    if not math.isfinite(remaining) or not math.isfinite(per_call) or per_call <= 0:
        raise PersonalRunError(
            "personal LLM budget configuration is not a finite positive number; "
            "the model call was refused"
        )
    contingency = float(Config.DEEPSEEK_BUDGET_CONTINGENCY_MULTIPLIER)
    input_rate = float(Config.DEEPSEEK_INPUT_CACHE_MISS_USD_PER_M)
    output_rate = float(Config.DEEPSEEK_OUTPUT_USD_PER_M)
    if (
        not math.isfinite(contingency)
        or contingency < 1.0
        or not math.isfinite(input_rate)
        or input_rate <= 0
        or not math.isfinite(output_rate)
        or output_rate <= 0
    ):
        raise PersonalRunError(
            "personal LLM pricing configuration is not finite and positive; "
            "the model call was refused"
        )
    input_tokens = 512 + (max(0, int(prompt_bytes)) + 1) // 2
    input_cost = input_tokens * input_rate / 1_000_000
    output_price = output_rate / 1_000_000
    call_budget = min(remaining, per_call)
    if call_budget <= 0:
        raise PersonalRunError(
            "personal daily LLM budget exhausted: "
            f"remaining_usd={round(remaining, 8)} "
            f"per_call_limit_usd={per_call}. "
            "The Python backtest was kept; the model was not called.",
            spent_usd=None,
        )
    raw_budget = call_budget / contingency
    if raw_budget <= input_cost:
        raise PersonalRunError(
            "personal daily LLM budget exhausted: billable input "
            f"({input_tokens} tokens, {round(input_cost, 8)} USD) exceeds the "
            f"spendable {round(call_budget, 8)} USD for this call. "
            "The Python backtest was kept; the model was not called.",
            spent_usd=None,
        )
    affordable_output = int((raw_budget - input_cost) / output_price)
    max_output = min(int(hard_output_cap), affordable_output)
    minimum_output = min(PERSONAL_RISK_MIN_OUTPUT_TOKENS, int(hard_output_cap))
    if max_output < minimum_output:
        raise PersonalRunError(
            "personal daily LLM budget exhausted: only "
            f"{max_output} output tokens fit in {round(call_budget, 8)} USD, "
            f"below the minimum {minimum_output}. "
            "The Python backtest was kept; the model was not called.",
            spent_usd=None,
        )
    reserved = round((input_cost + max_output * output_price) * contingency, 8)
    return {
        "input_tokens": input_tokens,
        "input_cost_usd": round(input_cost, 8),
        "max_output_tokens": int(max_output),
        "reserved_usd": reserved,
        "call_budget_usd": round(call_budget, 8),
        "contingency_multiplier": contingency,
    }


def _risk_system_prompt() -> str:
    return (
        "You review a finished A-share research backtest. Python already computed "
        "every number. Do not change, recompute, or invent metrics. Challenge "
        "lookahead bias, trading costs, concentration, liquidity, and out-of-sample "
        "fragility. Return one JSON object with keys overall_risk_level "
        "(LOW, MEDIUM, or HIGH), challenges (array of strings), and summary (string). "
        "This is research simulation, not a trading instruction."
    )


def _risk_metrics(result: dict[str, Any], robustness: dict[str, Any]) -> dict[str, Any]:
    cost = result.get("cost_summary", {})
    return {
        "backtest_period": result.get("backtest_period"),
        "total_return": result.get("total_return"),
        "annualized_return": result.get("annualized_return"),
        "sharpe_ratio": result.get("sharpe_ratio"),
        "max_drawdown": result.get("max_drawdown"),
        "turnover": result.get("turnover"),
        "trade_count": result.get("trade_count"),
        "total_cost_cny": cost.get("total_cost_cny"),
        "cost_model_id": cost.get("model_id"),
        "oos_decision": robustness.get("decision"),
        "chronological_split": robustness.get("chronological_split"),
        "failed_checks": robustness.get("failed_checks"),
        "limitations": result.get("limitations"),
        "disclaimer": RESEARCH_DISCLAIMER,
    }


def _write_parameters(run_dir: str, input_data: dict[str, Any], mock: bool) -> None:
    _write_json(
        os.path.join(run_dir, "parameters.json"),
        {
            "schema_version": 1,
            "data_mode": "MOCK" if mock else "REAL_TUSHARE",
            "marker": MOCK_MARKER if mock else None,
            "input": input_data,
            "resolved": _resolved_engine_settings(input_data),
            "gates_bypassed": _bypassed_gates(),
            "live_trading": False,
            "disclaimer": RESEARCH_DISCLAIMER,
        },
    )


def _diagnostics(
    run_dir: str,
    status: str,
    exit_code: int,
    stage: str,
    mock: bool,
    dataset: dict[str, Any] | None,
    result: dict[str, Any] | None,
    robustness: dict[str, Any] | None,
    ai_summary: dict[str, Any] | None,
    error: str,
    data_gaps: list[str] | None = None,
) -> dict[str, Any]:
    metrics = {}
    if result:
        metrics = {
            "total_return": result.get("total_return"),
            "annualized_return": result.get("annualized_return"),
            "sharpe_ratio": result.get("sharpe_ratio"),
            "max_drawdown": result.get("max_drawdown"),
            "turnover": result.get("turnover"),
            "trade_count": result.get("trade_count"),
            "metrics_source": result.get("metrics_source"),
        }
    return {
        "schema_version": 1,
        "status": status,
        "exit_code": exit_code,
        "stage": stage,
        "data_mode": "MOCK" if mock else "REAL_TUSHARE",
        "marker": MOCK_MARKER if mock else None,
        "error": error,
        "data_gaps": list(data_gaps or []),
        "gates_bypassed": _bypassed_gates(),
        "engine": "quant_agents.research_engine.run_momentum_backtest",
        "validation": "quant_agents.backtest_validation.run_robustness_validation",
        "market_rules": [
            "point_in_time_membership",
            "signal_lag",
            "t_plus_one",
            "suspension",
            "price_limit",
            "transaction_cost",
        ],
        "credentials": {
            "tushare_token_set": bool(os.environ.get("TUSHARE_TOKEN") or Config.TUSHARE_TOKEN),
            "deepseek_api_key_set": bool(
                os.environ.get("DEEPSEEK_API_KEY") or Config.DEEPSEEK_API_KEY
            ),
        },
        "sample_window": {
            "requested_start": None if dataset is None else dataset.get("requested_start"),
            "requested_end": None if dataset is None else dataset.get("requested_end"),
            "actual_start": None if dataset is None else dataset.get("actual_start"),
            "actual_end": None if dataset is None else dataset.get("actual_end"),
        },
        "metrics": metrics,
        "oos_decision": None if robustness is None else robustness.get("decision"),
        "ai": {
            "model_called": bool(ai_summary and ai_summary.get("model_called")),
            "status": None if ai_summary is None else ai_summary.get("status"),
        },
        "artifacts": _written_artifacts(run_dir),
        "this_run_used_real_tushare": (not mock) and status == "completed",
        "live_trading": False,
        "disclaimer": RESEARCH_DISCLAIMER,
    }


def _resolved_engine_settings(input_data: dict[str, Any]) -> dict[str, Any]:
    params = input_data.get("strategy_params", {})
    controls = input_data.get("execution_controls", {})
    date_range = input_data.get("date_range", {})
    rebalance = str(params.get("rebalance", "biweekly")).lower()
    rebalance_days = {"weekly": 5, "biweekly": 10, "monthly": 20}.get(rebalance, 10)
    max_positions = max(1, min(int(params.get("max_positions", 20)), 50))
    return {
        "start_date": str(date_range.get("since", "")).replace("-", ""),
        "end_date": str(date_range.get("until", "")).replace("-", ""),
        "max_positions": max_positions,
        "research_universe_size": int(
            params.get("research_universe_size", max(30, max_positions * 2))
        ),
        "lookback_trade_days": max(5, min(int(params.get("lookback_trade_days", 20)), 120)),
        "rebalance": rebalance,
        "rebalance_trade_days": rebalance_days,
        "simulation_notional_cny": float(controls.get("simulation_notional_cny", 10_000_000)),
        "signal_to_execution_lag_trade_days": 1,
    }


def _written_artifacts(run_dir: str) -> list[str]:
    names = [
        name
        for name in ARTIFACTS
        if name == "diagnostics.json" or os.path.isfile(os.path.join(run_dir, name))
    ]
    if os.path.isfile(os.path.join(run_dir, "backtest_result.json")):
        names.append("backtest_result.json")
    if os.path.isfile(os.path.join(run_dir, "market_data", "snapshot_manifest.json")):
        names.append("market_data/snapshot_manifest.json")
    return names


def _read_json_object(path: str) -> dict[str, Any] | None:
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as file:
            payload = json.load(file)
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _read_input(path: str) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as file:
            payload = json.load(file)
    except (OSError, json.JSONDecodeError) as exc:
        raise PersonalRunError(f"cannot read strategy input {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise PersonalRunError("strategy input must be a JSON object")
    return payload


def _bypassed_gates() -> list[str]:
    return [
        "source_revision",
        "source_review",
        "secret_scan_receipt",
        "data_license_evidence",
        "research_protocol_evidence",
        "experiment_registry",
        "execution_cost_evidence",
        "seven_agent_pipeline",
    ]


def _env_paths(explicit: list[str] | None) -> list[str]:
    if explicit is not None:
        return list(explicit)
    paths = [os.path.abspath(".env")]
    project_env = os.path.join(str(PROJECT_ROOT), ".env")
    if project_env not in paths:
        paths.append(project_env)
    return paths


def _env_key_ok(key: str) -> bool:
    return bool(key) and key.replace("_", "").isalnum() and not key[0].isdigit()


def _secret_values() -> list[str]:
    values: list[str] = []
    for name in ("TUSHARE_TOKEN", "DEEPSEEK_API_KEY"):
        for candidate in (os.environ.get(name, ""), getattr(Config, name, "")):
            if isinstance(candidate, str) and len(candidate) >= 8 and candidate not in values:
                values.append(candidate)
    return values


def _redact(text: str, secrets: list[str]) -> str:
    redacted = text
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def _redact_obj(value: Any, secrets: list[str]) -> Any:
    if isinstance(value, str):
        return _redact(value, secrets)
    if isinstance(value, list):
        return [_redact_obj(item, secrets) for item in value]
    if isinstance(value, dict):
        redacted = {}
        for key, item in value.items():
            redacted_key = _redact(key, secrets) if isinstance(key, str) else key
            redacted[redacted_key] = _redact_obj(item, secrets)
        return redacted
    return value


def _write_json(path: str, payload: Any, secrets: list[str] | None = None) -> None:
    active = list(secrets or [])
    for secret in _secret_values():
        if secret not in active:
            active.append(secret)
    write_json_atomic(path, _redact_obj(payload, active))


def _configured_timeout_seconds() -> int:
    raw = os.environ.get("PI_TIMEOUT_SECONDS")
    try:
        value = Config.PI_TIMEOUT_SECONDS if raw in (None, "") else int(raw)
    except (TypeError, ValueError) as exc:
        raise PersonalRunError(
            "PI_TIMEOUT_SECONDS must be a positive integer"
        ) from exc
    if value <= 0:
        raise PersonalRunError("PI_TIMEOUT_SECONDS must be positive")
    return value


def _configured_daily_budget_usd() -> float:
    raw = os.environ.get("MAX_LLM_COST_USD_PER_RUN")
    try:
        value = Config.MAX_LLM_COST_USD_PER_RUN if raw in (None, "") else float(raw)
    except (TypeError, ValueError) as exc:
        raise PersonalRunError(
            "MAX_LLM_COST_USD_PER_RUN must be a finite positive number"
        ) from exc
    if not math.isfinite(float(value)) or value <= 0:
        raise PersonalRunError(
            "MAX_LLM_COST_USD_PER_RUN must be a finite positive number"
        )
    return float(value)


def _configured_call_limit_usd(daily_budget_usd: float) -> float:
    """Optional per-call ceiling; unset means the whole daily limit is spendable."""
    raw = os.environ.get("MAX_LLM_COST_USD_PER_CALL")
    if raw in (None, ""):
        return float(daily_budget_usd)
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise PersonalRunError(
            "MAX_LLM_COST_USD_PER_CALL must be a finite positive number"
        ) from exc
    if not math.isfinite(value) or value <= 0:
        raise PersonalRunError(
            "MAX_LLM_COST_USD_PER_CALL must be a finite positive number"
        )
    return min(value, float(daily_budget_usd))


def _configured_token_cap() -> int:
    raw = os.environ.get("MAX_LLM_TOTAL_TOKENS_PER_RUN")
    try:
        value = Config.MAX_LLM_TOTAL_TOKENS_PER_RUN if raw in (None, "") else int(raw)
    except (TypeError, ValueError) as exc:
        raise PersonalRunError(
            "MAX_LLM_TOTAL_TOKENS_PER_RUN must be a positive integer"
        ) from exc
    if value <= 0:
        raise PersonalRunError("MAX_LLM_TOTAL_TOKENS_PER_RUN must be positive")
    return value


def _default_budget_path() -> str:
    return os.path.join(str(PROJECT_ROOT), ".cache", "personal-llm", "daily_budget.json")


_BUDGET_LOCKS: dict[str, threading.Lock] = {}
_BUDGET_LOCKS_GUARD = threading.Lock()


def _budget_thread_lock(path: str) -> threading.Lock:
    # flock on this host does not exclude threads in the same process.
    key = os.path.abspath(path)
    with _BUDGET_LOCKS_GUARD:
        lock = _BUDGET_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _BUDGET_LOCKS[key] = lock
        return lock


def _lock_ledger(lock) -> None:
    if os.name == "nt":
        import msvcrt

        deadline = time.monotonic() + BUDGET_LOCK_TIMEOUT_SECONDS
        while True:
            try:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise PersonalRunError(
                        "personal daily LLM budget lock timed out; the model call was refused"
                    )
                time.sleep(0.05)
    try:
        import fcntl
    except ImportError as exc:
        raise PersonalRunError(
            "no cross-process file lock is available on this platform; "
            "the model call was refused"
        ) from exc

    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)


def _unlock_ledger(lock) -> None:
    if os.name == "nt":
        import msvcrt

        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _with_budget(path: str, mutator: Callable[[], Any]) -> Any:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory or ".", exist_ok=True)
    lock_path = path + ".lock"
    with _budget_thread_lock(path):
        with open(lock_path, "a+b") as lock:
            if lock.read(1) == b"":
                lock.write(b"\0")
                lock.flush()
            lock.seek(0)
            _lock_ledger(lock)
            try:
                return mutator()
            finally:
                _unlock_ledger(lock)


def _budget_today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _ledger_amount(value: Any, label: str) -> float:
    try:
        amount = float(value)
    except (TypeError, ValueError) as exc:
        raise PersonalRunError(
            f"personal daily LLM budget ledger amount {label} is unreadable; "
            "the model call was refused"
        ) from exc
    if not math.isfinite(amount) or amount < 0:
        raise PersonalRunError(
            f"personal daily LLM budget ledger amount {label} is not finite; "
            "the model call was refused"
        )
    return amount


def _budget_state(path: str) -> dict[str, Any]:
    today = _budget_today()
    if not os.path.isfile(path):
        return {
            "schema_version": 3,
            "date": today,
            "spent_usd": 0.0,
            "reserved_usd": 0.0,
            "daily": {},
            "reservations": {},
        }
    try:
        with open(path, "r", encoding="utf-8") as file:
            payload = json.load(file)
    except (OSError, json.JSONDecodeError) as exc:
        raise PersonalRunError(
            "personal daily LLM budget ledger is unreadable; the model call was refused"
        ) from exc
    if not isinstance(payload, dict):
        raise PersonalRunError(
            "personal daily LLM budget ledger is unreadable; the model call was refused"
        )
    try:
        schema_version = int(payload.get("schema_version", 1))
    except (TypeError, ValueError):
        schema_version = 1
    if schema_version >= 3:
        daily_payload = payload.get("daily") or {}
        reservations_payload = payload.get("reservations") or {}
        if not isinstance(daily_payload, dict) or not isinstance(
            reservations_payload, dict
        ):
            raise PersonalRunError(
                "personal daily LLM budget ledger is unreadable; "
                "the model call was refused"
            )
        daily: dict[str, float] = {}
        for day, value in daily_payload.items():
            key = str(day)
            if not key:
                raise PersonalRunError(
                    "personal daily LLM budget ledger has an invalid date; "
                    "the model call was refused"
                )
            daily[key] = _ledger_amount(value, f"daily[{key}]")
        reservations: dict[str, dict[str, Any]] = {}
        for reservation_id, item in reservations_payload.items():
            if not isinstance(item, dict):
                raise PersonalRunError(
                    "personal daily LLM budget ledger has an invalid reservation; "
                    "the model call was refused"
                )
            day = str(item.get("date") or "")
            if not day:
                raise PersonalRunError(
                    "personal daily LLM budget ledger has a reservation without a date; "
                    "the model call was refused"
                )
            reservations[str(reservation_id)] = {
                "date": day,
                "amount_usd": _ledger_amount(
                    item.get("amount_usd"), f"reservation[{reservation_id}]"
                ),
            }
    else:
        # v1/v2 kept a single spent/reserved pair for one date. Preserve a
        # same-day reservation as an identified legacy record so a later
        # settlement cannot release a different call's hold.
        spent = _ledger_amount(payload.get("spent_usd", 0.0), "spent_usd")
        reserved = _ledger_amount(payload.get("reserved_usd", 0.0), "reserved_usd")
        ledger_date = str(payload.get("date") or today)
        daily = {ledger_date: spent} if spent else {}
        reservations = {}
        if ledger_date == today and reserved > 0:
            reservations[f"legacy:{today}"] = {
                "date": today,
                "amount_usd": reserved,
            }
    today_spent = round(float(daily.get(today, 0.0)), 8)
    today_reserved = round(
        sum(
            float(item["amount_usd"])
            for item in reservations.values()
            if item["date"] == today
        ),
        8,
    )
    return {
        "schema_version": 3,
        "date": today,
        "spent_usd": today_spent,
        "reserved_usd": today_reserved,
        "daily": daily,
        "reservations": reservations,
    }


def _store_budget(path: str, state: dict[str, Any]) -> None:
    today = str(state.get("date") or _budget_today())
    daily_payload = state.get("daily") or {}
    reservations_payload = state.get("reservations") or {}
    daily: dict[str, float] = {}
    for day, value in daily_payload.items():
        key = str(day)
        daily[key] = round(_ledger_amount(value, f"daily[{key}]"), 8)
    reservations: dict[str, dict[str, Any]] = {}
    for reservation_id, item in reservations_payload.items():
        if not isinstance(item, dict):
            raise PersonalRunError(
                "personal daily LLM budget ledger has an invalid reservation; "
                "the model call was refused"
            )
        key = str(reservation_id)
        day = str(item.get("date") or "")
        if not day:
            raise PersonalRunError(
                "personal daily LLM budget ledger has a reservation without a date; "
                "the model call was refused"
            )
        reservations[key] = {
            "date": day,
            "amount_usd": round(
                _ledger_amount(item.get("amount_usd"), f"reservation[{key}]"), 8
            ),
        }
    today_spent = round(float(daily.get(today, 0.0)), 8)
    today_reserved = round(
        sum(
            float(item["amount_usd"])
            for item in reservations.values()
            if item["date"] == today
        ),
        8,
    )
    write_json_atomic(
        path,
        {
            "schema_version": 3,
            "date": today,
            "spent_usd": today_spent,
            "reserved_usd": today_reserved,
            "daily": daily,
            "reservations": reservations,
        },
    )


def _add_reservation(state: dict[str, Any], amount: float) -> str:
    reservation_id = uuid.uuid4().hex
    state["reservations"][reservation_id] = {
        "date": state["date"],
        "amount_usd": round(float(amount), 8),
    }
    return reservation_id


def _match_reservation(
    state: dict[str, Any],
    amount: float,
    reservation_id: str | None,
) -> tuple[str, dict[str, Any]]:
    reservations = state["reservations"]
    if reservation_id is not None:
        key = str(reservation_id)
        reservation = reservations.get(key)
        if reservation is None:
            raise PersonalRunError(
                "personal LLM reservation was not found; the charge was not settled"
            )
        if abs(float(reservation["amount_usd"]) - amount) > 1e-9:
            raise PersonalRunError(
                "personal LLM reservation amount does not match; "
                "the charge was not settled"
            )
        return key, reservation
    candidates = [
        (key, item)
        for key, item in reservations.items()
        if abs(float(item["amount_usd"]) - amount) <= 1e-9
    ]
    if not candidates:
        raise PersonalRunError(
            "no matching personal LLM reservation; the charge was not settled"
        )
    candidates.sort(key=lambda pair: (pair[1]["date"], pair[0]))
    return candidates[0]


def _budget_snapshot(path: str) -> dict[str, Any]:
    def read() -> dict[str, Any]:
        state = _budget_state(path)
        return {
            "date": state["date"],
            "spent_usd": round(float(state["spent_usd"]), 8),
            "reserved_usd": round(float(state["reserved_usd"]), 8),
        }

    return _with_budget(path, read)


def _reserve_call_budget(path: str, maximum_cost: float, limit: float) -> str:
    """Hold the maximum cost of one call, or refuse before the call is sent.

    Returns the reservation id. Settlement must name that id (or, for legacy
    callers, the amount) so one call's hold can never release another's.
    """
    maximum = float(maximum_cost)
    daily_limit = float(limit)
    if (
        not math.isfinite(maximum)
        or maximum <= 0
        or not math.isfinite(daily_limit)
        or daily_limit <= 0
    ):
        raise PersonalRunError(
            "personal LLM budget configuration is not a finite positive number; "
            "the model call was refused"
        )

    def mutate() -> str:
        state = _budget_state(path)
        spent = float(state["spent_usd"])
        reserved = float(state["reserved_usd"])
        remaining = daily_limit - spent - reserved
        if remaining + 1e-9 < maximum:
            raise PersonalRunError(
                "personal daily LLM budget exhausted: "
                f"spent_usd={round(spent, 8)} reserved_usd={round(reserved, 8)} "
                f"remaining_usd={round(remaining, 8)} "
                f"maximum_call_usd={maximum} limit_usd={daily_limit}. "
                "The Python backtest was kept; the model was not called.",
                spent_usd=round(spent, 8),
            )
        reservation_id = _add_reservation(state, maximum)
        _store_budget(path, state)
        return reservation_id

    return _with_budget(path, mutate)


def _reserve_planned_call(
    path: str,
    prompt_bytes: int,
    limit: float,
    per_call_limit: float,
) -> dict[str, Any]:
    """Atomically price one critique and hold its input-plus-output cost.

    The output cap is derived from the balance that remains at reservation
    time, so the request limit and the ledger cannot drift apart. A refusal
    happens before any provider request. The returned reservation id and date
    bind the later settlement to this call and this accounting day.
    """
    daily_limit = float(limit)
    if not math.isfinite(daily_limit) or daily_limit <= 0:
        raise PersonalRunError(
            "personal LLM budget configuration is not a finite positive number; "
            "the model call was refused"
        )

    def mutate() -> dict[str, Any]:
        state = _budget_state(path)
        spent = float(state["spent_usd"])
        reserved = float(state["reserved_usd"])
        remaining = daily_limit - spent - reserved
        try:
            plan = _planned_call(prompt_bytes, remaining, per_call_limit)
        except PersonalRunError as exc:
            exc.spent_usd = round(spent, 8)
            raise
        reservation_id = _add_reservation(state, float(plan["reserved_usd"]))
        _store_budget(path, state)
        return {
            **plan,
            "reservation_id": reservation_id,
            "reservation_date": state["date"],
            "spent_usd": round(spent, 8),
            "remaining_usd": round(remaining, 8),
        }

    return _with_budget(path, mutate)


def _settle_call_budget(
    path: str,
    reserved_amount: float,
    actual: float | None,
    reservation_id: str | None = None,
) -> dict[str, Any]:
    """Replace one reservation with a known charge; keep it when unknown.

    A known charge is always recorded even when it exceeds the reservation or
    the daily limit: the provider already billed it. The charge is booked to
    the reservation's accounting date, never to whatever date happens to be
    current. An unknown charge keeps that reservation held so a retry cannot
    spend the headroom again. Passing reservation_id is the normal path; the
    amount-only fallback exists for older callers and picks the oldest matching
    reservation.
    """
    reserved = float(reserved_amount)
    if not math.isfinite(reserved) or reserved < 0:
        raise PersonalRunError(
            "personal LLM reservation is not finite; the model call was refused"
        )
    amount = None if actual is None else float(actual)
    if amount is not None and (not math.isfinite(amount) or amount < 0):
        # A non-finite provider charge is not a usable settlement; keep the
        # reservation held rather than corrupting the ledger.
        amount = None

    def mutate() -> dict[str, Any]:
        state = _budget_state(path)
        key, reservation = _match_reservation(state, reserved, reservation_id)
        reservation_date = str(reservation["date"])
        if amount is None:
            reconciled = False
            within_reservation = None
        else:
            state["reservations"].pop(key, None)
            daily = state["daily"]
            daily[reservation_date] = round(
                float(daily.get(reservation_date, 0.0)) + amount, 8
            )
            reconciled = True
            within_reservation = amount <= float(reservation["amount_usd"]) + 1e-9
        _store_budget(path, state)
        day_spent = round(float(state["daily"].get(reservation_date, 0.0)), 8)
        day_reserved = round(
            sum(
                float(item["amount_usd"])
                for item in state["reservations"].values()
                if item["date"] == reservation_date
            ),
            8,
        )
        return {
            "reservation_id": key,
            "date": reservation_date,
            "spent_usd": day_spent,
            "reserved_usd": day_reserved,
            "reconciled": reconciled,
            "within_reservation": within_reservation,
        }

    return _with_budget(path, mutate)


def _usage_amounts(
    *,
    spent_usd: float,
    reserved_usd: float,
    total_tokens: int = 0,
    budget_cost_usd: float = 0.0,
) -> dict[str, Any]:
    return {
        "total_tokens": int(total_tokens),
        "budget_cost_usd": round(float(budget_cost_usd), 8),
        "daily_spent_usd": round(float(spent_usd), 8),
        "daily_reserved_usd": round(float(reserved_usd), 8),
    }


def _usage_report(usage: dict[str, Any]) -> dict[str, Any]:
    from .operations import aggregate_model_usage

    return aggregate_model_usage([{"agent": "personal_risk_critique", "usage": usage}])


def _has_reported_usage(usage: Any) -> bool:
    """True when the response carries token counts or an explicit provider cost."""
    if not isinstance(usage, dict) or not usage:
        return False
    for key in (
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "prompt_tokens",
        "completion_tokens",
        "inputTokens",
        "outputTokens",
        "totalTokens",
    ):
        try:
            if float(usage.get(key) or 0) > 0:
                return True
        except (TypeError, ValueError):
            continue
    cost = usage.get("cost")
    if isinstance(cost, dict):
        for key in ("total", "total_cost", "totalCost"):
            if key not in cost:
                continue
            try:
                float(cost.get(key) or 0)
                return True
            except (TypeError, ValueError):
                continue
    return False


def _weekdays(start: datetime, end: datetime) -> list[str]:
    dates = []
    cursor = start
    while cursor <= end:
        if cursor.weekday() < 5:
            dates.append(cursor.strftime("%Y%m%d"))
        cursor += timedelta(days=1)
    return dates


def _month_snapshots(dates: list[str]) -> list[str]:
    snapshots = []
    seen_months: set[str] = set()
    for trade_date in dates:
        month = trade_date[:6]
        if month not in seen_months:
            snapshots.append(trade_date)
            seen_months.add(month)
    return snapshots


def _print_result(result: dict[str, Any]) -> None:
    mock = bool(result.get("mock"))
    prefix = "[MOCK] " if mock else ""
    print(f"{prefix}personal backtest {result['diagnostics']['status']}")
    print(f"run_dir: {result['run_dir']}")
    print(f"mode: {'[MOCK]' if mock else 'REAL'}")
    print("live_trading: false")
    metrics = result["diagnostics"].get("metrics") or {}
    if metrics:
        print(
            "metrics: "
            f"total_return={metrics.get('total_return')} "
            f"max_drawdown={metrics.get('max_drawdown')} "
            f"turnover={metrics.get('turnover')} "
            f"trade_count={metrics.get('trade_count')}"
        )
    print(f"oos_decision: {result['diagnostics'].get('oos_decision')}")
    print(f"ai_status: {result['diagnostics'].get('ai', {}).get('status')}")
    print("artifacts:")
    recorded = result.get("diagnostics", {}).get("artifacts")
    names = recorded if isinstance(recorded, list) else list(ARTIFACTS)
    run_dir = str(result.get("run_dir") or "")
    for name in names:
        if isinstance(name, str) and name and os.path.isfile(os.path.join(run_dir, name)):
            print(f"  {name}")
    if mock:
        print("[MOCK] synthetic result; real Tushare coverage is not proven")
