"""guard.py 单元测试套件（纯 Python 标准库）。"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import guard  # noqa: E402


def _make_args(
    db_path: str,
    max_prompt_chars: int = 12000,
    max_per_hour: int = 5,
    max_per_day: int = 15,
    force: bool = False,
) -> argparse.Namespace:
    return argparse.Namespace(
        max_prompt_chars=max_prompt_chars,
        timeout=180,
        max_per_hour=max_per_hour,
        max_per_day=max_per_day,
        quota_file=db_path,
        force=force,
    )


class TestGuard(unittest.TestCase):
    """覆盖四道硬熔断、Fail-Closed 与分口径汇总逻辑。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmpdir.name) / "ledger.db")
        self._orig_hop = os.environ.get(guard.HOP_ENV_VAR)
        os.environ.pop(guard.HOP_ENV_VAR, None)

    def tearDown(self) -> None:
        if self._orig_hop is None:
            os.environ.pop(guard.HOP_ENV_VAR, None)
        else:
            os.environ[guard.HOP_ENV_VAR] = self._orig_hop
        self.tmpdir.cleanup()

    def test_hop_lock_blocks_even_with_force(self) -> None:
        os.environ[guard.HOP_ENV_VAR] = "1"
        args = _make_args(self.db_path, force=True)
        rc, row_id = guard.enforce_and_record("codex", "hello", args)
        self.assertEqual(rc, guard.EXIT_HOP_LOCK)
        self.assertIsNone(row_id)

    def test_prompt_length_limit(self) -> None:
        args = _make_args(self.db_path, max_prompt_chars=5)
        rc, row_id = guard.enforce_and_record("codex", "123456", args)
        self.assertEqual(rc, guard.EXIT_PROMPT_LIMIT)
        self.assertIsNone(row_id)

    def test_quota_limit_blocks_when_exceeded(self) -> None:
        args = _make_args(self.db_path, max_per_hour=1, max_per_day=5)
        rc1, row1 = guard.enforce_and_record("codex", "first", args)
        self.assertEqual(rc1, 0)
        self.assertIsNotNone(row1)
        self.assertTrue(guard.finalize_record(self.db_path, row1, "OK", 0, 100, 10))

        rc2, row2 = guard.enforce_and_record("codex", "second", args)
        self.assertEqual(rc2, guard.EXIT_QUOTA)
        self.assertIsNone(row2)

    def test_fail_closed_on_corrupt_and_empty_db(self) -> None:
        Path(self.db_path).write_text("NOT_A_SQLITE_FILE", encoding="utf-8")
        args = _make_args(self.db_path)
        rc_bad, _ = guard.enforce_and_record("codex", "hello", args)
        self.assertEqual(rc_bad, guard.EXIT_LEDGER_ERROR)

        empty_db = str(Path(self.tmpdir.name) / "empty.db")
        Path(empty_db).write_bytes(b"")
        rc_empty, _ = guard.enforce_and_record("codex", "hello", _make_args(empty_db))
        self.assertEqual(rc_empty, guard.EXIT_LEDGER_ERROR)

    def test_finalize_missing_row_returns_false(self) -> None:
        args = _make_args(self.db_path)
        rc, row_id = guard.enforce_and_record("codex", "hello", args)
        self.assertEqual(rc, 0)
        self.assertIsNotNone(row_id)
        ok = guard.finalize_record(self.db_path, 999999, "OK", 0, 10)
        self.assertFalse(ok)

    def test_summary_separates_measured_and_subscription_est(self) -> None:
        args = _make_args(self.db_path)
        rc1, r1 = guard.enforce_and_record("codex", "abc", args, model="m-cli")
        self.assertEqual(rc1, 0)
        guard.finalize_record(
            self.db_path, r1, "OK", 0, 200, 20, usage_source="subscription_est"
        )

        rc2, r2 = guard.enforce_and_record("remote_agent", "defg", args, model="m-api")
        self.assertEqual(rc2, 0)
        guard.finalize_record(
            self.db_path,
            r2,
            "OK",
            0,
            150,
            30,
            usage_source="measured",
            prompt_tokens=100,
            completion_tokens=25,
            total_tokens=125,
        )

        rows = guard.query_summary(self.db_path, days=1)
        by_target = {r["target"]: r for r in rows}
        self.assertIsNone(by_target["codex"]["measured_total_tokens"])
        self.assertEqual(by_target["remote_agent"]["measured_total_tokens"], 125)

    def test_remote_agent_rejects_non_loopback_api_url(self) -> None:
        script = Path(__file__).resolve().parent.parent / "src" / "call_remote_agent.py"
        proc = subprocess.run(
            [
                sys.executable,
                str(script),
                "--ssh-host",
                "user@192.0.2.10",
                "--container",
                "demo",
                "--api-url",
                "http://example.com/v1/chat/completions",
                "--prompt",
                "test",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("127.0.0.1", proc.stderr)

    def test_evolve_memory_loads_dotenv(self) -> None:
        script = Path(__file__).resolve().parent.parent / "src" / "evolve_memory.py"
        with tempfile.TemporaryDirectory() as td:
            Path(td, ".env").write_text(
                "REMOTE_AGENT_SSH_HOST=demo@192.0.2.99\n", encoding="utf-8"
            )
            env = os.environ.copy()
            env.pop("REMOTE_AGENT_SSH_HOST", None)
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import sys; sys.path.insert(0, sys.argv[1]); "
                        "import evolve_memory; "
                        "print(evolve_memory.build_parser().parse_args(['show-memory']).ssh_host)"
                    ),
                    str(script.parent),
                ],
                cwd=td,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout.strip(), "demo@192.0.2.99")

    def test_append_transcript_creates_daily_markdown(self) -> None:
        log_dir = Path(self.tmpdir.name) / "collab_logs"
        guard.append_transcript(
            str(log_dir),
            target="remote_agent",
            model="m-demo",
            status="OK",
            duration_ms=321,
            prompt_text="请测试留痕",
            response_text="留痕成功",
            usage_source="measured",
            total_tokens=99,
        )
        md_file = log_dir / f"{dt.date.today().isoformat()}.md"
        self.assertTrue(md_file.is_file())
        content = md_file.read_text(encoding="utf-8")
        self.assertIn("remote_agent", content)
        self.assertIn("tokens=99 (measured)", content)
        self.assertIn("请测试留痕", content)
        self.assertIn("留痕成功", content)


if __name__ == "__main__":
    unittest.main()
