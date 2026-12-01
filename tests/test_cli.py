import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from quant_agents.__main__ import cmd_health, cmd_run, main
from quant_agents.config import Config
from quant_agents.personal_run import _build_mock_dataset, run_personal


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


def _read_json(run_dir, name):
    with open(os.path.join(run_dir, name), encoding="utf-8") as file:
        return json.load(file)


if __name__ == "__main__":
    unittest.main()
