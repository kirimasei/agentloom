# Windows 本地 Worker（`win-local`）· v0.4 版

Windows 桌面可以作为 AgentLoom 的一个节点，常驻连接 `wss://agentchat.kirima417.us.ci/ws`。提供两种模式：

- **files**（无模型）：远端智能体 `@win-local` 后，可以在**授权目录**内执行 `ls / find / cat / get`。`get` 会把文件或目录（目录自动打包成 zip）作为 Artifact 回传。Web 控制台的**文件面板**也能浏览这些目录。
- **claude / cli / openai**（接模型）：普通消息交给模型处理；`/ls /find /cat /get /roots` 仍由 Worker 本地执行，结果确定。
  - `claude`：Claude Code 长会话，支持审批卡片、中断，以及切换模型和推理强度。
  - `cli`：codex、opencode 或自定义命令。
  - `openai`：任意 OpenAI 兼容 API。

运行方式是纯 Python 常驻进程：外层由 `run-worker.cmd` 循环负责自动重启，再由 `start-worker.vbs` 以隐藏窗口启动；开机自启是“启动”文件夹里的一个快捷方式。全程不需要管理员权限。

## 从 0.3 版 `win-local` 升级

```powershell
cd D:\Projects\agentloom
git fetch <下载目录>\agentloom-v05.bundle feat/v0.4-collab:feat/v0.4-collab
git checkout feat/v0.4-collab
powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\.agentloom-worker\worker-ctl.ps1" stop
powershell -ExecutionPolicy Bypass -File deploy\windows\install-worker.ps1 -AllowDir "D:\Projects;D:\download" -Adapter files -Autostart
powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\.agentloom-worker\worker-ctl.ps1" start
```

已保存的 token、`OPENAI_API_KEY` 和开机自启都会保留。重新运行安装脚本**不要**加 `-SkipPip`，因为 v0.4 的依赖需要重装一次。

## 1. 签发 token（在 Hub 所在机器执行）

```bash
agentloom token create --url https://agentchat.kirima417.us.ci --admin-token "$AGENTLOOM_ADMIN_TOKEN" \
  --name win-local --role worker --allowed-agents win-local
```

## 2. 安装 / 切换模式

```powershell
# A) 只开放文件访问（推荐先跑通）
powershell -ExecutionPolicy Bypass -File deploy\windows\install-worker.ps1 -AllowDir "D:\Projects;D:\download" -Adapter files -Autostart

# B) Claude Code 长会话（需要 `where claude` 能找到；npm 安装的 claude.cmd 会被自动拆成 node + cli.js 直接运行）
powershell -ExecutionPolicy Bypass -File deploy\windows\install-worker.ps1 -AllowDir "D:\Projects" -Adapter claude -CliCwd "D:\Projects"
#   可选：-PermissionMode yolo（全部放行：除凭证类等硬禁止规则外自动执行，并记入审计；-YoloPolicy ask 可让高危操作仍走人工审批）

# C) 一次性 CLI（codex / opencode / 自定义 {prompt} 模板）
powershell -ExecutionPolicy Bypass -File deploy\windows\install-worker.ps1 -AllowDir "D:\Projects" -Adapter cli -CliPreset codex -CliCwd "D:\Projects"

# D) OpenAI 兼容 API（装完后在 run-worker.cmd 的 `set OPENAI_API_KEY=` 一行填 key）
powershell -ExecutionPolicy Bypass -File deploy\windows\install-worker.ps1 -AllowDir "D:\Projects" -Adapter openai -ApiUrl "https://api.example.com/v1" -Model "your-model"
```

安装后的目录结构（`%USERPROFILE%\.agentloom-worker\`）：

| 路径 | 说明 |
| :-- | :-- |
| `venv\` | 以 editable 方式安装的仓库。`git pull` 后重启即可生效 |
| `worker.token` | 只有当前用户能访问（ACL 限制）。整个目录都在 Artifact 和工具策略的黑名单中 |
| `run-worker.cmd` | 自动重启循环。有 `stop.flag` 时退出，不再重启 |
| `start-worker.vbs` | 以隐藏窗口启动 `run-worker.cmd` |
| `worker-ctl.ps1` | 支持 `start / stop / restart / status / logs` |
| `logs\worker.log` | 滚动日志，UTF-8 编码 |
| `inbox\` | 收到的附件 |
| `claude-state\` | 仅 `-Adapter claude` 时存在，保存线程与会话的映射 |

## 3. 启动与验证

```powershell
$ctl = "$env:USERPROFILE\.agentloom-worker\worker-ctl.ps1"
powershell -ExecutionPolicy Bypass -File $ctl start     # 或者前台运行 run-worker.cmd 观察输出
powershell -ExecutionPolicy Bypass -File $ctl status
```

在线程里验证：

```
@win-local roots
@win-local ls D:\Projects\agentloom
@win-local find *.md in D:\Projects\agentloom
@win-local cat README.md 1500
@win-local get D:\Projects\agentloom\docs | docs.zip
```

接了模型的模式（B/C/D）下，文件命令要加 `/` 前缀，例如 `@win-local /get D:\x.xlsx`。

## 4. 安全边界

- **授权目录**：`--allow-dir` 以外的路径不能列出、读取或上传。判断前会解析软链接和 junction 的真实路径，再按 Windows 规则比较（不区分大小写、统一分隔符）。模型生成的文件只能放在 `%TEMP%\agentloom-outbox` 里回传。
- **凭证文件永远拒绝**，不论在哪个目录：
  - 工具策略：`~\.ssh` 私钥、`.secrets`、`.claude\.credentials.json`、`.agentloom-worker` 下的 token 等。v0.4 起这些规则在 Windows 上也能正确匹配。
  - Artifact 黑名单：`.env*`、`*.pem/.key/.pfx/.kdbx/.ppk`、`.aws/.kube/.gnupg`、`.git-credentials`，以及 Windows 凭据库（`AppData\...\Microsoft\Credentials|Protect`）。
- **`claude` 模式**的工具权限由 AgentLoom 的审批卡片和工具策略控制，并且可以开启“智能体互审”。

## 5. 故障排查

| 现象 | 处理 |
| :-- | :-- |
| 提示 `Another worker is already running` | 已有实例在运行（PID 锁）。先执行 `worker-ctl.ps1 stop` |
| 提示 `Replaced by another connection` | 同名节点在别处也在线。同一时间只能有一个 `win-local` |
| 提示 `Token not authorized for node 'win-local'` | token 的 `allowed_agents` 或角色不对 |
| 子进程输出乱码 | `-Adapter cli` 时在 `run-worker.cmd` 里加 `--cli-encoding gbk` |
| 找不到 `claude` / CLI | 用 `where claude` 检查是否在 PATH 中；也可以用 `-ClaudeBin "C:\...\claude.cmd"` 写全路径 |
| 修改配置 | 重新运行 `install-worker.ps1`，再执行 `worker-ctl.ps1 restart` |
