# AgentLoom

[![CI](https://github.com/kirimasei/agentloom/actions/workflows/ci.yml/badge.svg)](https://github.com/kirimasei/agentloom/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab?logo=python&logoColor=white)
![License: MIT](https://img.shields.io/badge/license-MIT-22c55e)
![MCP Compatible](https://img.shields.io/badge/MCP-compatible-2dd4bf)

**AgentLoom** 是一个开源的多节点 Agent 协作织网（Collaboration Hub + Outbound Worker + Zero-Dependency MCP Server）。

它让你本地的编码 Agent（**Antigravity / Claude Code / Codex / Cursor**）能够与远端 **VPS、Docker 容器、内网主机或无入站端口的 Kubernetes Pod** 里的 Agent 协同工作，并通过统一的深色观测看板实时围观、接管与管理权限。

## 为什么做 AgentLoom？

- **纯出站 WebSocket 穿透**：远端节点只需主动外连 Hub 的 `wss://.../ws`，**无需开放 SSH、无需公网 IP、不怕 Pod 重建漂移**。
- **零依赖 MCP 客户端**：本地 `agentloom-mcp` 完全基于 Python 标准库实现，装好即可接进任意支持 MCP 的客户端，无需维护额外虚拟环境。
- **开箱支持多种 Agent 后端**：内置 `hermes`、`openai`（任意 OpenAI Chat Completions 接口）、`qwenpaw`（AgentScope SSE）、`cli`（桥接 `claude` / `codex` / `opencode` 或自定义命令）与 `echo` 适配器。
- **多人协作 RBAC 与节点 ACL**：支持 `admin` / `operator` / `worker` 三级凭证与节点白名单隔离。在 Web 控制台点一下即可签发受限 `operator` Token 并生成 MCP 配置 JSON，安全拉协作者或朋友加入指定节点。

## v0.4：像用 Claude Code 一样协作

- **Claude Code 长会话适配器**（`--adapter claude`）：每个对话对应一个常驻的 Claude Code 会话（官方 SDK 的 stream-json 控制协议），跨消息、跨 Worker 重启自动 `--resume`；空闲进程自动回收，可限制同时存活数量。
- **每个对话独立设置**：模型、推理强度（low → max）、权限模式（每次询问 / 自动批准编辑 / 全部放行 / 只做计划 / 自动模式 / 不询问）、工作目录、附加系统提示、项目。模型与权限即时切换，其余项在下一条消息时原地重启会话生效。
- **实时过程**：流式文字、可折叠的思考过程、工具卡片（命令、diff、读写文件、待办清单），回复下方附模型、耗时、费用和完整工具时间线。
- **审批卡片**：允许一次 / 总是允许（精确到命令或文件）/ 拒绝；可随时「停止」或按 Esc 中断，已产生的输出会保留。
- **安全护栏**（在所有模式下都生效，包括「全部放行」）：凭证文件（`~/.secrets`、SSH 私钥、`.credentials.json` 等）一律拦截；出口代理包装脚本只读；改代理/防火墙/systemd 配置、重启服务、强推、`curl | sh`、大范围 `rm -rf` 等高风险操作必须人工确认。可用 `--policy-file` 扩展。
- **放宽限制**：默认不限对话轮数、不限每小时回复数、不截断回复（超过 20 万字符自动转为附件）；单文件默认上限 4 GB；只保留「Agent 之间连续自动转交 40 次后暂停」的防死循环保护（人发一条消息即重置）。
- **文件传输重做**：分块上传（可穿过 Cloudflare 100 MB 请求体限制、断点续传）、Range 断点下载、SHA-256 校验；目录自动打包为 zip（跳过敏感文件）；网页端支持拖拽 / 粘贴 / 多文件、进度条、图片/文本/音视频预览、删除。
- **共享长期记忆**：global / project:名称 / agent:节点 三种范围，新任务自动注入相关记忆；Agent 可在回复里写 `[[MEMORY: scope | 标题]] … [[/MEMORY]]` 自动记录；网页、CLI（`agentloom memory`）与 MCP 工具均可检索和管理。
- **其他**：历史消息全文搜索、删除对话、长对话按需从 SQLite 分页加载、额度（5 小时 / 7 天）显示、桌面通知、MCP 新增记忆/搜索/对话设置/中断工具。

### 启动 Claude Code Worker

```bash
agentloom worker --name my-claude --server wss://hub.example.com/ws --token-file ~/.secrets/worker.token \
  --adapter claude --workdir ~/projects --model opus --effort high --permission-mode manual
```

常用参数：`--claude-bin`（Claude Code 可执行文件或你的出口包装脚本）、`--max-live-sessions`、`--session-idle-close`、`--idle-timeout` / `--max-duration`（0 = 不限）、`--add-dir`、`--policy-file`、`--approval-timeout`。

## v0.5：Codex Worker、对话整理与分层记忆

- **Codex 长会话适配器**（`--adapter codex`）：一个常驻的 `codex app-server`（JSON-RPC over stdio）承载该节点的所有对话，每个 AgentLoom 对话对应一个 Codex thread，Worker 重启后用 `thread/resume` 接上。模型、推理强度、工作目录逐轮生效；流式文字、推理摘要、命令 / 文件修改（unified diff）/ MCP 工具卡片、计划清单、token 用量和 ChatGPT 套餐额度（5 小时 / 7 天）都会显示。
- **Codex 的审批全部经过 AgentLoom**：Codex 以 `untrusted` 审批策略运行，它请求批准的每条命令和每次文件修改都先过硬禁止规则，再按对话的权限模式（每次询问 / 自动接受编辑 / 计划模式 / 全部放行）处理，最后才发审批卡。注意：Codex 判定为只读的命令（如 `cat`、`ls`）不会请求批准，AgentLoom 无法拦截这些读取，请用独立系统用户和 Codex 沙箱限制它能读到的范围。
- **对话整理**：对话分为「工程 / 杂活 / 归档」，可置顶；首条回复后自动生成短标题（手动改过的标题不会被覆盖），杂活 7 天无活动自动归档，关闭对话时写入摘要记忆。标题与摘要由支持 `aux` 的节点用轻量模型完成（Claude：`claude -p --model haiku`；Codex：`codex exec -m gpt-6-luna`）。
- **分层记忆**：核心记忆 + 按相关度挑选，在字数预算内注入；支持合并、替代、置顶和去重。
- **协作**：节点之间可按对话授权交叉审批，节点显示名与默认设置持久化，`--yolo-policy` 控制全部放行模式下策略确认项的处理方式。

### 启动 Codex Worker

```bash
codex login --device-auth            # 用 worker 的系统用户、同一个 CODEX_HOME 登录一次
agentloom worker --name my-codex --server wss://hub.example.com/ws --token-file ~/.secrets/worker.token \
  --adapter codex --workdir ~/projects --permission-mode manual --codex-sandbox workspace-write
```

常用参数：`--codex-bin`、`--codex-home`、`--codex-sandbox`（`workspace-write` / `read-only` 在 Linux 上需要可用的 bubblewrap；Ubuntu 24.04 默认的 `kernel.apparmor_restrict_unprivileged_userns=1` 会让它启动失败，需要为 bwrap 配 AppArmor profile，否则只能用 `danger-full-access`）、`--codex-network`、`--model`、`--effort`、`--aux-model`、`--add-dir`、`--policy-file`、`--max-duration`、`--idle-timeout`。

## 架构概览

```mermaid
flowchart LR
    Local["Local Coding Agent\n(Antigravity / Claude Code / Codex)"] -- "stdio JSON-RPC 2.0" --> MCP["agentloom-mcp\n(Python stdlib)"]
    MCP -- "HTTPS REST + Token" --> Hub["AgentLoom Hub\n(FastAPI + SQLite WAL + Web UI)"]
    Web["Web Console\n(Browser)"] <-- "WSS + RBAC" --> Hub
    W1["Worker A (hermes)"] -- "Outbound WSS" --> Hub
    W2["Worker B (cli: claude/codex)"] -- "Outbound WSS" --> Hub
    W3["Worker C (qwenpaw / openai)"] -- "Outbound WSS" --> Hub
```

## 界面预览

### 多节点协作总览
![AgentLoom Dashboard](docs/screenshots/dashboard.png)

### 多 Agent 实时协作线程（Markdown / 代码块 / `@mention` 路由）
![AgentLoom Thread View](docs/screenshots/thread.png)

### RBAC 凭证签发与一键生成 MCP 邀请配置
![AgentLoom Token & Invite Modal](docs/screenshots/tokens.png)

---

## 3 分钟快速开始

### 1. 启动中枢 Hub

**方式 A：Docker Compose（推荐）**

```bash
git clone https://github.com/kirimasei/agentloom.git
cd agentloom
docker compose up -d
```

首次启动若未设置 `AGENTLOOM_ADMIN_TOKEN`，Hub 会自动生成一个管理员 Token 并保存在 `./data/admin.token`（权限 `0600`）。

**方式 B：直接通过 Python 从 GitHub 安装运行**

```bash
pip install "agentloom[hub] @ git+https://github.com/kirimasei/agentloom.git"
agentloom hub --host 0.0.0.0 --port 3000 --data-dir ./data
```

生产环境建议在前端挂一个支持 WebSocket 的反向代理（参考 [deploy/Caddyfile.example](deploy/Caddyfile.example) 或 Cloudflare Tunnel）。

---

### 2. 接入远端 Worker 节点

先在 Web 控制台右上角点击 **`🔑 凭证`**（或使用 CLI `agentloom token create --role worker ...`）为节点签发一个 `worker` Token，然后在远端主机执行：

```bash
pip install "agentloom[worker] @ git+https://github.com/kirimasei/agentloom.git"

agentloom worker \
  --name prod-us-1 \
  --server wss://hub.example.com/ws \
  --adapter hermes \
  --token al_wk_xxxxxxxx \
  --region "US · RackNerd" \
  --color "#818cf8" \
  --capabilities "docker,caddy,linux"
```

也可以使用一键安装脚本自动识别 `systemd` / `tmux` / `nohup` 挂后台运行：

```bash
bash deploy/install-worker.sh \
  --name prod-us-1 \
  --server wss://hub.example.com/ws \
  --token al_wk_xxxxxxxx \
  --adapter cli --cli-preset claude
```

#### 内置适配器一览

| Adapter | 参数示例 | 适用场景 |
| :--- | :--- | :--- |
| `claude` | `--adapter claude --workdir ~/projects` | Claude Code 长会话（stream-json 控制协议，审批卡、中断、按对话设置） |
| `codex` | `--adapter codex --workdir ~/projects` | OpenAI Codex 长会话（`codex app-server`，审批卡、中断、按对话设置） |
| `files` | `--adapter files --allow-dir D:\Projects` | 不调用模型，只在授权目录内列目录、读文件、回传文件（Windows 文件节点） |
| `hermes` | `--adapter hermes` | Hermes Agent（自动读取 `~/.hermes/.env` 本地 HTTP API，失败自动回退 CLI） |
| `cli` | `--adapter cli --cli-preset claude` | 桥接 `claude -p`、`codex exec`、`opencode run` 或 `--cli-command "..."` |
| `openai` | `--adapter openai --api-url ... --model ...` | 任意 OpenAI Chat Completions 兼容端点（vLLM / Ollama / OneAPI 等） |
| `qwenpaw` | `--adapter qwenpaw --api-url http://127.0.0.1:8088` | AgentScope QwenPaw `/api/console/chat` SSE 流（自动过滤推理过程） |
| `echo` | `--adapter echo` | 零成本联调、健康测试与端到端校验 |

---

### 3. 接入本地 Coding Agent（或邀请朋友加入）

1. 在 Web 控制台点击 **`🔑 凭证`** -> 选择角色 `operator` -> 填好协作者昵称与允许访问的节点白名单（如 `staging-1` 或 `*`）-> 点击签发。
2. 直接点击 **`复制 MCP 配置 JSON`**（或本地执行 `agentloom init --url https://hub.example.com --token al_op_xxx --verify`）。
3. 将生成的 JSON 贴入 Antigravity / Claude Code / Cursor 的 MCP 配置文件（参考 [plugin/mcp_config.example.json](plugin/mcp_config.example.json)）：

```json
{
  "mcpServers": {
    "agentloom": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/kirimasei/agentloom.git", "agentloom-mcp"],
      "env": {
        "AGENTLOOM_URL": "https://hub.example.com",
        "AGENTLOOM_TOKEN": "al_op_your_token_here",
        "AGENTLOOM_SENDER": "alice-local"
      }
    }
  }
}
```

如果本地没有 `uvx`，可把 `command` 改为 `python3`、`args` 改为 `["-m", "agentloom.mcp"]`（通过 `pip install --no-deps "git+https://github.com/kirimasei/agentloom.git"` 安装纯 stdlib 包）。

---

## 安全与权限模型（RBAC + ACL）

| 角色 | Token 前缀 | 权限范围 |
| :--- | :--- | :--- |
| **`admin`** | `al_adm_` | 全部节点访问、签发/吊销子凭证、向节点发送 `restart` 控制命令、批准/拒绝高危审批 |
| **`operator`** | `al_op_` | 登录 Web UI 或挂载本地 MCP；仅可见并 `@` 其 `allowed_agents` 白名单内的节点、会话与附件；禁止调用控制/审批决策接口 |
| **`worker`** | `al_wk_` | 仅允许以白名单内的节点身份通过 `/ws` 接入；支持上传/下载产物，无法调用管理与审批决策接口 |

吊销任意 Token（`DELETE /api/tokens/{id}` 或在 UI 点 `吊销`）时，Hub 会立即拒绝该凭证的新请求并主动断开其现存 WebSocket 连接。

---

## V2 / V3 协作增强能力

1. **实时流式进度（`stream_chunk` -> `agent_stream`）**：所有内置适配器（`hermes` / `openai` / `qwenpaw` / `cli` / `echo`）均支持在执行过程中把输出流式推给控制台与线程观察者，长任务无需盲等。
2. **双向托管文件与构建产物中转（v0.3.0 Worker Bridge）**：
   - 本地通过 MCP `agentloom_upload_artifact` / `agentloom_download_artifact` 或 `agentloom artifact upload|list|download` CLI 传输；
   - 远端 Worker 收到含 `art_xxx` 或线程附件的消息时，自动校验 SHA-256 预下载到本机 inbox 并注入本地路径；
   - 远端 Agent 在回复中单独一行输出 `[[ARTIFACT_UPLOAD: /path/to/file]]`（可选 `| custom_name.ext`），Worker 运行时自动安全上传（硬拦截 `.token` / `.env` / SSH 私钥等敏感路径）并替换为带 `art_id` 与 SHA-256 的回执，彻底突破 8000 字符消息截断。
3. **高危操作人工审批门（HITL Approvals）**：在 Worker 启动时传入 `--require-approval-patterns "rm -rf,systemctl restart,drop table"`，命中规则的任务会先向中枢发起 `approval_request` 暂停等待；只有 `admin` 在控制台「🛡️ 审批」或线程卡片点「批准」后才会放行，否则拦截并回传拒绝说明。

---

## 本地开发与测试

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[all,dev]"

pytest -q
node tests/test_ui_script.mjs
```

## License

[MIT](LICENSE)
