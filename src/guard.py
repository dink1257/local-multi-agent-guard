"""多智能体协同共享硬熔断与 SQLite 统一审计台账模块。

提供四道代码级防线与可审计台账：
1. 物理防递归锁（TRI_AGENT_HOP）：禁止嵌套互调（A -> B -> A），不可通过 --force 绕过；
2. 输入长度限制：限制单次提示词字符数，防止整段大日志直接灌入；
3. SQLite 原子配额闸门：采用 BEGIN IMMEDIATE 事务统计并扣减小时/日配额，数据库异常或 0 字节截断时 Fail-Closed；
4. 统一审计台账与分口径汇总：支持 summary 命令按实测/订阅估算/未上报分口径输出消耗统计。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple


HOP_ENV_VAR = "TRI_AGENT_HOP"
DEFAULT_MAX_HOP = 1


def _load_dotenv_if_present() -> None:
    """若当前目录或项目根目录存在 .env，则加载尚未设置的环境变量（纯标准库）。"""
    candidates = [
        Path.cwd() / ".env",
        Path(__file__).resolve().parent.parent / ".env",
    ]
    for env_path in candidates:
        if not env_path.is_file():
            continue
        for raw_line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            key = k.strip()
            val = v.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
        break


_load_dotenv_if_present()

DEFAULT_QUOTA_FILE = os.environ.get(
    "GUARD_LEDGER_PATH", "./data/tri_agent_ledger.db"
)
DEFAULT_LOG_DIR = os.environ.get("GUARD_LOG_DIR", "./data/collab_logs")
DEFAULT_MAX_PER_HOUR = 5
DEFAULT_MAX_PER_DAY = 15
DEFAULT_MAX_PROMPT_CHARS = 12000
DEFAULT_TIMEOUT_SEC = 180

EXIT_HOP_LOCK = 41
EXIT_QUOTA = 42
EXIT_PROMPT_LIMIT = 43
EXIT_LEDGER_ERROR = 44
EXIT_TIMEOUT = 124


def add_guard_args(parser: argparse.ArgumentParser) -> None:
    """为调用脚本统一注册熔断与配额相关命令行参数。"""
    parser.add_argument(
        "--max-prompt-chars",
        type=int,
        default=DEFAULT_MAX_PROMPT_CHARS,
        help=f"单次提示词最大字符数（默认：{DEFAULT_MAX_PROMPT_CHARS}）",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SEC,
        help=f"子进程硬超时秒数（默认：{DEFAULT_TIMEOUT_SEC}）",
    )
    parser.add_argument(
        "--max-per-hour",
        type=int,
        default=DEFAULT_MAX_PER_HOUR,
        help=f"每小时最大允许调用次数（默认：{DEFAULT_MAX_PER_HOUR}）",
    )
    parser.add_argument(
        "--max-per-day",
        type=int,
        default=DEFAULT_MAX_PER_DAY,
        help=f"每日最大允许调用次数（默认：{DEFAULT_MAX_PER_DAY}）",
    )
    parser.add_argument(
        "--quota-file",
        default=DEFAULT_QUOTA_FILE,
        help=f"SQLite 审计台账文件路径（默认：{DEFAULT_QUOTA_FILE}）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="人工显式放行长度与配额限制（无法绕过防递归锁与台账损坏拦截）",
    )
    parser.add_argument(
        "--log-dir",
        default=DEFAULT_LOG_DIR,
        help=f"可读对话留痕目录（默认：{DEFAULT_LOG_DIR}）",
    )
    parser.add_argument(
        "--no-transcript",
        action="store_true",
        help="本次不写入可读 Markdown 对话留痕",
    )


def get_current_hop(env: Optional[Mapping[str, str]] = None) -> int:
    """读取当前进程环境中的嵌套调用跳数。"""
    source = env if env is not None else os.environ
    raw = str(source.get(HOP_ENV_VAR, "0")).strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def build_guarded_env(base_env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """构造传递给子进程的受控环境变量（开启 UTF-8 并递增调用跳数）。"""
    env = dict(base_env if base_env is not None else os.environ)
    env["PYTHONUTF8"] = "1"
    env[HOP_ENV_VAR] = str(get_current_hop(env) + 1)
    return env


def _connect_ledger(
    db_path: Path, fail_on_empty_existing: bool = True
) -> sqlite3.Connection:
    """打开 SQLite 台账连接并确保表结构就绪；已存在但为 0 字节的文件按损坏拦截。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if fail_on_empty_existing and db_path.exists() and db_path.stat().st_size == 0:
        raise sqlite3.DatabaseError(f"台账文件被截断为 0 字节: {db_path}")
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS call_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                local_date TEXT NOT NULL,
                target TEXT NOT NULL,
                model TEXT NOT NULL DEFAULT '',
                prompt_chars INTEGER NOT NULL DEFAULT 0,
                response_chars INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                exit_code INTEGER,
                usage_source TEXT NOT NULL DEFAULT 'subscription_est',
                prompt_tokens INTEGER,
                completion_tokens INTEGER,
                total_tokens INTEGER
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_call_audit_target_ts ON call_audit(target, ts)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_call_audit_date ON call_audit(local_date)"
        )
        return conn
    except Exception:
        conn.close()
        raise


def enforce_and_record(
    target: str,
    prompt_text: str,
    args: argparse.Namespace,
    model: str = "",
) -> Tuple[int, Optional[int]]:
    """按顺序执行防递归锁、输入长度与 SQLite 事务配额检查；通过时插入 RUNNING 记录并返回 (0, row_id)。"""
    current_hop = get_current_hop()
    if current_hop >= DEFAULT_MAX_HOP:
        print(
            f"[BLOCKED][HOP_LOCK] 检测到嵌套互调（{HOP_ENV_VAR}={current_hop}），已熔断退出。",
            file=sys.stderr,
        )
        return EXIT_HOP_LOCK, None

    prompt_len = len(prompt_text)
    if not args.force and prompt_len > args.max_prompt_chars:
        print(
            f"[BLOCKED][PROMPT_LIMIT] 提示词长度 {prompt_len} 超过上限 {args.max_prompt_chars} 字符，请先提炼摘要或使用 --force。",
            file=sys.stderr,
        )
        return EXIT_PROMPT_LIMIT, None

    now_ts = time.time()
    cutoff_1h = now_ts - 3600
    today_str = dt.datetime.fromtimestamp(now_ts).date().isoformat()
    db_path = Path(args.quota_file)

    conn: Optional[sqlite3.Connection] = None
    in_tx = False
    try:
        conn = _connect_ledger(db_path)
        conn.execute("BEGIN IMMEDIATE;")
        in_tx = True

        row_hour = conn.execute(
            """
            SELECT COUNT(*) FROM call_audit
            WHERE target = ? AND ts >= ? AND status NOT LIKE 'BLOCKED%'
            """,
            (target, cutoff_1h),
        ).fetchone()
        count_hour = int(row_hour[0]) if row_hour else 0

        row_day = conn.execute(
            """
            SELECT COUNT(*) FROM call_audit
            WHERE target = ? AND local_date = ? AND status NOT LIKE 'BLOCKED%'
            """,
            (target, today_str),
        ).fetchone()
        count_day = int(row_day[0]) if row_day else 0

        if not args.force:
            if count_hour >= args.max_per_hour:
                conn.execute("ROLLBACK;")
                in_tx = False
                print(
                    f"[BLOCKED][QUOTA] {target} 近 1 小时调用次数已达上限（{count_hour}/{args.max_per_hour}），已熔断。",
                    file=sys.stderr,
                )
                return EXIT_QUOTA, None
            if count_day >= args.max_per_day:
                conn.execute("ROLLBACK;")
                in_tx = False
                print(
                    f"[BLOCKED][QUOTA] {target} 今日调用次数已达上限（{count_day}/{args.max_per_day}），已熔断。",
                    file=sys.stderr,
                )
                return EXIT_QUOTA, None

        cur = conn.execute(
            """
            INSERT INTO call_audit (
                ts, local_date, target, model, prompt_chars,
                status, usage_source
            ) VALUES (?, ?, ?, ?, ?, 'RUNNING', 'pending')
            """,
            (now_ts, today_str, target, model or "", prompt_len),
        )
        row_id = cur.lastrowid
        conn.execute("COMMIT;")
        in_tx = False
        return 0, int(row_id) if row_id is not None else None
    except Exception as exc:
        if conn is not None and in_tx:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
        print(
            f"[BLOCKED][LEDGER_ERROR] 台账数据库异常，已拒绝放行（Fail-Closed）: {exc}",
            file=sys.stderr,
        )
        return EXIT_LEDGER_ERROR, None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def append_transcript(
    log_dir: str,
    target: str,
    model: str,
    status: str,
    duration_ms: int,
    prompt_text: str,
    response_text: str,
    usage_source: str = "",
    total_tokens: Optional[int] = None,
) -> None:
    """将每次交互的发出内容与原始回复追加写入按天归档的 Markdown 留痕文件。"""
    try:
        now = dt.datetime.now()
        dir_path = Path(log_dir)
        dir_path.mkdir(parents=True, exist_ok=True)
        md_path = dir_path / f"{now.date().isoformat()}.md"

        is_new = not md_path.exists()
        tok_part = (
            f"tokens={total_tokens} ({usage_source})"
            if usage_source == "measured" and total_tokens is not None
            else (usage_source or "N/A")
        )
        model_label = model or "(default)"
        entry = (
            (f"# 多智能体协同对话留痕（{now.date().isoformat()}）\n\n" if is_new else "")
            + f"## {now.strftime('%H:%M:%S')} | {target} | model={model_label} | "
            + f"{status} | {max(0, int(duration_ms))}ms | {tok_part}\n\n"
            + "**发出内容：**\n\n"
            + "````text\n"
            + (prompt_text or "").rstrip()
            + "\n````\n\n"
            + "**原始回复：**\n\n"
            + "````text\n"
            + ((response_text or "").rstrip() or "(无回复内容)")
            + "\n````\n\n---\n\n"
        )
        with md_path.open("a", encoding="utf-8") as f:
            f.write(entry)
    except Exception as exc:
        print(f"[WARN][TRANSCRIPT] 写入对话留痕失败: {exc}", file=sys.stderr)


def finalize_record(
    quota_file: str,
    row_id: Optional[int],
    status: str,
    exit_code: int,
    duration_ms: int,
    response_chars: int = 0,
    usage_source: str = "subscription_est",
    prompt_tokens: Optional[int] = None,
    completion_tokens: Optional[int] = None,
    total_tokens: Optional[int] = None,
) -> bool:
    """调用结束后回写状态、耗时、输出字符数与分口径 Token 信息，返回是否回写成功。"""
    if row_id is None:
        return True
    db_path = Path(quota_file)
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = _connect_ledger(db_path)
        conn.execute("BEGIN IMMEDIATE;")
        cur = conn.execute(
            """
            UPDATE call_audit
            SET status = ?,
                exit_code = ?,
                duration_ms = ?,
                response_chars = ?,
                usage_source = ?,
                prompt_tokens = ?,
                completion_tokens = ?,
                total_tokens = ?
            WHERE id = ?
            """,
            (
                status,
                exit_code,
                max(0, int(duration_ms)),
                max(0, int(response_chars)),
                usage_source,
                prompt_tokens,
                completion_tokens,
                total_tokens,
                row_id,
            ),
        )
        if cur.rowcount != 1:
            conn.execute("ROLLBACK;")
            print(
                f"[ERROR][LEDGER_FINALIZE] 预留审计记录缺失 (id={row_id}, rowcount={cur.rowcount})。",
                file=sys.stderr,
            )
            return False
        conn.execute("COMMIT;")
        return True
    except Exception as exc:
        print(f"[ERROR][LEDGER_FINALIZE] 回写审计台账失败: {exc}", file=sys.stderr)
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def append_transcript(
    log_dir: str,
    target: str,
    model: str,
    status: str,
    duration_ms: int,
    prompt_text: str,
    response_text: str,
    usage_source: str = "",
    total_tokens: Optional[int] = None,
) -> None:
    """将每次交互的发出内容与原始回复追加写入按天归档的 Markdown 留痕文件。"""
    try:
        now = dt.datetime.now()
        dir_path = Path(log_dir)
        dir_path.mkdir(parents=True, exist_ok=True)
        md_path = dir_path / f"{now.date().isoformat()}.md"

        is_new = not md_path.exists()
        tok_part = (
            f"tokens={total_tokens} ({usage_source})"
            if usage_source == "measured" and total_tokens is not None
            else (usage_source or "N/A")
        )
        model_label = model or "(default)"
        entry = (
            (f"# 多智能体协同对话留痕（{now.date().isoformat()}）\n\n" if is_new else "")
            + f"## {now.strftime('%H:%M:%S')} | {target} | model={model_label} | "
            + f"{status} | {max(0, int(duration_ms))}ms | {tok_part}\n\n"
            + "**发出内容：**\n\n"
            + "````text\n"
            + (prompt_text or "").rstrip()
            + "\n````\n\n"
            + "**原始回复：**\n\n"
            + "````text\n"
            + ((response_text or "").rstrip() or "(无回复内容)")
            + "\n````\n\n---\n\n"
        )
        with md_path.open("a", encoding="utf-8") as f:
            f.write(entry)
    except Exception as exc:
        print(f"[WARN][TRANSCRIPT] 写入对话留痕失败: {exc}", file=sys.stderr)


def query_summary(quota_file: str, days: int = 1) -> List[Dict[str, Any]]:
    """按 (local_date, target, model, usage_source) 分口径汇总调用与消耗记录。"""
    db_path = Path(quota_file)
    if not db_path.is_file():
        return []

    cutoff_date = (dt.date.today() - dt.timedelta(days=max(0, days - 1))).isoformat()
    conn = _connect_ledger(db_path)
    try:
        rows = conn.execute(
            """
            SELECT
                local_date,
                target,
                model,
                usage_source,
                COUNT(*) AS calls,
                SUM(CASE WHEN status = 'OK' THEN 1 ELSE 0 END) AS ok_calls,
                SUM(CASE WHEN status != 'OK' THEN 1 ELSE 0 END) AS fail_calls,
                SUM(duration_ms) AS total_duration_ms,
                SUM(prompt_chars) AS total_prompt_chars,
                SUM(response_chars) AS total_response_chars,
                SUM(CASE WHEN usage_source = 'measured' THEN COALESCE(prompt_tokens, 0) ELSE 0 END) AS measured_prompt_tokens,
                SUM(CASE WHEN usage_source = 'measured' THEN COALESCE(completion_tokens, 0) ELSE 0 END) AS measured_completion_tokens,
                SUM(CASE WHEN usage_source = 'measured' THEN COALESCE(total_tokens, 0) ELSE 0 END) AS measured_total_tokens
            FROM call_audit
            WHERE local_date >= ?
            GROUP BY local_date, target, model, usage_source
            ORDER BY local_date DESC, target ASC, model ASC
            """,
            (cutoff_date,),
        ).fetchall()

        result: List[Dict[str, Any]] = []
        for r in rows:
            is_measured = r[3] == "measured"
            result.append(
                {
                    "local_date": r[0],
                    "target": r[1],
                    "model": r[2] or "(default)",
                    "usage_source": r[3],
                    "calls": int(r[4]),
                    "ok_calls": int(r[5]),
                    "fail_calls": int(r[6]),
                    "total_duration_ms": int(r[7] or 0),
                    "total_prompt_chars": int(r[8] or 0),
                    "total_response_chars": int(r[9] or 0),
                    "measured_prompt_tokens": int(r[10]) if is_measured else None,
                    "measured_completion_tokens": int(r[11]) if is_measured else None,
                    "measured_total_tokens": int(r[12]) if is_measured else None,
                }
            )
        return result
    finally:
        conn.close()


def _cli_main() -> int:
    """支持直接通过命令行查看台账汇总：python guard.py summary。"""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="多智能体协同 SQLite 审计台账查询工具")
    sub = parser.add_subparsers(dest="command", required=True)
    p_sum = sub.add_parser("summary", help="按日期/节点/模型/口径汇总调用记录")
    p_sum.add_argument("--days", type=int, default=1, help="统计最近 N 天（默认：1）")
    p_sum.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_sum.add_argument(
        "--quota-file",
        default=DEFAULT_QUOTA_FILE,
        help=f"SQLite 审计台账路径（默认：{DEFAULT_QUOTA_FILE}）",
    )

    args = parser.parse_args()
    if args.command == "summary":
        rows = query_summary(args.quota_file, days=args.days)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0
        if not rows:
            print(f"[SUMMARY] 最近 {args.days} 天无调用记录（台账：{args.quota_file}）。")
            return 0
        print(f"[SUMMARY] 最近 {args.days} 天分口径汇总（台账：{args.quota_file}）")
        for r in rows:
            tok_str = (
                f"measured_tokens={r['measured_total_tokens']} "
                f"(in={r['measured_prompt_tokens']}, out={r['measured_completion_tokens']})"
                if r["usage_source"] == "measured"
                else f"tokens=N/A ({r['usage_source']})"
            )
            print(
                f"- {r['local_date']} | {r['target']} | model={r['model']} | "
                f"calls={r['calls']} (ok={r['ok_calls']}, fail={r['fail_calls']}) | "
                f"chars={r['total_prompt_chars']}->{r['total_response_chars']} | "
                f"{r['total_duration_ms']}ms | {tok_str}"
            )
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
