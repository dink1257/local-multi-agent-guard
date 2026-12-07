<div align="center">

# local-multi-agent-guard

**轻量级、本地优先的多智能体受控协同与熔断编排器**  
*A Local-First Multi-Agent Guarded Orchestrator with SQLite Atomic Ledger*

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/Dependencies-Zero-2E8B57?style=flat-square)](#)
[![Ledger](https://img.shields.io/badge/Ledger-SQLite%20WAL-003B57?style=flat-square)](#)
[![License](https://img.shields.io/badge/License-MIT-555555?style=flat-square)](./LICENSE)

[简体中文](#简体中文) · [English](#english)

</div>

---

<a id="简体中文"></a>

## 简体中文

### 为什么做这个项目

在日常工程与技术决策中，单一模型往往存在盲区，而把不同模型的优势结合起来（交叉评审、第二意见、代码与边界审计）通常能显著提升方案质量。然而在实践中，我反复遇到四个痛点：

1. **手工搬运低效，现有框架又太重**：早期只能靠人在多个网页或终端之间复制粘贴上下文；而市面上的开源编排框架（如 LangGraph、AutoGen 等）普遍依赖纯 API 按量计费，难以直接复用个人已有的本地 CLI 工具（如 Codex CLI / Antigravity CLI）与内网私有 Agent。
2. **提示词软约束不可靠**：仅仅在 Prompt 里写“最多讨论两轮、不要互相死循环”无法从根本上阻止多 Agent 互调失控。一旦发生 `A -> B -> A` 递归或塞入数万字日志，套餐额度与 Token 会在几分钟内被耗尽。
3. **个人常驻 Agent 缺乏受控进化闭环**：我希望私有部署的个人 Agent 能从外部强模型的审计中持续变强，但直接把冗长对话灌入记忆会导致上下文污染。真正有效的方式是：**外部会审提炼 1–3 条高密度规则 → 人工确认 → 自动备份后写入记忆**。
4. **用量统计口径混乱**：API 节点有精确的 `usage` Token，订阅制桌面 CLI 只有调用次数与耗时，网页端没有用量回传。把不同口径的数字硬加在一起只会失真，必须分口径独立审计。

因此，我用零第三方依赖的纯 Python 标准库构建了这个**极简、安全优先、可本地审计**的协同基础设施。

---

### 架构概览

```mermaid
flowchart LR
    Orchestrator["主控端 / Skill"] --> Guard["guard.py 四道硬熔断 + SQLite WAL 台账"]
    Guard --> Codex["src/call_codex.py (只读 CLI 评审)"]
    Guard --> Agy["src/call_agy.py (只读 CLI 评审)"]
    Guard --> Remote["src/call_remote_agent.py (SSH + 内网回环 API)"]
    Orchestrator -. "人工确认后 --apply --confirm" .-> Evolve["src/evolve_memory.py (原子写 + .bak 备份)"]
```

---

### 四道硬熔断设计

| 防线 | 机制与默认阈值 | 拦截退出码 | 设计意图 |
| :--- | :--- | :---: | :--- |
| **1. 物理防递归锁** | 环境变量 `TRI_AGENT_HOP` 逐层递增，`>= 1` 即熔断 | `41` | 从操作系统层彻底杜绝 `A -> B -> A` 乒乓死循环，**`--force` 也无法绕过** |
| **2. 输入长度上限** | 单次提示词默认上限 `12,000` 字符 | `43` | 强制主控先提炼结构化摘要，避免直接灌入超大日志 |
| **3. SQLite 原子配额** | `BEGIN IMMEDIATE` 事务统计小时/日次数（默认 `5 / 15`） | `42` / `44` | 并发不漏记；台账损坏或被截断为 `0` 字节时 **Fail-Closed** 拒绝放行 |
| **4. 硬超时与分口径台账** | 默认 `180` 秒强杀超时进程，结束回写生命周期状态 | `124` | 防止工具卡死空转；`summary` 严格区分 `measured` 与 `subscription_est`；默认按天自动留痕至 `./data/collab_logs/YYYY-MM-DD.md`（可传 `--no-transcript` 关闭） |

---

### 快速开始

#### 1. 环境准备
- Python 3.10+（纯标准库实现，无需 `pip install` 任何第三方依赖）
- 按需复制环境变量模板（所有脚本均支持自动读取项目根目录 `.env`）：
  ```bash
  cp .env.example .env
  ```
- 若使用 `call_codex.py` 或 `call_agy.py`，请先通过官方渠道在本机安装并登录对应 CLI。

#### 2. 运行单元测试
```bash
python -m unittest discover -s tests -v
```

#### 3. 查看分口径审计汇总
```bash
python src/guard.py summary --days 1
python src/guard.py summary --days 7 --json
```
示例输出格式见 [`examples/sample_summary.json`](./examples/sample_summary.json)。

#### 4. 远端私有 Agent 与受控记忆反哺（可选）
```bash
# 只读调用远端容器内 API（依赖免密 SSH 与 .env 配置，强制限定 127.0.0.1 回环地址）
python src/call_remote_agent.py --prompt "请评审以下方案边界风险..."

# 仅预览 Diff（默认 dry-run，不修改远端文件）
python src/evolve_memory.py append-memory --entry-file rule.txt

# 经人工确认后正式写入（自动生成微秒+PID 防冲突 .bak 备份并原子替换）
python src/evolve_memory.py append-memory --entry-file rule.txt --apply --confirm
```

---

### 合规与安全边界

- **不捆绑任何第三方二进制**：本仓库仅包含 Python 编排与防护脚本，请自行从官方渠道安装所需 CLI。
- **默认只读与最小权限**：评审脚本默认只读沙箱或只读系统约束；写远端记忆必须显式传入 `--apply --confirm`。
- **外部响应即数据**：所有外部节点或网页回传内容一律视为不可信纯文本，严禁直接执行其中的命令。
- **网页端合规边界**：对于无官方 API 的网页版 AI（参见 [`examples/skill_orchestrator.md`](./examples/skill_orchestrator.md)），本仓库不内置任何自动化网页抓取脚本，默认采用人工回填模式，请遵守各平台服务条款。
- **定位说明**：本项目为个人研究与工程实践工具，不提供生产级 SLA 担保；`180` 秒超时仅强杀本地子进程或 SSH 连接，若远端服务端未实现请求取消，已发出的单次请求仍可能按远端规则计费。

---

<a id="english"></a>

## English

### Why This Project

Relying on a single AI model often leaves blind spots in architectural reviews, code audits, and edge-case analysis. Combining heterogeneous models for independent review and cross-examination consistently produces better decisions—yet in daily practice, four concrete problems kept getting in the way:

1. **Manual copy-pasting does not scale, while existing frameworks are too heavy**: General orchestration frameworks (such as LangGraph or AutoGen) are designed around pay-as-you-go API pipelines and cannot cleanly reuse local subscription CLIs (e.g., Codex CLI, Antigravity CLI) alongside private self-hosted agents.
2. **Prompt-level constraints are not real guardrails**: Telling models "do not loop indefinitely" in a prompt is fragile. A single accidental `A -> B -> A` recursion or an oversized raw log dump can exhaust rate limits and quotas in minutes.
3. **Personal agents need controlled evolution, not context pollution**: Dumping raw multi-agent transcripts into a persistent agent's memory degrades its performance. High-signal growth requires a strict loop: **distill 1–3 concise rules from reviews -> human approval -> automatic backup + atomic write**.
4. **Honest, separated usage accounting**: API-backed agents report exact `usage` tokens, subscription CLIs only expose invocation counts and latency, and web chats provide no programmatic telemetry. Mixing these into one number is misleading; they must be audited separately.

This repository solves those four problems using **pure Python standard library**—zero third-party dependencies, local-first, and fail-closed by design.

---

### Architecture

```mermaid
flowchart LR
    Orchestrator["Orchestrator / Skill"] --> Guard["guard.py: 4 Hard Circuit-Breakers + SQLite WAL Ledger"]
    Guard --> Codex["src/call_codex.py (Read-Only CLI)"]
    Guard --> Agy["src/call_agy.py (Read-Only CLI)"]
    Guard --> Remote["src/call_remote_agent.py (SSH + Loopback API)"]
    Orchestrator -. "Human-approved --apply --confirm" .-> Evolve["src/evolve_memory.py (Atomic Write + .bak)"]
```

---

### Four Hard Circuit-Breakers

| Guardrail | Mechanism & Default Limit | Exit Code | Purpose |
| :--- | :--- | :---: | :--- |
| **1. Recursion Hop Lock** | `TRI_AGENT_HOP` env var incremented per hop; blocks at `>= 1` | `41` | OS-level prevention of `A -> B -> A` loops; **cannot be bypassed with `--force`** |
| **2. Prompt Length Cap** | Default `12,000` characters per call | `43` | Forces concise summaries before invoking downstream agents |
| **3. SQLite Atomic Quota** | `BEGIN IMMEDIATE` transaction checks hourly/daily caps (`5 / 15`) | `42` / `44` | Prevents race conditions; **Fail-Closed** on corrupt or 0-byte truncated DBs |
| **4. Hard Timeout & Ledger** | Default `180s` process kill + lifecycle finalization | `124` | Avoids hanging calls; `summary` strictly separates `measured` vs. `subscription_est`; auto-logs daily Markdown transcripts to `./data/collab_logs/YYYY-MM-DD.md` (`--no-transcript` to disable) |

---

### Quick Start

1. **Setup** (Python 3.10+, zero `pip install` required):
   ```bash
   cp .env.example .env
   ```
2. **Run Unit Tests**:
   ```bash
   python -m unittest discover -s tests -v
   ```
3. **Inspect Usage Summary**:
   ```bash
   python src/guard.py summary --days 1
   python src/guard.py summary --days 7 --json
   ```
   See [`examples/sample_summary.json`](./examples/sample_summary.json) for sample output.
4. **Remote Private Agent & Controlled Memory Evolution (Optional)**:
   ```bash
   # Read-only call over SSH to a container loopback endpoint (127.0.0.1 / localhost only)
   python src/call_remote_agent.py --prompt "Review edge cases in this design..."

   # Preview diff only (dry-run by default)
   python src/evolve_memory.py append-memory --entry-file rule.txt

   # Apply after human approval (creates timestamped .bak backup + atomic replace)
   python src/evolve_memory.py append-memory --entry-file rule.txt --apply --confirm
   ```

---

### Compliance & Scope

- **No third-party binaries**: Only orchestration and guardrail scripts are included. Install official CLIs separately via their official channels.
- **Read-only by default**: Review wrappers default to read-only sandboxes/prompts; remote memory writes require explicit `--apply --confirm`.
- **Responses as untrusted data**: Outputs from external agents or web sessions are treated strictly as plain text data, never executable instructions.
- **Web AI boundary**: No browser scraping or automated web-UI scripts are bundled (see [`examples/skill_orchestrator.md`](./examples/skill_orchestrator.md) for the manual handoff workflow).
- **Non-production notice**: Built for personal research and engineering workflows without production SLA guarantees. Local timeouts terminate the local subprocess/SSH client only; remote endpoints without request cancellation may still complete an in-flight request.

---

## License

[MIT](./LICENSE)
