import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from datetime import datetime
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from quant_agents.__main__ import cmd_health, cmd_run, main
from quant_agents import personal_run
from quant_agents.config import Config
from quant_agents.input_validation import validate_research_input
from quant_agents.personal_run import (
    PersonalRunError,
    _budget_snapshot,
    _build_mock_dataset,
    _configured_call_limit_usd,
    _configured_daily_budget_usd,
    _enforce_data_gates,
    _planned_call,
    _print_result,
    _reserve_call_budget,
    _reserve_planned_call,
    _settle_call_budget,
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
                    {"date": datetime.now().strftime("%Y-%m-%d"), "spent_usd": 2.0},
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
            self.assertEqual(summary["usage"]["daily_spent_usd"], 2.0)
            self.assertEqual(summary["request_cost_cap_usd"], 0.0)
            self.assertEqual(summary["per_call_limit_usd"], 2.0)
            with open(blocked, encoding="utf-8") as file:
                self.assertEqual(json.load(file)["spent_usd"], 2.0)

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

            over = os.path.join(directory, "over.json")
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
                        budget_path=over,
                        ai_caller=lambda *_args: {
                            "ok": True,
                            "parsed": {"summary": "billed"},
                            "usage": {"cost": {"total": 2.3}},
                        },
                        secrets=[],
                    )
            self.assertIn("budget exceeded", str(raised.exception))
            with open(over, encoding="utf-8") as file:
                over_ledger = json.load(file)
            self.assertEqual(over_ledger["spent_usd"], 2.3)
            self.assertEqual(over_ledger["reserved_usd"], 0.0)
            over_summary = _read_json(directory, "ai_risk_summary.json")
            self.assertEqual(over_summary["status"], "budget_exceeded")
            self.assertTrue(over_summary["reservation_exceeded"])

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
            held_summary = _read_json(directory, "ai_risk_summary.json")
            cap = held_summary["request_cost_cap_usd"]
            self.assertGreater(cap, 0)
            with open(held, encoding="utf-8") as file:
                ledger = json.load(file)
            self.assertEqual(ledger["spent_usd"], 0.0)
            self.assertEqual(ledger["reserved_usd"], cap)
            with self.assertRaises(PersonalRunError):
                _reserve_call_budget(held, 2.0, 2.0)

    def test_per_call_limit_tightens_the_output_cap_before_the_call(self):
        today = datetime.now().strftime("%Y-%m-%d")
        with tempfile.TemporaryDirectory() as directory:
            ledger_path = os.path.join(directory, "budget.json")
            with open(ledger_path, "w", encoding="utf-8") as file:
                json.dump({"date": today, "spent_usd": 1.98}, file)
            calls = []

            def caller(
                system_prompt,
                user_prompt,
                timeout,
                max_output_tokens=None,
            ):
                calls.append(max_output_tokens)
                return {
                    "ok": True,
                    "parsed": {"summary": "billed over cap"},
                    "usage": {"cost": {"total": 0.03}},
                }

            with patch.dict(
                os.environ,
                {
                    "MAX_LLM_COST_USD_PER_RUN": "2",
                    "MAX_LLM_COST_USD_PER_CALL": "0.01",
                    "DEEPSEEK_API_KEY": "sk-test-key",
                },
            ):
                with self.assertRaises(PersonalRunError) as raised:
                    _write_ai_summary(
                        directory,
                        {},
                        {},
                        mock=False,
                        budget_path=ledger_path,
                        ai_caller=caller,
                        secrets=[],
                    )
            self.assertIn("budget exceeded", str(raised.exception))
            self.assertEqual(len(calls), 1)
            self.assertLessEqual(calls[0], 2048)
            self.assertGreaterEqual(calls[0], 64)
            summary = _read_json(directory, "ai_risk_summary.json")
            self.assertLessEqual(summary["request_cost_cap_usd"], 0.01)
            self.assertEqual(summary["per_call_limit_usd"], 0.01)
            self.assertEqual(summary["max_output_tokens"], calls[0])
            self.assertTrue(summary["reservation_exceeded"])
            with open(ledger_path, encoding="utf-8") as file:
                ledger = json.load(file)
            self.assertEqual(ledger["spent_usd"], 2.01)
            self.assertEqual(ledger["reserved_usd"], 0.0)

            tiny_path = os.path.join(directory, "tiny.json")
            with open(tiny_path, "w", encoding="utf-8") as file:
                json.dump({"date": today, "spent_usd": 1.9999}, file)
            calls.clear()
            with patch.dict(
                os.environ,
                {
                    "MAX_LLM_COST_USD_PER_RUN": "2",
                    "MAX_LLM_COST_USD_PER_CALL": "0.01",
                    "DEEPSEEK_API_KEY": "sk-test-key",
                },
            ):
                with self.assertRaises(PersonalRunError) as raised:
                    _write_ai_summary(
                        directory,
                        {},
                        {},
                        mock=False,
                        budget_path=tiny_path,
                        ai_caller=caller,
                        secrets=[],
                    )
            self.assertIn("budget exhausted", str(raised.exception))
            self.assertEqual(calls, [])
            with open(tiny_path, encoding="utf-8") as file:
                ledger = json.load(file)
            self.assertEqual(ledger["spent_usd"], 1.9999)
            self.assertEqual(ledger.get("reserved_usd", 0.0), 0.0)

    def test_planned_call_ties_the_output_cap_to_the_budget(self):
        roomy = _planned_call(4_000, 0.02, 0.01)
        self.assertGreater(roomy["input_tokens"], 0)
        self.assertLess(roomy["max_output_tokens"], 2048)
        self.assertGreaterEqual(roomy["max_output_tokens"], 64)
        self.assertLessEqual(roomy["reserved_usd"], 0.01)
        contingency = max(
            1.0, float(Config.DEEPSEEK_BUDGET_CONTINGENCY_MULTIPLIER)
        )
        expected = (
            roomy["input_cost_usd"]
            + roomy["max_output_tokens"]
            * float(Config.DEEPSEEK_OUTPUT_USD_PER_M)
            / 1_000_000
        ) * contingency
        self.assertAlmostEqual(roomy["reserved_usd"], expected, places=5)

        tighter = _planned_call(4_000, 0.005, 0.01)
        self.assertLess(
            tighter["max_output_tokens"], roomy["max_output_tokens"]
        )
        with self.assertRaises(PersonalRunError):
            _planned_call(4_000, 0.02, 0.002)
        with self.assertRaises(PersonalRunError):
            _planned_call(4_000, 0.0001, 0.01)

    def test_budget_settlement_is_bound_to_its_reservation_across_midnight(self):
        class LocalClock:
            current = datetime(2025, 1, 1, 23, 59, 50)

            @classmethod
            def now(cls):
                return cls.current

        with tempfile.TemporaryDirectory() as directory, patch.object(
            personal_run, "datetime", LocalClock
        ):
            path = os.path.join(directory, "budget.json")
            first = _reserve_planned_call(path, 800, 0.01, 0.01)
            self.assertGreaterEqual(first["max_output_tokens"], 64)
            LocalClock.current = datetime(2025, 1, 2, 0, 0, 10)
            second = _reserve_planned_call(path, 800, 0.01, 0.01)
            self.assertAlmostEqual(
                first["reserved_usd"], second["reserved_usd"], places=8
            )

            settled_a = _settle_call_budget(
                path,
                first["reserved_usd"],
                0.0001,
                reservation_id=first["reservation_id"],
            )
            self.assertEqual(settled_a["date"], "2025-01-01")
            self.assertAlmostEqual(settled_a["spent_usd"], 0.0001, places=8)
            snapshot = _budget_snapshot(path)
            self.assertEqual(snapshot["date"], "2025-01-02")
            self.assertAlmostEqual(
                snapshot["reserved_usd"], second["reserved_usd"], places=8
            )
            with self.assertRaises(PersonalRunError):
                _reserve_planned_call(path, 800, 0.01, 0.01)

            settled_b = _settle_call_budget(
                path,
                second["reserved_usd"],
                second["reserved_usd"],
                reservation_id=second["reservation_id"],
            )
            self.assertEqual(settled_b["date"], "2025-01-02")
            with open(path, encoding="utf-8") as file:
                ledger = json.load(file)
            self.assertEqual(ledger["schema_version"], 3)
            self.assertAlmostEqual(ledger["daily"]["2025-01-01"], 0.0001, places=8)
            self.assertAlmostEqual(
                ledger["daily"]["2025-01-02"], second["reserved_usd"], places=8
            )
            self.assertEqual(ledger["reserved_usd"], 0.0)
            self.assertEqual(ledger["reservations"], {})

    def test_unknown_usage_keeps_only_its_own_reservation_across_days(self):
        class LocalClock:
            current = datetime(2025, 1, 1, 23, 59, 50)

            @classmethod
            def now(cls):
                return cls.current

        with tempfile.TemporaryDirectory() as directory, patch.object(
            personal_run, "datetime", LocalClock
        ):
            path = os.path.join(directory, "budget.json")
            first = _reserve_planned_call(path, 800, 0.01, 0.01)
            LocalClock.current = datetime(2025, 1, 2, 0, 0, 10)
            settled = _settle_call_budget(
                path,
                first["reserved_usd"],
                None,
                reservation_id=first["reservation_id"],
            )
            self.assertFalse(settled["reconciled"])
            self.assertEqual(settled["date"], "2025-01-01")
            snapshot = _budget_snapshot(path)
            self.assertEqual(snapshot["date"], "2025-01-02")
            self.assertEqual(snapshot["reserved_usd"], 0.0)

            second = _reserve_planned_call(path, 800, 0.01, 0.01)
            snapshot = _budget_snapshot(path)
            self.assertEqual(snapshot["date"], "2025-01-02")
            self.assertAlmostEqual(
                snapshot["reserved_usd"], second["reserved_usd"], places=8
            )
            with self.assertRaises(PersonalRunError):
                _reserve_planned_call(path, 800, 0.01, 0.01)
            with open(path, encoding="utf-8") as file:
                ledger = json.load(file)
            self.assertIn(first["reservation_id"], ledger["reservations"])
            self.assertEqual(
                ledger["reservations"][first["reservation_id"]]["date"], "2025-01-01"
            )
            self.assertIn(second["reservation_id"], ledger["reservations"])

    def test_cross_midnight_holds_survive_concurrent_reservations(self):
        class LocalClock:
            current = datetime(2025, 1, 1, 23, 59, 50)

            @classmethod
            def now(cls):
                return cls.current

        with tempfile.TemporaryDirectory() as directory, patch.object(
            personal_run, "datetime", LocalClock
        ):
            path = os.path.join(directory, "budget.json")
            first = _reserve_planned_call(path, 800, 0.01, 0.01)
            LocalClock.current = datetime(2025, 1, 2, 0, 0, 10)
            outcomes = []
            reserved_ids = []
            barrier = threading.Barrier(2)

            def attempt():
                barrier.wait()
                try:
                    reserved_ids.append(_reserve_call_budget(path, 0.006, 0.01))
                    outcomes.append("reserved")
                except PersonalRunError:
                    outcomes.append("blocked")

            threads = [threading.Thread(target=attempt) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(sorted(outcomes), ["blocked", "reserved"])
            _settle_call_budget(
                path,
                first["reserved_usd"],
                0.0001,
                reservation_id=first["reservation_id"],
            )
            snapshot = _budget_snapshot(path)
            self.assertEqual(snapshot["date"], "2025-01-02")
            self.assertAlmostEqual(snapshot["reserved_usd"], 0.006, places=8)
            _settle_call_budget(path, 0.006, 0.006, reservation_id=reserved_ids[0])
            snapshot = _budget_snapshot(path)
            self.assertAlmostEqual(snapshot["spent_usd"], 0.006, places=8)
            self.assertEqual(snapshot["reserved_usd"], 0.0)

    def test_legacy_single_pair_ledger_is_read_and_preserved(self):
        class LocalClock:
            current = datetime(2025, 1, 1, 12, 0, 0)

            @classmethod
            def now(cls):
                return cls.current

        with tempfile.TemporaryDirectory() as directory, patch.object(
            personal_run, "datetime", LocalClock
        ):
            path = os.path.join(directory, "budget.json")
            with open(path, "w", encoding="utf-8") as file:
                json.dump(
                    {
                        "schema_version": 2,
                        "date": "2025-01-01",
                        "spent_usd": 0.002,
                        "reserved_usd": 0.003,
                    },
                    file,
                )
            snapshot = _budget_snapshot(path)
            self.assertEqual(snapshot["spent_usd"], 0.002)
            self.assertEqual(snapshot["reserved_usd"], 0.003)
            reservation_id = _reserve_call_budget(path, 0.004, 0.01)
            _settle_call_budget(
                path, 0.004, 0.004, reservation_id=reservation_id
            )
            with open(path, encoding="utf-8") as file:
                ledger = json.load(file)
            self.assertEqual(ledger["schema_version"], 3)
            self.assertAlmostEqual(ledger["daily"]["2025-01-01"], 0.006, places=8)
            self.assertAlmostEqual(ledger["reserved_usd"], 0.003, places=8)
            self.assertIn("legacy:2025-01-01", ledger["reservations"])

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
                {"ts_code": "000001.SZ", "trade_date": "20241101", "weight": 1.0},
                {"ts_code": "000001.SZ", "trade_date": "20250102", "weight": 1.0},
            ],
            "trade_calendar": ["20241104"],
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

    def test_personal_invalid_adjustment_factors_stop_before_metrics(self):
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        with open(example, encoding="utf-8") as file:
            strategy = json.load(file)
            dataset = _build_mock_dataset(strategy)
        for row in dataset["adjustment_factors"]:
            row["adj_factor"] = None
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
        self.assertIn("复权覆盖", result["error"])
        self.assertEqual(calls, [])
        self.assertFalse(os.path.exists(os.path.join(result["run_dir"], "nav.json")))

    def test_missing_calendar_day_stops_before_nav_and_ai(self):
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        with open(example, encoding="utf-8") as file:
            strategy = json.load(file)
            dataset = _build_mock_dataset(strategy)
        missing_date = "20250303"
        self.assertIn(missing_date, dataset["trade_calendar"])
        dataset["prices"] = [
            row for row in dataset["prices"] if row["trade_date"] != missing_date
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
        self.assertIn(missing_date, result["error"])
        self.assertIn(missing_date, " ".join(result["diagnostics"]["data_gaps"]))
        self.assertEqual(calls, [])
        self.assertFalse(os.path.exists(os.path.join(result["run_dir"], "nav.json")))

    def test_index_weight_query_failure_stops_before_nav_and_ai(self):
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        with open(example, encoding="utf-8") as file:
            strategy = json.load(file)
            dataset = _build_mock_dataset(strategy)
        dataset["request_log"].append(
            {
                "endpoint": "index_weight",
                "params": {"start_date": "20250301", "end_date": "20250331"},
                "rows": 0,
                "error": "provider refused the snapshot query",
            }
        )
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
        self.assertIn("index_weight", result["error"])
        self.assertIn("index_weight", " ".join(result["diagnostics"]["data_gaps"]))
        self.assertEqual(calls, [])
        self.assertFalse(os.path.exists(os.path.join(result["run_dir"], "nav.json")))

    def test_non_finite_budget_config_is_refused_before_the_call(self):
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        with open(example, encoding="utf-8") as file:
            strategy = json.load(file)
            dataset = _build_mock_dataset(strategy)
        with tempfile.TemporaryDirectory() as directory:
            for label, overrides in (
                ("nan-daily", {"MAX_LLM_COST_USD_PER_RUN": "nan"}),
                (
                    "tiny-per-call",
                    {
                        "MAX_LLM_COST_USD_PER_RUN": "2",
                        "MAX_LLM_COST_USD_PER_CALL": "0.00001",
                    },
                ),
            ):
                calls = []
                with patch.dict(
                    os.environ,
                    {
                        **overrides,
                        "DEEPSEEK_API_KEY": "sk-test-key",
                    },
                ), patch(
                    "quant_agents.personal_run._load_real_dataset",
                    return_value=json.loads(json.dumps(dataset)),
                ):
                    result = run_personal(
                        input_path=example,
                        mock=False,
                        runs_root=os.path.join(directory, label),
                        env_paths=[],
                        load_env=False,
                        ai_caller=lambda *_args: calls.append(True),
                    )
                self.assertEqual(result["exit_code"], 2, label)
                self.assertEqual(calls, [], label)
                error = result["error"].lower()
                self.assertTrue("finite" in error or "budget" in error, label)
            with patch.dict(os.environ, {"MAX_LLM_COST_USD_PER_RUN": "nan"}):
                with self.assertRaises(PersonalRunError):
                    _write_ai_summary(
                        directory,
                        {},
                        {},
                        mock=False,
                        budget_path=os.path.join(directory, "nan-budget.json"),
                        ai_caller=lambda *_args: None,
                        secrets=[],
                    )
            for bad in ("nan", "inf"):
                with patch.dict(os.environ, {"MAX_LLM_COST_USD_PER_RUN": bad}):
                    with self.assertRaises(PersonalRunError):
                        _configured_daily_budget_usd()
                with patch.dict(
                    os.environ,
                    {
                        "MAX_LLM_COST_USD_PER_RUN": "2",
                        "MAX_LLM_COST_USD_PER_CALL": bad,
                    },
                ):
                    with self.assertRaises(PersonalRunError):
                        _configured_call_limit_usd(2.0)
            for bad_amount in (float("nan"), float("inf")):
                bad_ledger = os.path.join(directory, "bad-ledger.json")
                with open(bad_ledger, "w", encoding="utf-8") as file:
                    json.dump(
                        {
                            "date": datetime.now().strftime("%Y-%m-%d"),
                            "spent_usd": bad_amount,
                        },
                        file,
                    )
                with self.assertRaises(PersonalRunError):
                    _budget_snapshot(bad_ledger)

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

    def test_per_call_ceiling_books_known_cost_and_allows_two_calls(self):
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        with open(example, encoding="utf-8") as file:
            synthetic = _build_mock_dataset(json.load(file))
        today = datetime.now().strftime("%Y-%m-%d")

        calls: list[bool] = []

        def success(*_args):
            calls.append(True)
            return {
                "ok": True,
                "parsed": {"summary": "fixture", "challenges": []},
                "usage": {"cost": {"total": 0.3}},
            }

        def billed_failure(*_args):
            calls.append(True)
            return {
                "ok": False,
                "error": "provider billed then failed",
                "usage": {"cost": {"total": 0.3}},
            }

        def run(budget, caller, name):
            return run_personal(
                input_path=example,
                mock=False,
                runs_root=os.path.join(directory, name),
                env_paths=[],
                load_env=False,
                budget_path=budget,
                ai_caller=caller,
            )

        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(
                os.environ,
                {"MAX_LLM_COST_USD_PER_RUN": "2", "DEEPSEEK_API_KEY": "sk-test-key"},
            ), patch(
                "quant_agents.personal_run._load_real_dataset",
                side_effect=lambda _input: copy.deepcopy(synthetic),
            ):
                affordable = os.path.join(directory, "affordable.json")
                first = run(affordable, success, "first")
                second = run(affordable, success, "second")
                self.assertEqual(first["exit_code"], 0, first["error"])
                self.assertEqual(second["exit_code"], 0, second["error"])
                self.assertEqual(len(calls), 2)
                with open(affordable, encoding="utf-8") as file:
                    ledger = json.load(file)
                self.assertEqual(ledger["spent_usd"], 0.6)
                self.assertEqual(ledger["reserved_usd"], 0.0)
                summary = _read_json(second["run_dir"], "ai_risk_summary.json")
                self.assertGreater(summary["request_cost_cap_usd"], 0)
                self.assertLess(summary["request_cost_cap_usd"], 0.05)
                self.assertEqual(summary["max_output_tokens"], 2048)

                refused = os.path.join(directory, "refused.json")
                with open(refused, "w", encoding="utf-8") as file:
                    json.dump({"date": today, "spent_usd": 2.0}, file)
                calls.clear()
                blocked = run(refused, success, "blocked")
                self.assertEqual(blocked["exit_code"], 2)
                self.assertEqual(calls, [])
                with open(refused, encoding="utf-8") as file:
                    self.assertEqual(json.load(file)["spent_usd"], 2.0)

                settled = os.path.join(directory, "settled.json")
                with open(settled, "w", encoding="utf-8") as file:
                    json.dump({"date": today, "spent_usd": 1.6}, file)
                calls.clear()
                failed = run(settled, billed_failure, "failed")
                self.assertEqual(failed["exit_code"], 2)
                self.assertEqual(len(calls), 1)
                with open(settled, encoding="utf-8") as file:
                    ledger = json.load(file)
                self.assertEqual(ledger["spent_usd"], 1.9)
                self.assertEqual(ledger["reserved_usd"], 0.0)

                over = os.path.join(directory, "over.json")
                calls.clear()

                def over_cap(*_args):
                    calls.append(True)
                    return {
                        "ok": True,
                        "parsed": {"summary": "billed"},
                        "usage": {"cost": {"total": 2.3}},
                    }

                over_result = run(over, over_cap, "over")
                self.assertEqual(over_result["exit_code"], 2)
                self.assertEqual(len(calls), 1)
                with open(over, encoding="utf-8") as file:
                    ledger = json.load(file)
                self.assertEqual(ledger["spent_usd"], 2.3)
                self.assertEqual(ledger["reserved_usd"], 0.0)
                over_summary = _read_json(
                    over_result["run_dir"], "ai_risk_summary.json"
                )
                self.assertEqual(over_summary["status"], "budget_exceeded")
                self.assertTrue(over_summary["reservation_exceeded"])

    def test_budget_reservation_is_atomic_under_concurrency(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "budget.json")
            with open(path, "w", encoding="utf-8") as file:
                json.dump(
                    {
                        "date": datetime.now().strftime("%Y-%m-%d"),
                        "spent_usd": 0.90,
                        "reserved_usd": 0.0,
                    },
                    file,
                )
            outcomes = []
            barrier = threading.Barrier(2)

            def attempt():
                barrier.wait()
                try:
                    _reserve_call_budget(path, 0.06, 1.0)
                    outcomes.append("reserved")
                except PersonalRunError:
                    outcomes.append("blocked")

            threads = [threading.Thread(target=attempt) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(sorted(outcomes), ["blocked", "reserved"])
            with open(path, encoding="utf-8") as file:
                ledger = json.load(file)
            self.assertEqual(ledger["spent_usd"], 0.90)
            self.assertEqual(ledger["reserved_usd"], 0.06)
            _settle_call_budget(path, 0.06, 0.06)
            with open(path, encoding="utf-8") as file:
                ledger = json.load(file)
            self.assertEqual(ledger["spent_usd"], 0.96)
            self.assertEqual(ledger["reserved_usd"], 0.0)

    def test_budget_lock_uses_msvcrt_on_windows(self):
        fake = types.ModuleType("msvcrt")
        fake.LK_NBLCK = 2
        fake.LK_UNLCK = 0
        events = []
        fake.locking = lambda fd, mode, nbytes: events.append((mode, nbytes))
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "budget.json")
            with patch.dict(sys.modules, {"msvcrt": fake}), patch.object(
                os, "name", "nt"
            ):
                _reserve_call_budget(path, 0.5, 2.0)
                _settle_call_budget(path, 0.5, 0.4)
            with open(path, encoding="utf-8") as file:
                ledger = json.load(file)
        self.assertEqual(ledger["spent_usd"], 0.4)
        self.assertEqual(ledger["reserved_usd"], 0.0)
        self.assertIn((2, 1), events)
        self.assertIn((0, 1), events)

    def test_personal_mock_entry_does_not_require_fcntl(self):
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(sys.modules, {"fcntl": None}):
                result = run_personal(
                    input_path=example,
                    mock=True,
                    runs_root=directory,
                    env_paths=[],
                    load_env=False,
                )
            self.assertEqual(result["exit_code"], 0, result["error"])
            self.assertTrue(
                os.path.isfile(os.path.join(result["run_dir"], "diagnostics.json"))
            )

    def test_personal_parameter_policy_is_recorded_and_scored_without_preregistration(self):
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        with open(example, encoding="utf-8") as file:
            strategy = json.load(file)
        with tempfile.TemporaryDirectory() as directory:
            for policy in ("pre_registered_no_search", "exploratory"):
                payload = json.loads(json.dumps(strategy))
                payload["validation_controls"].update(
                    {"parameter_search_count": 1, "parameter_selection_policy": policy}
                )
                path = os.path.join(directory, policy + ".json")
                with open(path, "w", encoding="utf-8") as file:
                    json.dump(payload, file)
                result = run_personal(
                    input_path=path,
                    mock=True,
                    runs_root=os.path.join(directory, policy),
                    env_paths=[],
                    load_env=False,
                )
                self.assertEqual(result["exit_code"], 0, result["error"])
                parameters = _read_json(result["run_dir"], "parameters.json")
                self.assertEqual(
                    parameters["input"]["validation_controls"]["parameter_selection_policy"],
                    policy,
                )
                self.assertEqual(
                    parameters["input"]["validation_controls"]["parameter_search_count"], 1
                )
                oos = _read_json(result["run_dir"], "oos_metrics.json")
                self.assertNotIn("pre_registered_fixed_parameters", oos["failed_checks"])
                self.assertEqual(oos["failed_checks"], [])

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
