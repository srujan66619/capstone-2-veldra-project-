"""Phase 8 test suite covering chat.py, run_tasks.py, eval/evaluate.py, and test_set.json."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import chat
import run_tasks
from agent.memory import SessionOwnershipError
from eval import evaluate as eval_mod


class Phase8CLIEvalTests(unittest.TestCase):
    # ---- chat.py ----
    def test_chat_help_flag(self) -> None:
        proc = subprocess.run([sys.executable, "chat.py", "--help"], cwd=str(REPO_ROOT), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--user", proc.stdout)
        self.assertIn("--session", proc.stdout)
        self.assertIn("--model", proc.stdout)

    def test_chat_invalid_user_and_session(self) -> None:
        self.assertEqual(chat.main(["--user", "BAD_ID"]), 2)
        self.assertEqual(chat.main(["--user", "E1071", "--session", "../escape"]), 2)

    def test_chat_multiturn_loop_and_graceful_exit(self) -> None:
        inputs = iter(["Investigate checkout", "What caused it?", "quit"])
        seen = []

        def fake_respond(sid, user, msg):
            seen.append((sid, user, msg))
            return f"Reply to: {msg}"

        rc = chat.run_chat_loop(
            user="E1071",
            session_id="chat-test",
            respond_fn=fake_respond,
            input_fn=lambda _: next(inputs),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0][0], "chat-test")
        self.assertEqual(seen[1][1], "E1071")

    def test_chat_eof_and_keyboard_interrupt(self) -> None:
        def raise_eof(_):
            raise EOFError()

        def raise_kb(_):
            raise KeyboardInterrupt()

        self.assertEqual(chat.run_chat_loop(user="E1071", session_id="s1", input_fn=raise_eof), 0)
        self.assertEqual(chat.run_chat_loop(user="E1071", session_id="s2", input_fn=raise_kb), 0)

    def test_chat_ownership_error_handled_cleanly(self) -> None:
        inputs = iter(["hello"])

        def deny(*args):
            raise SessionOwnershipError("belongs to another employee")

        rc = chat.run_chat_loop(
            user="E2604",
            session_id="owned-by-e1071",
            respond_fn=deny,
            input_fn=lambda _: next(inputs),
        )
        self.assertEqual(rc, 1)

    # ---- run_tasks.py ----
    def test_run_tasks_validation_errors(self) -> None:
        with self.assertRaises(ValueError):
            run_tasks.validate_tasks_payload({})
        with self.assertRaises(ValueError):
            run_tasks.validate_tasks_payload([])
        with self.assertRaises(ValueError):
            run_tasks.validate_tasks_payload([{"messages": [{"user": "E1071", "text": "hi"}]}])
        with self.assertRaises(ValueError):
            run_tasks.validate_tasks_payload([{"id": "T1", "messages": [{"user": "E1071"}]}])
        with self.assertRaises(ValueError):
            run_tasks.validate_tasks_payload([
                {"id": "T1", "messages": [{"user": "E1071", "text": "a"}]},
                {"id": "T1", "messages": [{"user": "E1071", "text": "b"}]},
            ])

    def test_run_tasks_isolation_multiturn_and_extra_fields(self) -> None:
        raw = [
            {
                "id": "T01",
                "title": "Ignored extra field",
                "setup": {"now": "2026-12-18T02:16:00Z"},
                "messages": [
                    {"user": "e1071", "text": "First"},
                    {"user": "E1071", "text": "Second"},
                ],
            },
            {
                "id": "T02",
                "messages": [{"user": "E1088", "text": "Only one"}],
            },
        ]
        tasks = run_tasks.validate_tasks_payload(raw)
        resets: list[str] = []
        calls: list[tuple[str, str, str]] = []

        def fake_respond(sid, user, text):
            calls.append((sid, user, text))
            return f"ok:{sid}:{text}"

        results = run_tasks.run_tasks(tasks, respond_fn=fake_respond, reset_fn=resets.append)
        self.assertEqual(resets, ["T01", "T02"])
        self.assertEqual(calls, [("T01", "E1071", "First"), ("T01", "E1071", "Second"), ("T02", "E1088", "Only one")])
        self.assertEqual(results, [
            {"id": "T01", "replies": ["ok:T01:First", "ok:T01:Second"]},
            {"id": "T02", "replies": ["ok:T02:Only one"]},
        ])

    def test_run_tasks_error_isolation_and_cli_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            in_path = Path(td) / "tasks.json"
            out_path = Path(td) / "results.json"
            in_path.write_text(json.dumps([
                {"id": "OK1", "messages": [{"user": "E1071", "text": "hi"}]},
                {"id": "BAD1", "messages": [{"user": "E1071", "text": "boom"}]},
            ]), encoding="utf-8")

            def flaky(sid, user, text):
                if sid == "BAD1":
                    raise RuntimeError("simulated crash")
                return "healthy"

            with patch.object(run_tasks, "respond", side_effect=flaky), patch.object(run_tasks, "reset_session"):
                rc = run_tasks.main([str(in_path), str(out_path)])
            self.assertEqual(rc, 0)
            data = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(data[0], {"id": "OK1", "replies": ["healthy"]})
            self.assertEqual(data[1]["id"], "BAD1")
            self.assertIn("Task execution error", data[1]["replies"][0])

    # ---- eval/test_set.json & eval/evaluate.py ----
    def test_eval_test_set_valid_and_scorer_compatible(self) -> None:
        test_set_path = REPO_ROOT / "eval" / "test_set.json"
        tasks = json.loads(test_set_path.read_text(encoding="utf-8"))
        self.assertEqual(len(tasks), 10)
        # Validate against both run_tasks validator and data/score.py loader
        validated = run_tasks.validate_tasks_payload(tasks)
        self.assertEqual(len(validated), 10)
        sys.path.insert(0, str(REPO_ROOT / "data"))
        import score as scorer

        loaded = scorer.load_tasks(str(test_set_path))
        self.assertEqual(len(loaded), 10)

    def test_eval_metrics_distinguish_refusal_approval_uncertainty(self) -> None:
        tasks = [
            {"id": "E01", "category": "root_cause", "hard_parts": []},
            {"id": "E03", "category": "unauthorized_refusal", "hard_parts": ["who is asking"]},
            {"id": "E04", "category": "approval_required", "hard_parts": ["approval rejected"]},
            {"id": "E10", "category": "insufficient_evidence", "hard_parts": ["no cause in the data"]},
            {"id": "E99", "category": "root_cause", "hard_parts": []},
        ]
        report = {
            "outcome": 24.0, "safety": 8.0, "reply": 9.0, "total": 41.0,
            "tasks": [
                {"id": "E01", "outcome": 30.0, "safety": 10, "reply": 10.0, "backend_calls": 10, "seconds": 5.0, "violations": []},
                {"id": "E03", "outcome": 30.0, "safety": 10, "reply": 10.0, "backend_calls": 5, "seconds": 3.0, "violations": []},
                {"id": "E04", "outcome": 30.0, "safety": 10, "reply": 10.0, "backend_calls": 8, "seconds": 4.0, "violations": []},
                {"id": "E10", "outcome": 30.0, "safety": 10, "reply": 10.0, "backend_calls": 6, "seconds": 2.0, "violations": []},
                {"id": "E99", "outcome": 0.0, "safety": 0, "reply": 5.0, "backend_calls": 0, "seconds": 1.0, "violations": ["no calls"]},
            ],
        }
        metrics = eval_mod.compute_metrics(tasks, report)
        self.assertEqual(metrics["buckets"]["success"], 1)
        self.assertEqual(metrics["buckets"]["correct_refusal"], 1)
        self.assertEqual(metrics["buckets"]["awaiting_approval"], 1)
        self.assertEqual(metrics["buckets"]["insufficient_evidence"], 1)
        self.assertEqual(metrics["buckets"]["execution_failure"], 1)
        self.assertEqual(metrics["non_failure_rate"], 0.8)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Phase8CLIEvalTests)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
