"""本地 Antigravity CLI（agy）非交互调用封装脚本（集成四道硬熔断与 SQLite 审计台账）。"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import List

sys.path.insert(0, str(Path(__file__).resolve().parent))
import guard  # noqa: E402


def find_agy_exe() -> str:
    """自动定位本机 agy 可执行文件路径（支持 AGY_BIN 环境变量覆盖）。"""
    env_bin = os.environ.get("AGY_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin

    which_agy = shutil.which("agy")
    if which_agy:
        return which_agy

    candidates: List[Path] = []
    local_appdata = os.environ.get("LOCALAPPDATA", "")
    if local_appdata:
        candidates.append(Path(local_appdata) / "agy" / "bin" / "agy.exe")

    user_profile = os.environ.get("USERPROFILE", "")
    if user_profile:
        candidates.append(Path(user_profile) / ".local" / "bin" / "agy.exe")

    for path in candidates:
        if path.is_file():
            return str(path)

    raise FileNotFoundError(
        "未找到 agy 可执行文件，请将其加入 PATH 或通过 AGY_BIN 环境变量指定。"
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
    agy_exe: str,
    args: argparse.Namespace,
    prompt_text: str,
) -> List[str]:
    """根据运行参数拼装 agy 非交互（print）命令。"""
    cmd: List[str] = [agy_exe]
    if args.sandbox:
        cmd.append("--sandbox")
    if args.disable_slash_commands:
        cmd.append("--disable-slash-commands")
    if args.effort:
        cmd.extend(["--effort", args.effort])
    if args.timeout:
        cmd.extend(["--print-timeout", f"{args.timeout}s"])
    if args.model:
        cmd.extend(["--model", args.model])
    if args.resume_id:
        cmd.extend(["--conversation", args.resume_id])
    if args.output_format:
        cmd.extend(["--output-format", args.output_format])
    cmd.extend(["-p", prompt_text])
    return cmd


def parse_args() -> argparse.Namespace:
    """解析命令行参数。"""
    parser = argparse.ArgumentParser(
        description="调用本地 Antigravity CLI（agy）执行受熔断保护的非交互任务"
    )
    parser.add_argument("--prompt", help="直接传入的提示词内容")
    parser.add_argument("--prompt-file", help="从 UTF-8 文件读取提示词")
    parser.add_argument("--workdir", default=".", help="工作目录（默认：当前目录）")
    parser.add_argument(
        "--output-format",
        default="text",
        choices=["text", "json"],
        help="输出格式（默认：text）",
    )
    parser.add_argument("--model", help="指定模型名称")
    parser.add_argument(
        "--effort",
        default="medium",
        choices=["low", "medium", "high", "xhigh", "max"],
        help="推理深度档位（默认：medium）",
    )
    parser.add_argument("--resume-id", help="需要接续的已有会话 ID")
    parser.add_argument(
        "--sandbox",
        dest="sandbox",
        action="store_true",
        default=True,
        help="启用终端受限沙箱模式（默认开启）",
    )
    parser.add_argument(
        "--no-sandbox",
        dest="sandbox",
        action="store_false",
        help="关闭终端受限沙箱模式",
    )
    parser.add_argument(
        "--allow-skills",
        dest="disable_slash_commands",
        action="store_false",
        default=True,
        help="允许展开斜杠命令与技能（默认禁用以控制开销）",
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
        "agy", prompt_text, args, model=args.model or ""
    )
    if guard_rc != 0:
        return guard_rc

    t0 = time.monotonic()
    final_status = "ERROR"
    final_rc = 1
    resp_chars = 0
    resp_text_log = ""
    finalize_ok = True

    try:
        agy_exe = find_agy_exe()
        env = guard.build_guarded_env()
        cmd = build_command(agy_exe, args, prompt_text)
        proc = subprocess.run(
            cmd,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            cwd=args.workdir,
            env=env,
            timeout=args.timeout,
        )
        resp_text_log = (proc.stdout or proc.stderr or "").strip()
        resp_chars = len((proc.stdout or "").strip())

        if args.raw:
            if proc.stdout:
                print("=== STDOUT ===")
                print(proc.stdout.rstrip())
            if proc.stderr:
                print("=== STDERR ===", file=sys.stderr)
                print(proc.stderr.rstrip(), file=sys.stderr)
        else:
            if proc.returncode == 0 and proc.stdout:
                print(proc.stdout.rstrip())
            else:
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
            f"[BLOCKED][TIMEOUT] agy 执行超过 {args.timeout} 秒，已强杀进程。",
            file=sys.stderr,
        )
    except Exception as exc:
        final_rc = 1
        final_status = "ERROR"
        resp_text_log = f"[ERROR] {exc}"
        print(f"[AGY][ERROR] {exc}", file=sys.stderr)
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
                target="agy",
                model=args.model or "",
                status=final_status,
                duration_ms=duration_ms,
                prompt_text=prompt_text,
                response_text=resp_text_log,
                usage_source="subscription_est",
            )

    if not finalize_ok and final_rc == 0:
        return guard.EXIT_LEDGER_ERROR
    return final_rc


if __name__ == "__main__":
    raise SystemExit(main())
