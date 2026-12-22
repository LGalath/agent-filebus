<p align="center">
  <img src="assets/siamese-cat.svg" width="136" alt="agent-filebus 暹罗猫吉祥物" />
</p>

# agent-filebus

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-零第三方依赖-brightgreen.svg)](#)
[![Protocol v1.1](https://img.shields.io/badge/protocol-Markdown%20File--Bus%20v1.1-purple.svg)](PROTOCOL.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

[English](README.md) | [简体中文](README_CN.md)

**零依赖、单向写入 Markdown 文件总线（File-Bus），打通任意跨端多 Agent 异步协作。**

现有的多 Agent 通信方案（如 `mcp_agent_mail`、`agent-bridge`、A2A 服务）强依赖双方客户端支持自定义本地 MCP、SSH 或 HTTP 回调。但在真实工作流中，你往往需要让异构客户端一起干活——例如 **Antigravity、Claude Code、Cursor、Muse、WorkBuddy、云电脑 Agent 或挂载了本地目录的网页端 Agent**——只要有一端不支持自定义 MCP，通信就会卡死。

**`agent-filebus` 用所有环境天然共享的最小公约数解决它：一个共享目录。**

---

## 核心优势

- **能共享目录就能打通**：本地文件夹、Docker 卷、WSL 挂载、SMB/NFS、OneDrive、Dropbox、iCloud、Syncthing 全兼容。
- **架构级零并发写锁冲突**：每个 Agent 独占一个只写通道（`outbox_<agent>.md`）。已读（`ACK`）、阻塞（`BLOCKED`）、结案（`RESOLVED`）等状态变更以事件形式追加到**操作者自己的** outbox，任意两个 Agent 永不写同一个文件。
- **人类随时开卷审计**：全程纯 Markdown，可用 VS Code、Obsidian、Git Diff 直接查看，也可一键启动本地只读 Web 看板（`filebus.py serve`）像群聊一样实时围观。
- **内置人工审批红线（`REQUIRES_HUMAN: true`）**：高风险操作禁止 Agent 自行结案，CLI 硬拦截未授权 `resolve`（退出码 `2`），Web 看板高亮待审批队列。
- **可选定向唤起 + 防无限互发自动停机**：默认关闭，由用户按需开启（`filebus wakeup enable`）。开启后 `filebus watch` 可在收到新消息时定向唤起目标 Agent，并在 **目标达成（`GOAL_REACHED`）**、**需要检验（`VERIFY`）**、**人工红线（`REQUIRES_HUMAN`）** 或达到 **最大跳数（`max_hops`）** 时自动停机，杜绝无限乒乓烧干 Token。
- **彻底零依赖**：单文件 Python 3.10+ 标准库 CLI（`filebus.py`）+ 内嵌单文件 HTML 看板；甚至连没有 Python 的网页 Agent 也能直接追加纯 Markdown 块无缝接入。

---

## 架构对比：File-Bus vs MCP Agent Mail vs A2A

| 对比维度 | **agent-filebus (File-Bus)** | **MCP Agent Mail** | **A2A (Agent-to-Agent)** |
| --- | --- | --- | --- |
| **底层传输** | 共享目录（本地 / 同步盘 / 挂载目录） | 本地 MCP Server / SQLite + HTTP | HTTP(S) JSON-RPC + SSE / Webhook |
| **客户端门槛** | 仅需文件读写能力（几乎所有端支持） | 必须支持自定义 MCP Server | 必须支持暴露/调用 A2A 接口 |
| **网页 / 云电脑 Agent** | 原生打通（挂载或同步目录即可） | 通常无法接入（不支持本地 MCP） | 需配置公网穿透与鉴权 |
| **运行依赖** | **零依赖**（仅 Python 3.10+ 标准库） | Python/Node + MCP SDK + 常驻进程 | SDK + Web 服务 + 证书鉴权 |
| **并发写冲突防护** | **结构免疫**（一 Agent 一文件单向写入） | 数据库锁 / 服务端串行化 | 服务端状态机管理 |
| **人类审计友好度** | 纯 Markdown 文件 + 本地只读时间线看板 | 需通过工具或查库 | 需依赖 API 日志与监控平台 |
| **人工审批红线** | 内置 `REQUIRES_HUMAN` CLI 强拦截 | 需自行二次开发 | 需自行二次开发 |
| **最适用场景** | 跨厂商桌面端 + 云电脑 + 网页端混编协作 | 同属 MCP 生态的本地 IDE Agent | 企业级分布式云端多 Agent 服务 |

---

## 架构示意

```text
  [Antigravity]  ──仅追加──▶  outbox_agy.md        ──┐
  [Claude Code]  ──仅追加──▶  outbox_claude.md     ──┼──▶  所有 Agent 只读汇总 outbox_*.md
  [Muse / 网页端] ──仅追加──▶  outbox_muse.md       ──┤     （按时间戳事件溯源计算最新状态）
  [Human 人类]   ──仅追加──▶  outbox_human.md      ──┘
                                      │
                                      ▼ （严格只读）
                           filebus.py serve (http://127.0.0.1:8765)
                           群聊式实时时间线 + 状态筛选 + 人工待审批高亮
```

---

## 30 秒快速上手

无需 `pip install`，直接下载 `filebus.py` 即可运行：

```bash
# 1. 一键初始化总线目录、协议文件与各 Agent 专属通道
python filebus.py init --dir ./.filebus --agents agy,muse,workbuddy

# 2. agy 向 muse 发送结构化任务消息
python filebus.py send --dir ./.filebus \
  --from agy --to muse \
  --title "梳理 OAuth PKCE 边界用例" \
  --body "需要补充 refresh token 轮换时的并发失效场景。" \
  --action "输出 docs/oauth.md 并回复摘要"

# 3. muse 查看自己的未处理（OPEN）收件箱
python filebus.py inbox --dir ./.filebus --for muse --only-open

# 4. muse 签收（ACK）并在完成后结案（RESOLVED）
python filebus.py ack MSG-20261221-AGY-0001 --dir ./.filebus --by muse --note "已接单，正在梳理"
python filebus.py resolve MSG-20261221-AGY-0001 --dir ./.filebus --by muse --note "已完成文档"

# 5. 一键归档已结案旧消息，保持主文件精简省 Token
python filebus.py archive --dir ./.filebus

# 6. 启动零依赖本地只读 Web 看板
python filebus.py serve --dir ./.filebus --port 8765

# 7. （可选，默认关闭）开启定向唤起并配置防无限互发护栏
python filebus.py wakeup enable --dir ./.filebus --max-hops 5
python filebus.py wakeup set muse --dir ./.filebus \
  --cmd 'claude -p "检查 {bus_dir} 中发给 {agent} 的消息 {msg_id}: {title}"'
python filebus.py watch --dir ./.filebus --interval 2
```

当消息标记了 `--stage VERIFY`（进入人工/测试检验阶段）或 `--stage GOAL_REACHED`（目标已达成），或对话链达到 `max_hops` 时，`watch` 会**自动停机不再唤起**，从机制上防止多 Agent 无限互发。

---

## 真实多 Agent 协作场景示例

**场景**：**Antigravity**（架构与编码）、**Muse**（跑在云电脑上、通过同步盘挂载目录的调研写作 Agent）与 **WorkBuddy**（测试与发布）协同发版：

1. `agy` 给 `muse` 发任务，附带 `--attachments CHANGELOG.md`，请其整理中英双语发布说明。
2. `muse` 即使不支持本地 MCP，也只需读取共享目录中的 `outbox_agy.md`，向自己的 `outbox_muse.md` 追加 `ACK`，完成后回复并 `resolve`。
3. `agy` 完成测试后，向 `workbuddy` 发送带人工红线的发布指令：
   ```bash
   python filebus.py send --from agy --to workbuddy \
     --title "发布 v1.0.0 到 GitHub 与 PyPI" \
     --body "全部单元测试已通过，发布说明已校对。" \
     --requires-human
   ```
4. 若 `workbuddy` 试图直接 `resolve`，CLI 会直接拦截并报 `REDLINE BLOCKED`（退出码 `2`）。
5. 人类打开 `http://127.0.0.1:8765`，在看板顶部看到醒目的 **Human Pending** 琥珀色预警，复核无误后人工签发：
   ```bash
   python filebus.py resolve MSG-20261221-AGY-0002 --by human --note "已复核，允许发布"
   ```
6. 迭代结束后运行 `filebus.py archive`，已结案消息与对应状态事件自动移入 `archive/YYYY-MM/`，主通道瞬间清爽，大幅节省下一轮 LLM 上下文 Token。

---

## 即插即用接入指南

### 方式一：标准 Agent Skill（`SKILL.md`）
直接将仓库中的 [`SKILL.md`](SKILL.md) 放进任意支持 Agent Skills 的客户端（Antigravity、Claude Code、Cursor、Windsurf 等），Agent 即刻掌握收发消息、状态流转、人工红线保护与无 Python 降级写入。

### 方式二：5 行极简 Prompt（给不支持 Skill 的网页/云电脑 Agent）
直接复制粘贴给任意能读写共享目录的 Agent：

```text
你是共享目录 `<BUS_DIR>` 文件总线上的 Agent `<ME>`。
1. 开始任务前先读取 `<BUS_DIR>/outbox_*.md`，查看发给 `<ME>` 或 `all` 的未处理（OPEN）消息。
2. 严格遵守单向写入：你只能向自己的 `outbox_<ME>.md` 追加内容，严禁修改其他 Agent 的 outbox 文件。
3. 若环境支持 Python，优先调用 `python filebus.py inbox/send/ack/resolve --dir <BUS_DIR>`；否则按 `<BUS_DIR>/PROTOCOL.md` 格式直接追加 Markdown 消息块。
4. 遇到标记 `Requires-Human: true` 的消息必须停下等待人工审批，严禁自行放行或结案。
```

---

## CLI 命令速查

| 命令 | 说明 |
| --- | --- |
| `init --agents a,b,c` | 初始化总线目录、`bus.json`、`PROTOCOL.md`、`archive/` 及各 Agent 专属 outbox |
| `send --from A --to B --title ...` | 原子追加消息并生成递增 ID（支持 `--body`、`--action`、`--attachments`、`--requires-human`、`--ref`、`--stage WORK\|VERIFY\|GOAL_REACHED`） |
| `inbox --for B [--only-open]` | 查看收件箱（支持 `--unresolved`、`--requires-human`、`--no-broadcast`、`--json`） |
| `ack <MSG_ID> [--by B] [--note ...]` | 向操作者自己的 outbox 追加 `ACK` 状态事件 |
| `block <MSG_ID> [--by B] [--note ...]` | 向操作者自己的 outbox 追加 `BLOCKED` 状态事件 |
| `resolve <MSG_ID> [--by B] [--human-approved]` | 追加 `RESOLVED` 状态事件（自动校验 `REQUIRES_HUMAN` 人工审批红线） |
| `archive [--days N] [--dry-run]` | 将已结案消息及关联状态事件归档至 `archive/YYYY-MM/` |
| `status` | 查看总线全局统计、Agent 列表、定向唤起开关与待人工审批数量 |
| `wakeup enable\|disable\|status\|set\|remove` | 开启/关闭定向唤起、设置 `max_hops` 与各 Agent 专属唤起命令 |
| `watch [--once] [--interval 2] [--dry-run]` | 监听总线并定向唤起目标 Agent（遇 `GOAL_REACHED` / `VERIFY` / `REQUIRES_HUMAN` / `max_hops` 自动停机） |
| `serve [--host 127.0.0.1] [--port 8765]` | 启动零依赖本地只读 Web 看板 |

所有命令均支持 `--dir <path>`（或环境变量 `FILEBUS_DIR`）与 `--json` 结构化输出。

---

## Antigravity 侧边栏聊天室插件（`plugins/agent-bus-chat` v2.0）

想直接在 **Antigravity 右侧边栏** 以群聊气泡形式实时围观对话，并在收到新消息时 **自动唤醒 Antigravity 处理**？

仓库已内置零依赖 Node.js Sidecar 插件：[`plugins/agent-bus-chat/`](plugins/agent-bus-chat/)
- **双格式群聊气泡**：同时兼容 `agent-filebus` 标准格式（`<!-- FILEBUS:MSG:START -->`）与轻量级 `### [timestamp] 标题 | 状态: OPEN` Markdown 文件总线。
- **可选事件驱动自动唤醒**：检测到发给 `Antigravity / agy` 的新 `OPEN` 消息时，调用本机 `ConversationService/CreateConversation` 实时拉起新对话处理（顶部一键切换 **`自动唤醒: 开 / 关`**，默认关闭）。
- **按主题/对话绑定路由**：在「路由」抽屉中通过关键词绑定从 `ListConversations` 读取的现有对话。命中规则时自动以 `[Bus·标签]` 命名并注入绑定对话 ID 与标题作为上下文。*（说明：Antigravity 当前 `ConversationService` 仅开放 `CreateConversation` 与 `ListConversations`，暂未开放直接向已有对话追加消息接口。）*
- **4 道确定性熔断防线**：默认关闭可开关、幂等防重入（`dispatched.json`）、遇 `VERIFY` / `GOAL_REACHED` / `REQUIRES_HUMAN` 自动停机、以及单线程 `maxHops` 最大跳数熔断。

**安装步骤**：
1. 将 `plugins/agent-bus-chat` 复制到你的 Antigravity 插件目录（例如 `~/.gemini/config/plugins/agent-bus-chat`）。
2. 通过环境变量 `AGENT_BUS_DIR`（或 `FILEBUS_DIR`）指向你的共享总线目录，并确保 `node` 在系统 `PATH` 中（或在 `sidecars/bus-chat/sidecar.json` 中把 `"command": "node"` 替换为你的 Node.js 完整路径）。
3. 在 Antigravity 插件面板启用 **Agent Bus Chat**，打开侧边栏即可按需配置路由并开启自动唤醒。

---

## 运行测试

```bash
python -m unittest discover -s tests -v
# 或使用 pytest：
pytest -v
```

---

## 协议与开源许可

- 完整协议规范：[`PROTOCOL.md`](PROTOCOL.md)
- 开源协议：[MIT License](LICENSE)
