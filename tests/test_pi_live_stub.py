"""Live loopback check that the pinned Pi runtime sends the models.json cap.

This starts a DeepSeek-compatible stub on 127.0.0.1, points the built-in
deepseek provider at it, and runs the real Pi CLI through PiClient. It fails
if the outbound request body does not carry the maxTokens value from
models.json. No external provider is contacted.

Set PI_CLI_PATH / PI_NODE_CLI when the pinned runtime is not at the project
default or /opt/pi-runtime. The test is skipped when the CLI is absent.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from quant_agents import personal_run
from quant_agents.config import Config
from quant_agents.pi_client import PiClient


def _pi_cli_path() -> str | None:
    candidates = [
        os.environ.get("PI_CLI_PATH"),
        str(Config.PI_CLI_PATH),
        "/opt/pi-runtime/node_modules/@earendil-works/pi-coding-agent/dist/cli.js",
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


def _node_path() -> str:
    return os.environ.get("PI_NODE_CLI") or shutil.which("node") or "node"


PI_CLI = _pi_cli_path()
NODE = _node_path()
CAPTURE = []


class _StubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            body = {}
        CAPTURE.append({"path": self.path, "body": body})
        content = json.dumps(
            {
                "overall_risk_level": "LOW",
                "challenges": ["stub challenge"],
                "summary": "stub summary",
            }
        )
        if isinstance(body, dict) and body.get("stream"):
            chunks = [
                {
                    "id": "chatcmpl-stub",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": Config.DEEPSEEK_MODEL,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": content},
                            "finish_reason": None,
                        }
                    ],
                },
                {
                    "id": "chatcmpl-stub",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": Config.DEEPSEEK_MODEL,
                    "choices": [
                        {"index": 0, "delta": {}, "finish_reason": "stop"}
                    ],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 5,
                        "total_tokens": 15,
                    },
                },
            ]
            payload = "".join(
                "data: " + json.dumps(chunk) + "\n\n" for chunk in chunks
            ) + "data: [DONE]\n\n"
            data = payload.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        response = {
            "id": "chatcmpl-stub",
            "object": "chat.completion",
            "created": 1,
            "model": Config.DEEPSEEK_MODEL,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
            },
        }
        data = json.dumps(response).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@unittest.skipUnless(PI_CLI, "pinned Pi CLI is not installed; set PI_CLI_PATH")
class PiRequestCapStubTests(unittest.TestCase):
    def test_outbound_request_carries_the_models_json_cap(self):
        CAPTURE.clear()
        server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as state_dir, patch.dict(
                os.environ, {"DEEPSEEK_API_KEY": "sk-stub-key"}
            ):
                Path(state_dir, "models.json").write_text(
                    json.dumps(
                        {
                            "providers": {
                                "deepseek": {
                                    "baseUrl": f"http://127.0.0.1:{port}/v1",
                                }
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                client = PiClient(
                    cli_path=PI_CLI,
                    node_cli=NODE,
                    state_dir=state_dir,
                    timeout=60,
                )
                result = client.agent_turn_json(
                    "personal-risk-critique",
                    "Return one JSON object with a summary field.",
                    '{"probe":"output-cap"}',
                    max_output_tokens=1024,
                )
                models = json.loads(
                    Path(state_dir, "models.json").read_text(encoding="utf-8")
                )
        finally:
            server.shutdown()
            server.server_close()
        self.assertTrue(result["ok"], result.get("error"))
        self.assertGreaterEqual(result["usage"].get("totalTokens", 0), 0)
        self.assertEqual(
            models["providers"]["deepseek"]["modelOverrides"][
                Config.DEEPSEEK_MODEL
            ]["maxTokens"],
            1024,
        )
        self.assertTrue(CAPTURE, "the stub received no provider request")
        self.assertEqual(CAPTURE[0]["path"], "/v1/chat/completions")
        self.assertEqual(CAPTURE[0]["body"].get("max_tokens"), 1024)

    def test_personal_run_sends_the_budget_derived_cap(self):
        CAPTURE.clear()
        server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        with open(example, encoding="utf-8") as file:
            dataset = personal_run._build_mock_dataset(json.load(file))
        original_caller = personal_run._pi_risk_critique_caller

        def seeded_caller(run_dir):
            state = Path(run_dir, "pi_runtime")
            state.mkdir(parents=True, exist_ok=True)
            Path(state, "models.json").write_text(
                json.dumps(
                    {
                        "providers": {
                            "deepseek": {
                                "baseUrl": f"http://127.0.0.1:{port}/v1",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            return original_caller(run_dir)

        try:
            with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ,
                {
                    "MAX_LLM_COST_USD_PER_RUN": "2",
                    "MAX_LLM_COST_USD_PER_CALL": "0.01",
                    "DEEPSEEK_API_KEY": "sk-stub-key",
                    "PI_TIMEOUT_SECONDS": "60",
                },
            ), patch.object(Config, "PI_CLI_PATH", PI_CLI), patch.object(
                Config, "PI_NODE_CLI", NODE
            ), patch.object(
                personal_run,
                "_load_real_dataset",
                side_effect=lambda _input: copy.deepcopy(dataset),
            ), patch.object(
                personal_run,
                "_pi_risk_critique_caller",
                side_effect=seeded_caller,
            ), patch.object(
                personal_run,
                "_default_budget_path",
                return_value=os.path.join(directory, "budget.json"),
            ):
                result = personal_run.run_personal(
                    example,
                    mock=False,
                    runs_root=os.path.join(directory, "runs"),
                    env_paths=[],
                    load_env=False,
                )
                summary = json.loads(
                    Path(result["run_dir"], "ai_risk_summary.json").read_text(
                        encoding="utf-8"
                    )
                )
                ledger = json.loads(
                    Path(directory, "budget.json").read_text(encoding="utf-8")
                )
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(result["exit_code"], 0, result["error"])
        self.assertTrue(CAPTURE, "the stub received no provider request")
        self.assertEqual(
            CAPTURE[0]["body"].get("max_tokens"), summary["max_output_tokens"]
        )
        self.assertGreaterEqual(summary["max_output_tokens"], 64)
        self.assertLessEqual(summary["max_output_tokens"], 2048)
        self.assertLessEqual(summary["request_cost_cap_usd"], 0.01)
        self.assertEqual(summary["per_call_limit_usd"], 0.01)
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(ledger["reserved_usd"], 0.0)

    def test_invalid_budget_config_makes_no_provider_request(self):
        CAPTURE.clear()
        server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        example = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "strategy_round.example.json",
        )
        with open(example, encoding="utf-8") as file:
            dataset = personal_run._build_mock_dataset(json.load(file))
        original_caller = personal_run._pi_risk_critique_caller

        def seeded_caller(run_dir):
            state = Path(run_dir, "pi_runtime")
            state.mkdir(parents=True, exist_ok=True)
            Path(state, "models.json").write_text(
                json.dumps(
                    {
                        "providers": {
                            "deepseek": {
                                "baseUrl": f"http://127.0.0.1:{port}/v1",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            return original_caller(run_dir)

        cases = (
            (
                "tiny-per-call",
                {
                    "MAX_LLM_COST_USD_PER_RUN": "2",
                    "MAX_LLM_COST_USD_PER_CALL": "0.00001",
                },
                None,
            ),
            (
                "nan-daily",
                {"MAX_LLM_COST_USD_PER_RUN": "nan"},
                2.0,
            ),
            (
                "nan-per-call",
                {
                    "MAX_LLM_COST_USD_PER_RUN": "2",
                    "MAX_LLM_COST_USD_PER_CALL": "nan",
                },
                None,
            ),
            (
                "inf-daily",
                {
                    "MAX_LLM_COST_USD_PER_RUN": "inf",
                    "MAX_LLM_COST_USD_PER_CALL": "0.01",
                },
                2.0,
            ),
        )
        try:
            with tempfile.TemporaryDirectory() as directory:
                for name, overrides, spent in cases:
                    CAPTURE.clear()
                    budget_path = os.path.join(directory, name + ".json")
                    if spent is not None:
                        Path(budget_path).write_text(
                            json.dumps(
                                {
                                    "schema_version": 2,
                                    "date": __import__("datetime").datetime.now().strftime(
                                        "%Y-%m-%d"
                                    ),
                                    "spent_usd": spent,
                                    "reserved_usd": 0.0,
                                }
                            ),
                            encoding="utf-8",
                        )
                    with patch.dict(
                        os.environ,
                        {
                            **overrides,
                            "DEEPSEEK_API_KEY": "sk-stub-key",
                            "PI_TIMEOUT_SECONDS": "60",
                        },
                    ), patch.object(Config, "PI_CLI_PATH", PI_CLI), patch.object(
                        Config, "PI_NODE_CLI", NODE
                    ), patch.object(
                        personal_run,
                        "_load_real_dataset",
                        side_effect=lambda _input: copy.deepcopy(dataset),
                    ), patch.object(
                        personal_run,
                        "_pi_risk_critique_caller",
                        side_effect=seeded_caller,
                    ), patch.object(
                        personal_run,
                        "_default_budget_path",
                        return_value=budget_path,
                    ):
                        result = personal_run.run_personal(
                            example,
                            mock=False,
                            runs_root=os.path.join(directory, "runs-" + name),
                            env_paths=[],
                            load_env=False,
                        )
                    self.assertEqual(result["exit_code"], 2, name)
                    self.assertEqual(CAPTURE, [], name)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
