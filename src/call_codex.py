"""本地 Codex CLI 非交互调用封装脚本（集成四道硬熔断与 SQLite 审计台账）。"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import guard  # noqa: E402


def find_codex_exe() -> str:
    """自动定位本机 codex 可执行文件路径（支持 CODEX_BIN 环境变量覆盖）。"""
    env_bin = os.environ.get("CODEX_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin

    which_codex = shutil.which("codex")
    if which_codex:
        return which_codex

    local_appdata = os.environ.get("LOCALAPPDATA", "")
    if local_appdata:
        bin_root = Path(local_appdata) / "OpenAI" / "Codex" / "bin"
        if bin_root.is_dir():
            candidates = list(bin_root.glob("*/codex.exe"))
            if candidates:
                return str(max(candidates, key=lambda p: p.stat().st_mtime))

    raise FileNotFoundError(
        "未找到 codex 可执行文件，请将其加入 PATH 或通过 CODEX_BIN 环境变量指定。"
    )


def load_prompt(args: argparse.Namespace) -> str:
    """按参数优先级读取提示词文本（--prompt > --prompt-file > stdin）。"""
    if args.prompt is not None:
        return args.prompt
    if args.prompt_file:
        return Path(args.prompt_file).read_text(encoding="utf-8")
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise ValueError("必须通过 --prompt、--prompt-file 或标准输入提供提示词。")


def build_command(
    codex_exe: str,
    args: argparse.Namespace,
    output_path: str,
) -> List[str]:
    """根据运行模式拼装 codex exec / codex exec resume 命令参数。"""
    effort_cfg = f'model_reasoning_effort="{args.reasoning_effort}"'

    if args.resume_id:
        cmd: List[str] = [codex_exe, "exec", "resume", "-c", effort_cfg]
        if args.model:
            cmd.extend(["-m", args.model])
        if args.ephemeral:
            cmd.append("--ephemeral")
        cmd.extend(["--skip-git-repo-check", "-o", output_path, args.resume_id, "-"])
        return cmd

    cmd = [
        codex_exe,
        "exec",
        "-C",
        args.workdir,
        "-s",
        args.sandbox,
        "-c",
        effort_cfg,
        "--color",
        "never",
        "--skip-git-repo-check",
        "-o",
        output_path,
    ]
    if args.model:
        cmd.extend(["-m", args.model])
    if args.ephemeral:
        cmd.append("--ephemeral")
    cmd.append("-")
    return cmd


def parse_args() -> argparse.Namespace:
    """解析命令行参数。"""
    parser = argparse.ArgumentParser(
        description="调用本地 Codex CLI 执行受熔断保护的非交互任务"
    )
    parser.add_argument("--prompt", help="直接传入的提示词内容")
    parser.add_argument("--prompt-file", help="从 UTF-8 文件读取提示词")
    parser.add_argument(
        "--workdir",
        default=".",
        help="Codex 工作目录（默认：当前目录）",
    )
    parser.add_argument(
        "--sandbox",
        default="read-only",
        choices=["read-only", "workspace-write", "danger-full-access"],
        help="沙箱权限模式（默认：read-only）",
    )
    parser.add_argument(
        "--reasoning-effort",
        default="medium",
        choices=["low", "medium", "high", "xhigh"],
        help="推理深度档位（默认：medium）",
    )
    parser.add_argument("--model", help="指定 Codex 使用的模型名称")
    parser.add_argument(
        "--ephemeral",
        action="store_true",
        help="临时会话模式，不将记录持久化到本地历史",
    )
    parser.add_argument("--resume-id", help="需要接续的已有 Codex 会话 ID")
    parser.add_argument(
        "--output-file",
        help="将最终回复写入指定文件（不指定时由脚本自动读取后清理临时文件）",
    )
    parser.add_argument("--raw", action="store_true", help="输出原始 stdout 与 stderr")
    guard.add_guard_args(parser)
    return parser.parse_args()


def main() -> int:
    """脚本主入口。"""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    args = parse_args()
    prompt_text = load_prompt(args)

    guard_rc, row_id = guard.enforce_and_record(
        "codex", prompt_text, args, model=args.model or ""
    )
    if guard_rc != 0:
        return guard_rc

    t0 = time.monotonic()
    temp_output_path: Optional[str] = None
    final_status = "ERROR"
    final_rc = 1
    resp_chars = 0
    resp_text_log = ""
    finalize_ok = True

    try:
        codex_exe = find_codex_exe()
        if args.output_file:
            output_path = args.output_file
        else:
            fd, temp_output_path = tempfile.mkstemp(
                prefix="codex_reply_", suffix=".txt"
            )
            os.close(fd)
            output_path = temp_output_path

        env = guard.build_guarded_env()
        cmd = build_command(codex_exe, args, output_path)
        proc = subprocess.run(
            cmd,
            input=prompt_text,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            cwd=args.workdir,
            env=env,
            timeout=args.timeout,
        )

        reply_path = Path(output_path)
        reply_text = (
            reply_path.read_text(encoding="utf-8", errors="replace").strip()
            if reply_path.is_file()
            else ""
        )
        resp_text_log = reply_text or (proc.stdout or proc.stderr or "").strip()
        resp_chars = len(reply_text) if reply_text else len(proc.stdout or "")

        if args.raw:
            if proc.stdout:
                print("=== STDOUT ===")
                print(proc.stdout.rstrip())
            if proc.stderr:
                print("=== STDERR ===", file=sys.stderr)
                print(proc.stderr.rstrip(), file=sys.stderr)
        else:
            if proc.returncode == 0 and reply_text:
                print(reply_text)
            else:
                if reply_text:
                    print(reply_text)
                if proc.stdout:
                    print(proc.stdout.rstrip())
                if proc.stderr:
                    print(proc.stderr.rstrip(), file=sys.stderr)

        final_rc = proc.returncode
        final_status = "OK" if proc.returncode == 0 else "ERROR"
    except subprocess.TimeoutExpired:
        final_rc = guard.EXIT_TIMEOUT
        final_status = "TIMEOUT"
        resp_text_log = f"[TIMEOUT] 执行超过 {args.timeout} 秒"
        print(
            f"[BLOCKED][TIMEOUT] codex 执行超过 {args.timeout} 秒，已强杀进程。",
            file=sys.stderr,
        )
    except Exception as exc:
        final_rc = 1
        final_status = "ERROR"
        resp_text_log = f"[ERROR] {exc}"
        print(f"[CODEX][ERROR] {exc}", file=sys.stderr)
    finally:
        duration_ms = round((time.monotonic() - t0) * 1000)
        finalize_ok = guard.finalize_record(
            args.quota_file,
            row_id,
            status=final_status,
            exit_code=final_rc,
            duration_ms=duration_ms,
            response_chars=resp_chars,
            usage_source="subscription_est",
        )
        if not args.no_transcript:
            guard.append_transcript(
                args.log_dir,
                target="codex",
                model=args.model or "",
                status=final_status,
                duration_ms=duration_ms,
                prompt_text=prompt_text,
                response_text=resp_text_log,
                usage_source="subscription_est",
            )
        if temp_output_path and os.path.exists(temp_output_path):
            try:
                os.remove(temp_output_path)
            except OSError:
                pass

    if not finalize_ok and final_rc == 0:
        return guard.EXIT_LEDGER_ERROR
    return final_rc


if __name__ == "__main__":
    raise SystemExit(main())
