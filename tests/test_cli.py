import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from quant_agents.__main__ import cmd_health, cmd_run, main
from quant_agents.config import Config
from quant_agents.input_validation import validate_research_input
from quant_agents.personal_run import (
    PersonalRunError,
    _build_mock_dataset,
    _enforce_data_gates,
    _configured_call_ceiling_usd,
    _print_result,
    _reserve_call_budget,
    _write_ai_summary,
    _write_market_data,
    run_personal,
    validate_personal_research_input,
)


class CliHealthTests(unittest.TestCase):
    def setUp(self):
        # cmd_health stops at the Windows CPython 3.11 contract before later
        # gates. These tests cover gate order, so the contract is satisfied here.
        self.runtime_patch = patch(
            "quant_agents.__main__.inspect_python_runtime",
            return_value={
                "ok": True,
                "errors": [],
                "target": "windows-cpython-3.11-project-venv",
                "executable": "test-python",
                "implementation": "CPython",
                "python_version": "3.11.0",
                "requirements_lock_sha256": "a" * 64,
                "locked_package_count": 32,
            },
        )
        self.runtime_patch.start()
        self.addCleanup(self.runtime_patch.stop)

    @staticmethod
    def _args(**overrides):
        values = {
            "mock": False,
            "runtime_only": False,
            "no_tushare": False,
            "no_ping": False,
            "input": "strategy_round.example.json",
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_source_failure_stops_before_license_data_and_pi(self):
        source = {
            "release_ready": False,
            "head_commit": None,
            "reason": "no controlled commit",
        }
        with patch(
            "quant_agents.__main__.collect_source_provenance", return_value=source
        ), patch(
            "quant_agents.__main__.evaluate_secret_scan_receipt",
            return_value={"ok": True, "errors": [], "receipt_summary": {}},
        ), patch(
            "quant_agents.__main__.evaluate_source_review_decision",
            return_value={"review_claim_valid": True, "status": "valid"},
        ), patch(
            "quant_agents.__main__.evaluate_data_license"
        ) as license_gate, patch(
            "quant_agents.__main__.evaluate_research_protocol"
        ) as protocol_gate, patch(
            "quant_agents.__main__.evaluate_execution_cost_evidence"
        ) as cost_gate, patch(
            "quant_agents.pi_client.PiClient.inspect_runtime"
        ) as pi_runtime, redirect_stdout(io.StringIO()):
            exit_code = cmd_health(self._args())
        self.assertEqual(exit_code, 1)
        license_gate.assert_not_called()
        protocol_gate.assert_not_called()
        cost_gate.assert_not_called()
        pi_runtime.assert_not_called()

    def test_license_failure_stops_before_tushare_and_pi(self):
        source = {
            "release_ready": True,
            "head_commit": "a" * 40,
            "reason": "clean committed source baseline",
        }
        with patch(
            "quant_agents.__main__.collect_source_provenance", return_value=source
        ), patch(
            "quant_agents.__main__.evaluate_secret_scan_receipt",
            return_value={"ok": True, "errors": [], "receipt_summary": {}},
        ), patch(
            "quant_agents.__main__.evaluate_source_review_decision",
            return_value={"review_claim_valid": True, "status": "valid"},
        ), patch(
            "quant_agents.__main__.evaluate_data_license",
            side_effect=RuntimeError("license missing"),
        ), patch(
            "quant_agents.__main__.evaluate_research_protocol"
        ) as protocol_gate, patch(
            "quant_agents.__main__.evaluate_execution_cost_evidence"
        ) as cost_gate, patch(
            "quant_agents.data_client.DataClient.health"
        ) as data_health, patch(
            "quant_agents.pi_client.PiClient.inspect_runtime"
        ) as pi_runtime, redirect_stdout(io.StringIO()):
            exit_code = cmd_health(self._args())
        self.assertEqual(exit_code, 1)
        protocol_gate.assert_not_called()
        cost_gate.assert_not_called()
        data_health.assert_not_called()
        pi_runtime.assert_not_called()

    def test_protocol_failure_stops_before_cost_tushare_and_pi(self):
        source = {
            "release_ready": True,
            "head_commit": "a" * 40,
            "reason": "clean committed source baseline",
        }
        with patch(
            "quant_agents.__main__.collect_source_provenance", return_value=source
        ), patch(
            "quant_agents.__main__.evaluate_secret_scan_receipt",
            return_value={"ok": True, "errors": [], "receipt_summary": {}},
        ), patch(
            "quant_agents.__main__.evaluate_source_review_decision",
            return_value={"review_claim_valid": True, "status": "valid"},
        ), patch(
            "quant_agents.__main__.evaluate_data_license",
            return_value={"status": "approved"},
        ), patch(
            "quant_agents.__main__.evaluate_research_protocol",
            side_effect=RuntimeError("protocol missing"),
        ), patch(
            "quant_agents.__main__.evaluate_execution_cost_evidence"
        ) as cost_gate, patch(
            "quant_agents.data_client.DataClient.health"
        ) as data_health, patch(
            "quant_agents.pi_client.PiClient.inspect_runtime"
        ) as pi_runtime, redirect_stdout(io.StringIO()):
            exit_code = cmd_health(self._args())
        self.assertEqual(exit_code, 1)
        cost_gate.assert_not_called()
        data_health.assert_not_called()
        pi_runtime.assert_not_called()

    def test_cost_calibration_failure_stops_before_tushare_and_pi(self):
        source = {
            "release_ready": True,
            "head_commit": "a" * 40,
            "reason": "clean committed source baseline",
        }
        with patch(
            "quant_agents.__main__.collect_source_provenance", return_value=source
        ), patch(
            "quant_agents.__main__.evaluate_secret_scan_receipt",
            return_value={"ok": True, "errors": [], "receipt_summary": {}},
        ), patch(
            "quant_agents.__main__.evaluate_source_review_decision",
            return_value={"review_claim_valid": True, "status": "valid"},
        ), patch(
            "quant_agents.__main__.evaluate_data_license",
            return_value={"status": "approved"},
        ), patch(
            "quant_agents.__main__.evaluate_research_protocol",
            return_value={
                "status": "approved_for_backtest",
                "protocol_id": "test-protocol",
                "protocol_version": 1,
            },
        ), patch(
            "quant_agents.__main__.evaluate_experiment_registry",
            return_value={
                "status": "ready_for_reservation",
                "registry_id": "registry-001",
            },
        ), patch(
            "quant_agents.__main__.evaluate_execution_cost_evidence",
            side_effect=RuntimeError("cost evidence missing"),
        ) as cost_gate, patch(
            "quant_agents.data_client.DataClient.health"
        ) as data_health, patch(
            "quant_agents.pi_client.PiClient.inspect_runtime"
        ) as pi_runtime, redirect_stdout(io.StringIO()):
            exit_code = cmd_health(self._args())
        self.assertEqual(exit_code, 1)
        cost_gate.assert_called_once()
        data_health.assert_not_called()
        pi_runtime.assert_not_called()

    def test_registry_failure_stops_before_cost_tushare_and_pi(self):
        source = {
            "release_ready": True,
            "head_commit": "a" * 40,
            "reason": "clean committed source baseline",
        }
        with patch(
            "quant_agents.__main__.collect_source_provenance", return_value=source
        ), patch(
            "quant_agents.__main__.evaluate_secret_scan_receipt",
            return_value={"ok": True, "errors": [], "receipt_summary": {}},
        ), patch(
            "quant_agents.__main__.evaluate_source_review_decision",
            return_value={"review_claim_valid": True, "status": "valid"},
        ), patch(
            "quant_agents.__main__.evaluate_data_license",
            return_value={"status": "approved"},
        ), patch(
            "quant_agents.__main__.evaluate_research_protocol",
            return_value={
                "status": "approved_for_backtest",
                "protocol_id": "test-protocol",
                "protocol_version": 1,
            },
        ), patch(
            "quant_agents.__main__.evaluate_experiment_registry",
            side_effect=RuntimeError("registry missing"),
        ), patch(
            "quant_agents.__main__.evaluate_execution_cost_evidence"
        ) as cost_gate, patch(
            "quant_agents.data_client.DataClient.health"
        ) as data_health, patch(
            "quant_agents.pi_client.PiClient.inspect_runtime"
        ) as pi_runtime, redirect_stdout(io.StringIO()):
            exit_code = cmd_health(self._args())
        self.assertEqual(exit_code, 1)
        cost_gate.assert_not_called()
        data_health.assert_not_called()
        pi_runtime.assert_not_called()

    def test_secret_scan_failure_stops_before_license_tushare_and_pi(self):
        source = {
            "release_ready": True,
            "head_commit": "a" * 40,
            "reason": "clean committed source baseline",
        }
        with patch(
            "quant_agents.__main__.collect_source_provenance", return_value=source
        ), patch(
            "quant_agents.__main__.evaluate_secret_scan_receipt",
            return_value={
                "ok": False,
                "errors": ["secret scan receipt is missing"],
                "receipt_summary": {},
            },
        ), patch(
            "quant_agents.__main__.evaluate_data_license"
        ) as license_gate, patch(
            "quant_agents.__main__.evaluate_research_protocol"
        ) as protocol_gate, patch(
            "quant_agents.__main__.evaluate_execution_cost_evidence"
        ) as cost_gate, patch(
            "quant_agents.data_client.DataClient.health"
        ) as data_health, patch(
            "quant_agents.pi_client.PiClient.inspect_runtime"
        ) as pi_runtime, redirect_stdout(io.StringIO()):
            exit_code = cmd_health(self._args())
        self.assertEqual(exit_code, 1)
        license_gate.assert_not_called()
        protocol_gate.assert_not_called()
        cost_gate.assert_not_called()
        data_health.assert_not_called()
        pi_runtime.assert_not_called()


class PersonalRunCliTests(unittest.TestCase):
    def test_run_help_shows_personal_mock_and_input(self):
        with patch.object(sys, "argv", ["quant_agents", "run", "--help"]):
            with redirect_stdout(io.StringIO()) as stdout:
                with self.assertRaises(SystemExit) as raised:
                    main()
        self.assertEqual(raised.exception.code, 0)
        help_text = stdout.getvalue()
        self.assertIn("--personal", help_text)
        self.assertIn("--mock", help_text)
        self.assertIn("--input", help_text)

    def test_run_without_personal_still_uses_pipeline(self):
        with tempfile.TemporaryDirectory() as directory:
            input_path = os.path.join(directory, "input.json")
            with open(input_path, "w", encoding="utf-8") as file:
                json.dump({"theme": "compat"}, file)
            args = SimpleNamespace(
                input=input_path,
                mock=True,
                runtime="pi",
                request_id=None,
                retry_of=None,
                personal=False,
            )
            previous = os.getcwd()
            os.chdir(directory)
            try:
                with patch(
                    "quant_agents.__main__.run_pipeline",
                    return_value={
                        "error_count": 0,
                        "success_count": 1,
                        "total_agents": 1,
                        "runtime": "mock",
                    },
                ) as pipeline, redirect_stdout(io.StringIO()):
                    exit_code = cmd_run(args)
            finally:
                os.chdir(previous)
        self.assertEqual(exit_code, 0)
        pipeline.assert_called_once()

    def test_personal_mock_writes_engine_artifacts_without_pipeline(self):
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        with tempfile.TemporaryDirectory() as directory:
            with patch("quant_agents.orchestrator.run_pipeline") as pipeline, patch(
                "quant_agents.governance.evaluate_data_license"
            ) as license_gate, patch(
                "quant_agents.pi_client.PiClient.agent_turn_json"
            ) as model_call:
                result = run_personal(
                    input_path=example,
                    mock=True,
                    runs_root=directory,
                    argv=[
                        "python",
                        "-m",
                        "quant_agents",
                        "run",
                        "--personal",
                        "--mock",
                        "--input",
                        "strategy_round.example.json",
                    ],
                    load_env=False,
                )
            self.assertEqual(result["exit_code"], 0, result["error"])
            pipeline.assert_not_called()
            license_gate.assert_not_called()
            model_call.assert_not_called()
            run_dir = result["run_dir"]
            for name in (
                "command.json",
                "parameters.json",
                "sample_window.json",
                "nav.json",
                "positions.json",
                "cost_ledger.json",
                "oos_metrics.json",
                "ai_risk_summary.json",
                "diagnostics.json",
            ):
                self.assertTrue(os.path.isfile(os.path.join(run_dir, name)), name)
            ai_summary = _read_json(run_dir, "ai_risk_summary.json")
            nav = _read_json(run_dir, "nav.json")
            positions = _read_json(run_dir, "positions.json")
            ledger = _read_json(run_dir, "cost_ledger.json")
            window = _read_json(run_dir, "sample_window.json")
            diagnostics = _read_json(run_dir, "diagnostics.json")
            self.assertEqual(ai_summary["marker"], "[MOCK]")
            self.assertFalse(ai_summary["model_called"])
            self.assertIn("[MOCK]", ai_summary["summary"])
            self.assertGreater(ai_summary["timeout_seconds"], 0)
            self.assertGreater(ai_summary["daily_budget_usd"], 0)
            self.assertEqual(nav["marker"], "[MOCK]")
            self.assertGreater(len(nav["points"]), 0)
            self.assertGreater(nav["trade_count"], 0)
            self.assertGreater(len(positions["snapshots"]), 0)
            self.assertLess(
                positions["snapshots"][0]["signal_window_end"],
                positions["snapshots"][0]["execution_date"],
            )
            self.assertGreater(ledger["cost_summary"]["total_cost_cny"], 0)
            split = window["chronological_split"]
            self.assertLess(split["development_end"], split["holdout_start"])
            self.assertFalse(diagnostics["this_run_used_real_tushare"])
            self.assertIn("source_review", diagnostics["gates_bypassed"])

    def test_personal_real_mode_reports_missing_tushare_credential(self):
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {"TUSHARE_TOKEN": "", "DEEPSEEK_API_KEY": ""}, clear=False):
                os.environ.pop("TUSHARE_TOKEN", None)
                with patch.object(Config, "TUSHARE_TOKEN", ""), patch.object(
                    Config, "DEEPSEEK_API_KEY", ""
                ):
                    result = run_personal(
                        input_path=example,
                        mock=False,
                        runs_root=directory,
                        env_paths=[],
                        load_env=True,
                    )
            self.assertEqual(result["exit_code"], 2)
            self.assertIn("TUSHARE_TOKEN", result["error"])
            diagnostics = _read_json(result["run_dir"], "diagnostics.json")
            self.assertEqual(diagnostics["status"], "failed")
            self.assertIn("TUSHARE_TOKEN", diagnostics["error"])
            self.assertNotIn("[MOCK]", diagnostics["error"])

    def test_personal_failure_redacts_credential_from_diagnostics(self):
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        token = "ts-secret-token-value"
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {"TUSHARE_TOKEN": token}, clear=False), patch.object(
                Config, "TUSHARE_TOKEN", token
            ), patch(
                "quant_agents.personal_run._load_real_dataset",
                side_effect=RuntimeError(f"provider echoed {token}"),
            ):
                result = run_personal(
                    input_path=example,
                    mock=False,
                    runs_root=directory,
                    env_paths=[],
                    load_env=False,
                )
            with open(
                os.path.join(result["run_dir"], "diagnostics.json"),
                encoding="utf-8",
            ) as file:
                blob = file.read()
        self.assertEqual(result["exit_code"], 2)
        self.assertNotIn(token, blob)
        self.assertNotIn(token, result["error"])
        self.assertIn("[REDACTED]", result["error"])

    def test_personal_real_ai_respects_daily_budget_and_timeout(self):
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        with open(example, encoding="utf-8") as file:
            synthetic = _build_mock_dataset(json.load(file))
        calls = []

        def caller(system_prompt, user_prompt, timeout):
            calls.append(
                {
                    "system_prompt": system_prompt,
                    "user_prompt": user_prompt,
                    "timeout": timeout,
                }
            )
            return {
                "ok": True,
                "parsed": {
                    "overall_risk_level": "MEDIUM",
                    "challenges": ["costs may dominate a flat tape"],
                    "summary": "Python metrics were not changed.",
                },
                "usage": {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30},
                "provider": "deepseek",
                "model": "deepseek-v4-pro",
                "elapsed_s": 0.01,
            }

        with tempfile.TemporaryDirectory() as directory:
            budget_path = os.path.join(directory, "budget.json")
            with open(budget_path, "w", encoding="utf-8") as file:
                json.dump(
                    {
                        "date": datetime.now().strftime("%Y-%m-%d"),
                        "spent_usd": 2.0,
                    },
                    file,
                )
            with patch.dict(
                os.environ, {"MAX_LLM_COST_USD_PER_RUN": "2", "PI_TIMEOUT_SECONDS": "45"}
            ), patch(
                "quant_agents.personal_run._load_real_dataset", return_value=synthetic
            ), patch(
                "quant_agents.pi_client.PiClient.agent_turn_json"
            ) as pi_call:
                blocked = run_personal(
                    input_path=example,
                    mock=False,
                    runs_root=os.path.join(directory, "blocked"),
                    env_paths=[],
                    load_env=False,
                    budget_path=budget_path,
                    ai_caller=caller,
                )
            self.assertEqual(blocked["exit_code"], 2)
            self.assertIn("daily LLM budget exhausted", blocked["error"])
            self.assertEqual(calls, [])
            pi_call.assert_not_called()
            blocked_nav = _read_json(blocked["run_dir"], "nav.json")
            self.assertGreater(len(blocked_nav["points"]), 0)

            with patch.dict(
                os.environ,
                {
                    "MAX_LLM_COST_USD_PER_RUN": "2",
                    "PI_TIMEOUT_SECONDS": "45",
                    "DEEPSEEK_API_KEY": "sk-test-not-a-real-key",
                },
            ), patch(
                "quant_agents.personal_run._load_real_dataset", return_value=synthetic
            ), patch(
                "quant_agents.pi_client.PiClient.agent_turn_json"
            ) as pi_call:
                completed = run_personal(
                    input_path=example,
                    mock=False,
                    runs_root=os.path.join(directory, "completed"),
                    env_paths=[],
                    load_env=False,
                    budget_path=os.path.join(directory, "fresh-budget.json"),
                    ai_caller=caller,
                )
            self.assertEqual(completed["exit_code"], 0, completed["error"])
            pi_call.assert_not_called()
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["timeout"], 45)
            self.assertNotIn("sk-test-not-a-real-key", calls[0]["user_prompt"])
            summary = _read_json(completed["run_dir"], "ai_risk_summary.json")
            self.assertTrue(summary["model_called"])
            self.assertEqual(summary["timeout_seconds"], 45)
            self.assertEqual(summary["daily_budget_usd"], 2.0)
            self.assertNotIn("sk-test-not-a-real-key", json.dumps(summary))

    def test_personal_budget_is_reserved_before_the_call_and_settled_after(self):
        with tempfile.TemporaryDirectory() as directory:
            blocked = os.path.join(directory, "blocked.json")
            with open(blocked, "w", encoding="utf-8") as file:
                json.dump(
                    {"date": datetime.now().strftime("%Y-%m-%d"), "spent_usd": 1.9},
                    file,
                )
            calls = []

            def caller(*_args):
                calls.append(True)
                return {"ok": True, "usage": {"cost": {"total": 0.3}}}

            with patch.dict(os.environ, {"MAX_LLM_COST_USD_PER_RUN": "2"}):
                with self.assertRaises(PersonalRunError) as raised:
                    _write_ai_summary(
                        directory,
                        {},
                        {},
                        mock=False,
                        budget_path=blocked,
                        ai_caller=caller,
                        secrets=[],
                    )
            self.assertIn("daily LLM budget exhausted", str(raised.exception))
            self.assertEqual(calls, [])
            summary = _read_json(directory, "ai_risk_summary.json")
            self.assertEqual(summary["status"], "budget_exceeded")
            self.assertFalse(summary["model_called"])
            self.assertEqual(summary["usage"]["daily_spent_usd"], 1.9)
            with open(blocked, encoding="utf-8") as file:
                self.assertEqual(json.load(file)["spent_usd"], 1.9)

            failed = os.path.join(directory, "failed.json")
            with patch.dict(
                os.environ,
                {"MAX_LLM_COST_USD_PER_RUN": "2", "DEEPSEEK_API_KEY": "sk-test-key"},
            ):
                with self.assertRaises(PersonalRunError):
                    _write_ai_summary(
                        directory,
                        {},
                        {},
                        mock=False,
                        budget_path=failed,
                        ai_caller=lambda *_args: {
                            "ok": False,
                            "error": "bad response",
                            "usage": {"cost": {"total": 0.3}},
                        },
                        secrets=[],
                    )
            with open(failed, encoding="utf-8") as file:
                ledger = json.load(file)
            self.assertEqual(ledger["spent_usd"], 0.3)
            self.assertEqual(ledger["reserved_usd"], 0.0)

            held = os.path.join(directory, "held.json")

            def explode(*_args):
                raise TimeoutError("model timed out")

            with patch.dict(
                os.environ,
                {"MAX_LLM_COST_USD_PER_RUN": "2", "DEEPSEEK_API_KEY": "sk-test-key"},
            ):
                with self.assertRaises(PersonalRunError) as raised:
                    _write_ai_summary(
                        directory,
                        {},
                        {},
                        mock=False,
                        budget_path=held,
                        ai_caller=explode,
                        secrets=[],
                    )
            self.assertIn("reserved daily budget was kept", str(raised.exception))
            with open(held, encoding="utf-8") as file:
                ledger = json.load(file)
            self.assertEqual(ledger["spent_usd"], 0.0)
            self.assertEqual(ledger["reserved_usd"], _configured_call_ceiling_usd(2.0))
            with self.assertRaises(PersonalRunError):
                _reserve_call_budget(held, 2.0, 2.0)

    def test_personal_redacts_secrets_before_artifacts_are_written(self):
        token = "fixture-tushare-canary"
        api_key = "fixture-deepseek-canary"
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        with open(example, encoding="utf-8") as file:
            dataset = _build_mock_dataset(json.load(file))
        dataset["request_log"] = [
            {"endpoint": "daily_basic", "rows": 0, "error": token}
        ]
        with tempfile.TemporaryDirectory() as directory:
            budget = os.path.join(directory, "budget.json")
            with patch.dict(
                os.environ,
                {
                    "TUSHARE_TOKEN": token,
                    "DEEPSEEK_API_KEY": api_key,
                    "MAX_LLM_COST_USD_PER_RUN": "2",
                },
            ), patch.object(Config, "TUSHARE_TOKEN", token), patch.object(
                Config, "DEEPSEEK_API_KEY", api_key
            ):
                _write_market_data(directory, dataset, False, [token, api_key])
                _write_ai_summary(
                    directory,
                    {},
                    {},
                    mock=False,
                    budget_path=budget,
                    ai_caller=lambda *_args: {
                        "ok": True,
                        "parsed": {"summary": api_key, "challenges": [token]},
                        "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                    },
                    secrets=[token, api_key],
                )
            requests = _read_json(os.path.join(directory, "market_data"), "data_requests.json")
            summary = _read_json(directory, "ai_risk_summary.json")
            self.assertNotIn(token, json.dumps(requests))
            stored = json.dumps(summary)
            self.assertNotIn(api_key, stored)
            self.assertNotIn(token, stored)
            self.assertIn("[REDACTED]", stored)

    def test_critical_market_failures_stop_before_metrics_and_ai(self):
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        with open(example, encoding="utf-8") as file:
            strategy = json.load(file)
            dataset = _build_mock_dataset(strategy)
        dataset["suspensions"] = []
        _enforce_data_gates(dataset, strategy)
        self.assertTrue(dataset["suspension_source_present"])

        dataset["adjustment_factors"] = []
        dataset["request_log"] = [
            {"endpoint": endpoint, "rows": 0, "error": "test provider refused request"}
            for endpoint in ("adj_factor", "suspend_d")
        ]
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            with patch(
                "quant_agents.personal_run._load_real_dataset", return_value=dataset
            ):
                result = run_personal(
                    input_path=example,
                    mock=False,
                    runs_root=directory,
                    env_paths=[],
                    load_env=False,
                    ai_caller=lambda *_args: calls.append(True),
                )
        self.assertEqual(result["exit_code"], 2)
        self.assertIsNone(result["diagnostics"]["metrics"].get("trade_count"))
        self.assertIn("adj_factor", result["error"])
        self.assertIn("suspend_d", result["error"])
        self.assertEqual(calls, [])
        self.assertFalse(os.path.exists(os.path.join(result["run_dir"], "nav.json")))

    def test_personal_entry_skips_two_institutional_blocks_only(self):
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        with open(example, encoding="utf-8") as file:
            original = json.load(file)
        reviewed = json.loads(json.dumps(original))
        reviewed["governance"]["human_review_required"] = False
        with self.assertRaises(ValueError):
            validate_research_input(reviewed)
        validate_personal_research_input(reviewed)
        searched = json.loads(json.dumps(original))
        searched["validation_controls"]["parameter_search_count"] = 1
        with self.assertRaises(ValueError):
            validate_research_input(searched)
        validate_personal_research_input(searched)

        with tempfile.TemporaryDirectory() as directory:
            for name, payload in (("review", reviewed), ("search", searched)):
                path = os.path.join(directory, name + ".json")
                with open(path, "w", encoding="utf-8") as file:
                    json.dump(payload, file)
                result = run_personal(
                    input_path=path,
                    mock=True,
                    runs_root=os.path.join(directory, name),
                    env_paths=[],
                    load_env=False,
                )
                self.assertEqual(result["exit_code"], 0, result["error"])
                self.assertEqual(result["error"], "")

    def test_unreadable_env_file_is_recorded_in_run_diagnostics(self):
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        with tempfile.TemporaryDirectory() as directory:
            env_file = os.path.join(directory, "bad.env")
            with open(env_file, "wb") as file:
                file.write(b"\xff")
            result = run_personal(
                input_path=example,
                mock=False,
                runs_root=os.path.join(directory, "runs"),
                env_paths=[env_file],
                load_env=True,
            )
            diagnostics = os.path.join(result["run_dir"], "diagnostics.json")
            self.assertEqual(result["exit_code"], 2)
            self.assertIn("invalid UTF-8", result["error"])
            self.assertTrue(os.path.isfile(diagnostics))
            with open(diagnostics, encoding="utf-8") as file:
                payload = json.load(file)
            self.assertEqual(payload["stage"], "environment")
            self.assertIn("invalid UTF-8", payload["error"])

    def test_membership_snapshot_must_already_be_in_effect_at_warmup(self):
        dataset = {
            "data_quality": "GOOD",
            "freshness_lag_trade_days": 0,
            "prices": [{"ts_code": "000001.SZ", "trade_date": "20241104"}],
            "adjustment_factors": [
                {"ts_code": "000001.SZ", "trade_date": "20241104", "adj_factor": 1.0}
            ],
            "research_membership": [
                {"ts_code": "000001.SZ", "trade_date": "20241101", "weight": 1.0}
            ],
            "request_log": [],
            "fetch_start": "20241102",
            "requested_start": "20250101",
            "requested_end": "20250530",
        }
        controls = {
            "data_controls": {
                "minimum_data_quality": "GOOD",
                "max_staleness_trade_days": 0,
            }
        }
        _enforce_data_gates(dataset, controls)
        self.assertTrue(dataset["suspension_source_present"])
        late = json.loads(json.dumps(dataset))
        late["research_membership"] = [
            {"ts_code": "000001.SZ", "trade_date": "20241104", "weight": 1.0}
        ]
        with self.assertRaises(PersonalRunError) as raised:
            _enforce_data_gates(late, controls)
        self.assertIn("预热起点", str(raised.exception))
        null_factor = json.loads(json.dumps(dataset))
        null_factor["adjustment_factors"][0]["adj_factor"] = None
        with self.assertRaises(PersonalRunError) as raised:
            _enforce_data_gates(null_factor, controls)
        self.assertIn("有效且为正", str(raised.exception))

    def test_personal_cli_lists_only_files_that_exist(self):
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        saved = os.environ.pop("TUSHARE_TOKEN", None)
        try:
            with tempfile.TemporaryDirectory() as directory, patch.object(
                Config, "TUSHARE_TOKEN", ""
            ):
                result = run_personal(
                    input_path=example,
                    mock=False,
                    runs_root=directory,
                    env_paths=[],
                    load_env=False,
                )
                self.assertEqual(result["exit_code"], 2)
                self.assertEqual(result["diagnostics"]["stage"], "data")
                recorded = result["diagnostics"]["artifacts"]
                disk = sorted(
                    name
                    for name in os.listdir(result["run_dir"])
                    if os.path.isfile(os.path.join(result["run_dir"], name))
                )
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    _print_result(result)
                listed = [
                    line[2:]
                    for line in buffer.getvalue().splitlines()
                    if line.startswith("  ")
                ]
                self.assertEqual(
                    recorded,
                    ["command.json", "parameters.json", "diagnostics.json"],
                )
                self.assertEqual(listed, recorded)
                self.assertEqual(sorted(listed), disk)
                self.assertNotIn("nav.json", listed)
        finally:
            if saved is not None:
                os.environ["TUSHARE_TOKEN"] = saved

    def test_per_call_ceiling_admits_one_failed_call_at_one_sixty(self):
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        with open(example, encoding="utf-8") as file:
            synthetic = _build_mock_dataset(json.load(file))
        today = datetime.now().strftime("%Y-%m-%d")

        calls: list[bool] = []

        def billed_failure(*_args):
            calls.append(True)
            return {
                "ok": False,
                "error": "provider billed then failed",
                "usage": {"cost": {"total": 0.3}},
            }

        with tempfile.TemporaryDirectory() as directory:
            refused = os.path.join(directory, "refused.json")
            with open(refused, "w", encoding="utf-8") as file:
                json.dump({"date": today, "spent_usd": 1.9}, file)
            with patch.dict(
                os.environ,
                {
                    "MAX_LLM_COST_USD_PER_RUN": "2",
                    "MAX_LLM_COST_USD_PER_CALL": "0.30",
                    "DEEPSEEK_API_KEY": "sk-test-key",
                },
            ), patch(
                "quant_agents.personal_run._load_real_dataset",
                side_effect=lambda _input: copy.deepcopy(synthetic),
            ):
                blocked = run_personal(
                    input_path=example,
                    mock=False,
                    runs_root=os.path.join(directory, "blocked"),
                    env_paths=[],
                    load_env=False,
                    budget_path=refused,
                    ai_caller=billed_failure,
                )
                self.assertEqual(blocked["exit_code"], 2)
                self.assertEqual(calls, [])
                with open(refused, encoding="utf-8") as file:
                    self.assertEqual(json.load(file)["spent_usd"], 1.9)

                settled = os.path.join(directory, "settled.json")
                with open(settled, "w", encoding="utf-8") as file:
                    json.dump({"date": today, "spent_usd": 1.6}, file)
                failed = run_personal(
                    input_path=example,
                    mock=False,
                    runs_root=os.path.join(directory, "failed"),
                    env_paths=[],
                    load_env=False,
                    budget_path=settled,
                    ai_caller=billed_failure,
                )
                self.assertEqual(failed["exit_code"], 2)
                self.assertEqual(len(calls), 1)
                with open(settled, encoding="utf-8") as file:
                    ledger = json.load(file)
                self.assertEqual(ledger["spent_usd"], 1.9)
                self.assertEqual(ledger["reserved_usd"], 0.0)

                shared = os.path.join(directory, "shared.json")
                with open(shared, "w", encoding="utf-8") as file:
                    json.dump({"date": today, "spent_usd": 1.6}, file)
                calls.clear()
                results: list[dict] = []

                def worker(index: int) -> None:
                    results.append(
                        run_personal(
                            input_path=example,
                            mock=False,
                            runs_root=os.path.join(directory, f"race-{index}"),
                            env_paths=[],
                            load_env=False,
                            budget_path=shared,
                            ai_caller=billed_failure,
                        )
                    )

                threads = [
                    threading.Thread(target=worker, args=(index,)) for index in (0, 1)
                ]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(60)
            self.assertEqual(len(results), 2)
            self.assertEqual(len(calls), 1)
            self.assertEqual(sorted(item["exit_code"] for item in results), [2, 2])
            with open(shared, encoding="utf-8") as file:
                ledger = json.load(file)
            self.assertEqual(ledger["spent_usd"], 1.9)
            self.assertEqual(ledger["reserved_usd"], 0.0)

    def test_personal_cli_mock_entrypoint(self):
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        with tempfile.TemporaryDirectory() as directory:
            previous = os.getcwd()
            os.chdir(directory)
            try:
                with patch.object(
                    sys,
                    "argv",
                    [
                        "quant_agents",
                        "run",
                        "--personal",
                        "--mock",
                        "--input",
                        example,
                    ],
                ), redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:
                        main()
            finally:
                os.chdir(previous)
        self.assertEqual(raised.exception.code, 0)
        output = stdout.getvalue()
        self.assertIn("[MOCK]", output)
        self.assertIn("personal backtest completed", output)

    def test_personal_mock_runs_without_fcntl(self):
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        script = (
            "import builtins, runpy, sys\n"
            "real = builtins.__import__\n"
            "def guarded(name, globals=None, locals=None, fromlist=(), level=0):\n"
            "    if name == 'fcntl':\n"
            "        raise ModuleNotFoundError('No module named fcntl')\n"
            "    return real(name, globals, locals, fromlist, level)\n"
            "builtins.__import__ = guarded\n"
            "sys.argv = ['quant_agents', 'run', '--personal', '--mock', '--input', sys.argv[1]]\n"
            "runpy.run_module('quant_agents', run_name='__main__')\n"
        )
        completed = subprocess.run(
            [sys.executable, "-c", script, example],
            cwd=os.path.dirname(os.path.dirname(__file__)),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("personal backtest completed", completed.stdout)
        self.assertIn("diagnostics.json", completed.stdout)


def _read_json(run_dir, name):
    with open(os.path.join(run_dir, name), encoding="utf-8") as file:
        return json.load(file)


if __name__ == "__main__":
    unittest.main()
