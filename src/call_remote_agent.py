"""远端私有 OpenAI 兼容 Agent 只读会审调用脚本（经免密 SSH + Docker 内网直连）。

设计要点：
1. 不暴露远端容器端口、不将容器密钥复制到本地；
2. 远端请求显式禁用代理与跨主机重定向，防止 Bearer 密钥意外外发；
3. 接入 guard 四道硬熔断与 SQLite 生命周期记账，并提取 API 返回的 usage 实测 Token。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import guard  # noqa: E402


DEFAULT_SYSTEM_PROMPT = (
    "你正在参与一次多智能体方案/问题会审，请结合你的长期记忆与业务背景"
    "给出客观、精炼的评审意见；不要修改任何生产文件或外部配置。"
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


def build_remote_python(
    payload: dict,
    api_url: str,
    key_env_name: str,
    request_timeout: int,
) -> str:
    """构造在远端容器内执行的轻量请求脚本（密钥仅在容器内读取，绝不回传）。"""
    payload_b64 = base64.b64encode(
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
    ).decode("ascii")
    url_b64 = base64.b64encode(api_url.encode("utf-8")).decode("ascii")
    key_env_b64 = base64.b64encode(key_env_name.encode("utf-8")).decode("ascii")

    return f"""import base64, json, os, sys, urllib.error, urllib.request

key_name = base64.b64decode("{key_env_b64}").decode("utf-8")
api_url = base64.b64decode("{url_b64}").decode("utf-8")
key = os.environ.get(key_name, "")
if not key:
    for env_path in ("/opt/data/.env", "/app/.env"):
        if os.path.isfile(env_path):
            with open(env_path, encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if line.startswith(key_name + "="):
                        key = line.split("=", 1)[1].strip().strip('"').strip("'")
                        break
        if key:
            break

if not key:
    sys.stderr.write(f"容器内未找到 {{key_name}}\\n")
    sys.exit(2)

class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(newurl, code, f"禁止重定向携带鉴权头: {{msg}}", headers, fp)

body = base64.b64decode("{payload_b64}")
req = urllib.request.Request(
    api_url,
    data=body,
    headers={{
        "Content-Type": "application/json",
        "Authorization": f"Bearer {{key}}",
    }},
    method="POST",
)
opener = urllib.request.build_opener(urllib.request.ProxyHandler({{}}), _NoRedirectHandler())
try:
    with opener.open(req, timeout={request_timeout}) as resp:
        sys.stdout.write(resp.read().decode("utf-8", errors="replace"))
except urllib.error.HTTPError as e:
    err_body = e.read().decode("utf-8", errors="replace")
    sys.stderr.write(f"HTTP {{e.code}}: {{err_body}}\\n")
    sys.exit(1)
"""


def parse_args() -> argparse.Namespace:
    """解析命令行参数（敏感连接信息优先读取环境变量或命令行显式传入）。"""
    parser = argparse.ArgumentParser(
        description="调用远端私有 OpenAI 兼容 Agent 参与只读会审"
    )
    parser.add_argument("--prompt", help="直接传入的提示词内容")
    parser.add_argument("--prompt-file", help="从 UTF-8 文件读取提示词")
    parser.add_argument(
        "--system",
        default=DEFAULT_SYSTEM_PROMPT,
        help="系统提示词（默认附带只读会审约束）",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("REMOTE_AGENT_MODEL", "remote-agent"),
        help="远端接口模型名称（或设置 REMOTE_AGENT_MODEL）",
    )
    parser.add_argument(
        "--ssh-host",
        default=os.environ.get("REMOTE_AGENT_SSH_HOST", ""),
        help="SSH 目标（如 user@192.0.2.10，或设置 REMOTE_AGENT_SSH_HOST）",
    )
    parser.add_argument(
        "--ssh-key",
        default=os.environ.get("REMOTE_AGENT_SSH_KEY", ""),
        help="SSH 私钥路径（或设置 REMOTE_AGENT_SSH_KEY）",
    )
    parser.add_argument(
        "--container",
        default=os.environ.get("REMOTE_AGENT_CONTAINER", ""),
        help="远端 Docker 容器名（或设置 REMOTE_AGENT_CONTAINER）",
    )
    parser.add_argument(
        "--api-url",
        default=os.environ.get(
            "REMOTE_AGENT_API_URL", "http://127.0.0.1:8642/v1/chat/completions"
        ),
        help="容器内本地 API 地址",
    )
    parser.add_argument(
        "--key-env",
        default=os.environ.get("REMOTE_AGENT_KEY_ENV", "API_SERVER_KEY"),
        help="容器内 API 密钥环境变量名",
    )
    parser.add_argument("--raw", action="store_true", help="输出完整原始 JSON 响应")
    guard.add_guard_args(parser)
    return parser.parse_args()


def main() -> int:
    """脚本主入口。"""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    args = parse_args()
    if not args.ssh_host or not args.container:
        print(
            "[CONFIG_ERROR] 必须通过参数或环境变量提供 --ssh-host 与 --container。",
            file=sys.stderr,
        )
        return 2
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", args.container):
        print("[CONFIG_ERROR] 非法的容器名称。", file=sys.stderr)
        return 2
    parsed_url = urllib.parse.urlparse(args.api_url)
    if parsed_url.scheme not in ("http", "https") or (parsed_url.hostname or "") not in (
        "127.0.0.1",
        "localhost",
        "::1",
    ):
        print(
            "[CONFIG_ERROR] --api-url 必须限定为容器本地回环地址（127.0.0.1 / localhost / ::1），防止密钥外发。",
            file=sys.stderr,
        )
        return 2

    prompt_text = load_prompt(args)
    guard_rc, row_id = guard.enforce_and_record(
        "remote_agent", prompt_text, args, model=args.model
    )
    if guard_rc != 0:
        return guard_rc

    t0 = time.monotonic()
    final_status = "ERROR"
    final_rc = 1
    resp_chars = 0
    resp_text_log = ""
    usage_source = "api_unreported"
    p_tok: Optional[int] = None
    c_tok: Optional[int] = None
    t_tok: Optional[int] = None
    finalize_ok = True

    try:
        messages = []
        if args.system:
            messages.append({"role": "system", "content": args.system})
        messages.append({"role": "user", "content": prompt_text})

        payload = {"model": args.model, "messages": messages, "stream": False}
        req_timeout = max(5, args.timeout - 5)
        remote_script = build_remote_python(
            payload, args.api_url, args.key_env, req_timeout
        )
        env = guard.build_guarded_env()

        next_hop = env.get(guard.HOP_ENV_VAR, "1")
        ssh_cmd = ["ssh", "-o", "ConnectTimeout=10", "-o", "BatchMode=yes"]
        if args.ssh_key:
            ssh_cmd.extend(["-i", args.ssh_key])
        ssh_cmd.extend(
            [
                args.ssh_host,
                f"docker exec -i -e {guard.HOP_ENV_VAR}={next_hop} {args.container} python3 -",
            ]
        )

        proc = subprocess.run(
            ssh_cmd,
            input=remote_script,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            env=env,
            timeout=args.timeout,
        )

        if proc.returncode != 0:
            if proc.stdout:
                print(proc.stdout.rstrip())
            if proc.stderr:
                print(proc.stderr.rstrip(), file=sys.stderr)
            resp_text_log = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
            final_rc = proc.returncode
            final_status = "ERROR"
        else:
            raw_out = proc.stdout.strip()
            if args.raw:
                print(raw_out)

            data = json.loads(raw_out)
            content = str(data["choices"][0]["message"]["content"]).strip()
            resp_text_log = content
            resp_chars = len(content)

            usage = data.get("usage")
            if isinstance(usage, dict):
                raw_p = usage.get("prompt_tokens")
                raw_c = usage.get("completion_tokens")
                raw_t = usage.get("total_tokens")
                if any(isinstance(x, int) for x in (raw_p, raw_c, raw_t)):
                    usage_source = "measured"
                    p_tok = raw_p if isinstance(raw_p, int) else None
                    c_tok = raw_c if isinstance(raw_c, int) else None
                    t_tok = raw_t if isinstance(raw_t, int) else None

            if not args.raw:
                print(content)

            final_rc = 0
            final_status = "OK"
    except subprocess.TimeoutExpired:
        final_rc = guard.EXIT_TIMEOUT
        final_status = "TIMEOUT"
        resp_text_log = f"[TIMEOUT] 执行超过 {args.timeout} 秒"
        print(
            f"[BLOCKED][TIMEOUT] 远端 Agent 执行超过 {args.timeout} 秒，已强杀进程。",
            file=sys.stderr,
        )
    except Exception as exc:
        final_rc = 1
        final_status = "ERROR"
        resp_text_log = f"[ERROR] {exc}"
        print(f"[REMOTE_AGENT][ERROR] {exc}", file=sys.stderr)
    finally:
        duration_ms = round((time.monotonic() - t0) * 1000)
        finalize_ok = guard.finalize_record(
            args.quota_file,
            row_id,
            status=final_status,
            exit_code=final_rc,
            duration_ms=duration_ms,
            response_chars=resp_chars,
            usage_source=usage_source,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=t_tok,
        )
        if not args.no_transcript:
            guard.append_transcript(
                args.log_dir,
                target="remote_agent",
                model=args.model,
                status=final_status,
                duration_ms=duration_ms,
                prompt_text=prompt_text,
                response_text=resp_text_log,
                usage_source=usage_source,
                total_tokens=t_tok,
            )

    if not finalize_ok and final_rc == 0:
        return guard.EXIT_LEDGER_ERROR
    return final_rc


if __name__ == "__main__":
    raise SystemExit(main())
