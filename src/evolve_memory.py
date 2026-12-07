"""远端 Agent 长期记忆与技能受控反哺工具（含人工确认闸门与自动备份）。

设计原则：
1. 默认处于只读 / dry-run 预览模式，绝不擅自修改远端生产记忆或技能目录；
2. 仅当同时传入 --apply 与 --confirm 时才执行远端写入；
3. 每次写入前自动生成带时间戳的 .bak-YYYYMMDD-HHMMSS 备份（保留原权限）。
"""

from __future__ import annotations

import argparse
import base64
import difflib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import guard as _guard  # noqa: E402,F401  # 触发 .env 自动加载


def run_remote_python(
    ssh_host: str,
    ssh_key: str,
    script: str,
    timeout: int = 30,
) -> str:
    """通过免密 SSH 在远端宿主机执行轻量只读或受控 Python 脚本。"""
    cmd = ["ssh", "-o", "ConnectTimeout=10", "-o", "BatchMode=yes"]
    if ssh_key:
        cmd.extend(["-i", ssh_key])
    cmd.extend([ssh_host, "python3 -"])

    proc = subprocess.run(
        cmd,
        input=script,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip() or f"SSH 退出码 {proc.returncode}"
        raise RuntimeError(err)
    return proc.stdout


def cmd_show_memory(args: argparse.Namespace) -> int:
    """只读拉取远端 MEMORY.md 的统计信息与全文内容。"""
    path_b64 = base64.b64encode(args.memory_path.encode("utf-8")).decode("ascii")
    script = f"""import base64, json, os
p = base64.b64decode("{path_b64}").decode("utf-8")
if not os.path.isfile(p):
    print(json.dumps({{"exists": False, "path": p}}, ensure_ascii=False))
else:
    data = open(p, "rb").read()
    text = data.decode("utf-8", errors="replace")
    print(json.dumps({{
        "exists": True,
        "path": p,
        "bytes": len(data),
        "lines": len(text.splitlines()),
        "content": text,
    }}, ensure_ascii=False))
"""
    info = json.loads(run_remote_python(args.ssh_host, args.ssh_key, script))
    if not info.get("exists"):
        print(f"[MISSING] 远端文件不存在: {info['path']}")
        return 1

    print(
        f"[MEMORY.md] path={info['path']} | bytes={info['bytes']} | lines={info['lines']}"
    )
    print("--- CONTENT ---")
    print(info["content"].rstrip())
    return 0


def cmd_list_skills(args: argparse.Namespace) -> int:
    """只读列出远端 skills 目录下的现有技能名称。"""
    dir_b64 = base64.b64encode(args.skills_dir.encode("utf-8")).decode("ascii")
    script = f"""import base64, json, os
d = base64.b64decode("{dir_b64}").decode("utf-8")
if not os.path.isdir(d):
    print(json.dumps({{"exists": False, "dir": d, "skills": []}}, ensure_ascii=False))
else:
    items = []
    for name in sorted(os.listdir(d)):
        sub = os.path.join(d, name)
        if os.path.isdir(sub):
            has_md = os.path.isfile(os.path.join(sub, "SKILL.md"))
            items.append({{"name": name, "has_skill_md": has_md}})
    print(json.dumps({{"exists": True, "dir": d, "skills": items}}, ensure_ascii=False))
"""
    info = json.loads(run_remote_python(args.ssh_host, args.ssh_key, script))
    if not info.get("exists"):
        print(f"[MISSING] 远端目录不存在: {info['dir']}")
        return 1

    skills = info.get("skills", [])
    print(f"[SKILLS_DIR] {info['dir']} (共 {len(skills)} 个目录)")
    for item in skills:
        mark = "SKILL.md" if item["has_skill_md"] else "无SKILL.md"
        print(f"- {item['name']} ({mark})")
    return 0


def _build_appended_memory(current_text: str, entry_text: str) -> str:
    """规范拼接原有记忆与新增条目。"""
    entry_clean = entry_text.strip()
    if not entry_clean:
        raise ValueError("拟追加的条目内容为空。")
    if not current_text.strip():
        return entry_clean + "\n"
    return current_text.rstrip() + "\n\n" + entry_clean + "\n"


def cmd_append_memory(args: argparse.Namespace) -> int:
    """预览或确认追加精炼条目到远端 MEMORY.md。"""
    entry_text = Path(args.entry_file).read_text(encoding="utf-8")
    path_b64 = base64.b64encode(args.memory_path.encode("utf-8")).decode("ascii")

    read_script = f"""import base64, json, os
p = base64.b64decode("{path_b64}").decode("utf-8")
if not os.path.isfile(p):
    print(json.dumps({{"exists": False, "path": p}}, ensure_ascii=False))
else:
    raw = open(p, "rb").read()
    print(json.dumps({{
        "exists": True,
        "path": p,
        "bytes": len(raw),
        "content": raw.decode("utf-8", errors="replace"),
    }}, ensure_ascii=False))
"""
    info = json.loads(run_remote_python(args.ssh_host, args.ssh_key, read_script))
    if not info.get("exists"):
        print(f"[MISSING] 远端文件不存在: {info['path']}")
        return 1

    old_text = info["content"]
    new_text = _build_appended_memory(old_text, entry_text)

    diff_lines = list(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile="MEMORY.md (before)",
            tofile="MEMORY.md (after)",
            lineterm="",
            n=2,
        )
    )
    print(f"[PREVIEW] 当前字节={info['bytes']} -> 预计字节={len(new_text.encode('utf-8'))}")
    print("\n".join(diff_lines) if diff_lines else "(无变化)")

    if not (args.apply and args.confirm):
        print("\n[DRY-RUN] 未执行远端写入。如需正式落盘，请同时传入 --apply --confirm。")
        return 0

    new_b64 = base64.b64encode(new_text.encode("utf-8")).decode("ascii")
    write_script = f"""import base64, datetime, json, os, shutil, tempfile
p = base64.b64decode("{path_b64}").decode("utf-8")
ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
bak = f"{{p}}.bak-{{ts}}-{{os.getpid()}}"
shutil.copy2(p, bak)
new_bytes = base64.b64decode("{new_b64}")
fd, tmp_p = tempfile.mkstemp(dir=os.path.dirname(p), prefix=".tmp_mem_")
try:
    with os.fdopen(fd, "wb") as f:
        f.write(new_bytes)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_p, p)
except Exception:
    if os.path.exists(tmp_p):
        os.remove(tmp_p)
    raise
print(json.dumps({{"backup": bak, "path": p, "bytes": len(new_bytes)}}, ensure_ascii=False))
"""
    res = json.loads(run_remote_python(args.ssh_host, args.ssh_key, write_script))
    print(
        f"[APPLIED] 已备份至 {res['backup']}，并更新 {res['path']}（最新 {res['bytes']} 字节）。"
    )
    return 0


def cmd_write_skill(args: argparse.Namespace) -> int:
    """预览或确认写入技能文件到远端 skills/<skill-name>/SKILL.md。"""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", args.skill_name):
        raise ValueError("skill-name 仅允许字母、数字、下划线与连字符。")

    new_text = Path(args.content_file).read_text(encoding="utf-8")
    target_path = f"{args.skills_dir.rstrip('/')}/{args.skill_name}/SKILL.md"
    target_b64 = base64.b64encode(target_path.encode("utf-8")).decode("ascii")

    read_script = f"""import base64, json, os
p = base64.b64decode("{target_b64}").decode("utf-8")
if not os.path.isfile(p):
    print(json.dumps({{"exists": False, "path": p, "content": ""}}, ensure_ascii=False))
else:
    raw = open(p, "rb").read()
    print(json.dumps({{
        "exists": True,
        "path": p,
        "bytes": len(raw),
        "content": raw.decode("utf-8", errors="replace"),
    }}, ensure_ascii=False))
"""
    info = json.loads(run_remote_python(args.ssh_host, args.ssh_key, read_script))
    old_text = info.get("content", "")

    diff_lines = list(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=f"{target_path} (before)",
            tofile=f"{target_path} (after)",
            lineterm="",
            n=2,
        )
    )
    print(
        f"[PREVIEW] target={target_path} | exists={info['exists']} | new_bytes={len(new_text.encode('utf-8'))}"
    )
    print("\n".join(diff_lines) if diff_lines else "(无变化)")

    if not (args.apply and args.confirm):
        print("\n[DRY-RUN] 未执行远端写入。如需正式落盘，请同时传入 --apply --confirm。")
        return 0

    new_b64 = base64.b64encode(new_text.encode("utf-8")).decode("ascii")
    write_script = f"""import base64, datetime, json, os, shutil, tempfile
p = base64.b64decode("{target_b64}").decode("utf-8")
os.makedirs(os.path.dirname(p), exist_ok=True)
bak = ""
if os.path.isfile(p):
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    bak = f"{{p}}.bak-{{ts}}-{{os.getpid()}}"
    shutil.copy2(p, bak)
new_bytes = base64.b64decode("{new_b64}")
fd, tmp_p = tempfile.mkstemp(dir=os.path.dirname(p), prefix=".tmp_skill_")
try:
    with os.fdopen(fd, "wb") as f:
        f.write(new_bytes)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_p, p)
except Exception:
    if os.path.exists(tmp_p):
        os.remove(tmp_p)
    raise
print(json.dumps({{"backup": bak, "path": p, "bytes": len(new_bytes)}}, ensure_ascii=False))
"""
    res = json.loads(run_remote_python(args.ssh_host, args.ssh_key, write_script))
    bak_msg = f"已备份至 {res['backup']}，" if res.get("backup") else "新建文件，"
    print(f"[APPLIED] {bak_msg}写入 {res['path']}（{res['bytes']} 字节）。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """构建命令行解析器。"""
    parser = argparse.ArgumentParser(description="远端 Agent 记忆与技能受控反哺工具")
    parser.add_argument(
        "--ssh-host",
        default=os.environ.get("REMOTE_AGENT_SSH_HOST", ""),
        help="SSH 目标（或设置 REMOTE_AGENT_SSH_HOST）",
    )
    parser.add_argument(
        "--ssh-key",
        default=os.environ.get("REMOTE_AGENT_SSH_KEY", ""),
        help="SSH 私钥路径（或设置 REMOTE_AGENT_SSH_KEY）",
    )
    parser.add_argument(
        "--memory-path",
        default=os.environ.get("REMOTE_MEMORY_PATH", "/opt/agent/data/memories/MEMORY.md"),
        help="远端 MEMORY.md 路径",
    )
    parser.add_argument(
        "--skills-dir",
        default=os.environ.get("REMOTE_SKILLS_DIR", "/opt/agent/data/skills"),
        help="远端 skills 目录",
    )

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("show-memory", help="只读查看当前 MEMORY.md 大小与内容")
    sub.add_parser("list-skills", help="只读列出当前已安装的技能目录")

    p_append = sub.add_parser("append-memory", help="预览或确认追加规则到 MEMORY.md")
    p_append.add_argument("--entry-file", required=True, help="包含待追加条目的 UTF-8 文件")
    p_append.add_argument("--apply", action="store_true", help="请求执行远端写入")
    p_append.add_argument("--confirm", action="store_true", help="二次确认已获用户批准")

    p_skill = sub.add_parser("write-skill", help="预览或确认写入技能 SKILL.md")
    p_skill.add_argument("--skill-name", required=True, help="技能目录名")
    p_skill.add_argument("--content-file", required=True, help="技能内容 UTF-8 文件")
    p_skill.add_argument("--apply", action="store_true", help="请求执行远端写入")
    p_skill.add_argument("--confirm", action="store_true", help="二次确认已获用户批准")

    return parser


def main() -> int:
    """脚本主入口。"""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    args = build_parser().parse_args()
    if not args.ssh_host:
        print("[CONFIG_ERROR] 必须通过 --ssh-host 或 REMOTE_AGENT_SSH_HOST 指定目标主机。", file=sys.stderr)
        return 2

    handlers = {
        "show-memory": cmd_show_memory,
        "list-skills": cmd_list_skills,
        "append-memory": cmd_append_memory,
        "write-skill": cmd_write_skill,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
