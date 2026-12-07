# local-multi-agent-guard

轻量级、本地优先（Local-First）的多智能体受控协同与熔断编排工具集（纯 Python 标准库实现，零第三方依赖）。

用于低成本串联**本地 CLI 编程 Agent**（如 Codex CLI / Antigravity CLI）与**内网私有 OpenAI 兼容 Agent**，提供代码级四道防失控熔断、SQLite 原子审计台账，以及“人工确认 + 自动备份”的长期记忆精炼反哺机制。

---

## 架构概览

```mermaid
flowchart LR
    Orchestrator["主控调度端 / Skill"] --> Guard["guard.py 四道硬熔断 + SQLite WAL 台账"]
    Guard --> Codex["src/call_codex.py (只读 CLI 评审)"]
    Guard --> Agy["src/call_agy.py (只读 CLI 评审)"]
    Guard --> Remote["src/call_remote_agent.py (SSH + 内网 API)"]
    Orchestrator -. "人工确认后 --apply --confirm" .-> Evolve["src/evolve_memory.py (自动 .bak 备份写记忆)"]
```

---

## 核心特性（四道硬熔断）

1. **物理防递归锁（`TRI_AGENT_HOP`）**：子进程自动注入递增跳数；检测到嵌套互调（`A -> B -> A`）直接返回退出码 `41`，且无法通过 `--force` 绕过。
2. **输入长度上限**：单次默认限制 `12000` 字符（退出码 `43`），防止大日志整段灌入造成额度浪费。
3. **SQLite 原子配额闸门 + Fail-Closed**：采用 `BEGIN IMMEDIATE` 事务统计小时/日调用次数（默认 `5 / 15` 次，超限返回 `42`）；数据库损坏或被截断为 `0` 字节时直接拒绝放行（退出码 `44`）。
4. **硬超时与生命周期记账**：默认 `180` 秒强杀超时进程（退出码 `124`），并严格区分实测 Token（`measured`）、订阅估算（`subscription_est`）与未上报（`api_unreported`）分口径汇总。

---

## 快速开始

### 1. 环境准备
- Python 3.10+（无需 `pip install` 任何第三方包）
- 按需复制环境变量模板：
  ```bash
  cp .env.example .env
  ```
- 若使用本地 CLI（`call_codex.py` / `call_agy.py`），请确保对应官方 CLI 已安装并完成个人账号授权。

### 2. 运行单元测试
```bash
python -m unittest discover -s tests -v
```

### 3. 查看分口径审计汇总
```bash
python src/guard.py summary --days 1
python src/guard.py summary --days 7 --json
```
示例输出结构见 [`examples/sample_summary.json`](./examples/sample_summary.json)。

### 4. 远端私有 Agent 与受控记忆反哺（可选）
```bash
# 只读调用远端容器内 API（依赖 SSH 免密与 .env 中的配置）
python src/call_remote_agent.py --prompt "请评审以下方案边界风险..."

# 仅预览 Diff（默认 dry-run，不写远端）
python src/evolve_memory.py append-memory --entry-file rule.txt

# 经人工确认后正式写入（自动在远端生成 .bak-YYYYMMDD-HHMMSS 备份）
python src/evolve_memory.py append-memory --entry-file rule.txt --apply --confirm
```

---

## 合规与安全声明

- **不捆绑任何第三方二进制**：本仓库仅提供编排与封装脚本，请自行通过官方渠道安装所需 CLI。
- **默认只读与最小权限**：所有评审脚本默认只读沙箱或只读系统提示；写记忆必须人工显式传入 `--apply --confirm`。
- **网页端合规边界**：对于无官方 API 的网页版 AI（见 [`examples/skill_orchestrator.md`](./examples/skill_orchestrator.md)），本仓库不内置自动化网页抓取脚本，默认采用人工复制回填模式，请遵守各平台服务条款。
- **定位说明**：本项目为个人研究与工程实践工具，不提供生产级 SLA 担保。此外，180 秒超时仅强杀本地子进程或 SSH 连接，若远端服务端未实现请求取消，已发出的单次请求仍可能按远端规则计费。

## License

[MIT](./LICENSE)
