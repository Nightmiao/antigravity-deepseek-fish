# 🐱×🐟 Antigravity DeepSeek-Fish MCP

> **「猫猫当 PM，大肥鱼当外包」** —— 让 Google Antigravity 退居产品经理、架构师与质量监工，通过本地异步 MCP 胶水服务自动调度 **DeepSeek V4.1 Flash（经 OpenCode）** 完成**任意编程语言与混合技术栈**项目的编码施工、本地验货与独立只读审计。

**制作人 / Co-Creators**：[Nightmiao](https://github.com/Nightmiao) & **Gemini Neon**

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0%20%7C%20MIT%20%2B%20NO%20CLAUDE-red.svg)](LICENSE)

---

## 为什么做这套方案？

直接让主力模型一手包办需求讨论、代码编写与反复修编译错误，往往既烧额度又容易在长上下文里迷失方向。这套方案把研发流程清晰拆成三层角色，且**与具体编程语言彻底解耦**（支持 Rust、C#/.NET、TypeScript/Node、Python、Go、Java 以及前后端混合栈）：

```mermaid
flowchart LR
    U["甲方老板<br/>(提需求 / 验收 / 拍板回滚)"] <-->|人话沟通| PM["猫猫 / Antigravity<br/>(PM + 架构师 + 质量监工)"]
    PM -->|1. 写 SPEC.md & 打 Git 基线| Repo[("任意语言本地仓库<br/>(可选 .fish.json)")]
    PM -->|2. fish_implement<br/>异步派单 + 选 effort| MCP["deepseek-fish<br/>本地 MCP 胶水服务"]
    PM -->|3. fish_status<br/>长轮询等结果| MCP
    MCP -->|opencode run --variant| Dev["大肥鱼 (施工进程)<br/>DeepSeek V4.1 Flash"]
    Dev -->|改代码 + 跑项目验货命令| Repo
    PM -->|4. fish_verify<br/>零模型成本本地验货| MCP
    PM -->|5. fish_audit<br/>干净上下文只读审计| MCP
    MCP -->|新进程只读审查 diff| Audit["大肥鱼 (独立审计进程)<br/>DeepSeek V4.1 Flash"]
    Audit -.->|需返工 → 打回重修| PM
```

### 核心特性

- **语言无关 & 混合技术栈原生支持**：彻底移除对 Rust/Cargo 的硬编码。验货命令按 **三级优先级** 自动解析：
  1. PM 调用时显式传入 `verify_commands`（如 `["dotnet test", "npx tsc --noEmit", "npm test"]`）
  2. 项目根目录可选配置 `.fish.json`（或 `.agents/fish.json`），一次配置好验货命令和项目专属规范，施工/验货/审计全部自动继承
  3. 自动识别技术栈（Rust / .NET·C# / Go / Node·TypeScript / Python / Java·Maven·Gradle，支持混合识别）
- **彻底的职责隔离**：借助 [`rules/pm-mode.md`](rules/pm-mode.md) 铁律，Antigravity 只碰 `SPEC.md`、`.fish.json`、Git 存档和验收，不直接改业务代码；支持甲方随时一句「推翻重来」用 Git 干净回滚。
- **真正的异步长任务（突破 3 分钟 MCP 超时限制）**：Antigravity 单次 MCP 工具调用上限约 180 秒，深度思考任务很容易被掐断。本服务采用 **「立即派单返回 `job_id` + 服务端长轮询 `fish_status`（单次最多等待 120s）」** 模式，大肥鱼默认可安心思考施工长达 30 分钟，且等待在服务端完成、不空转浪费 token；跑偏时还能用 `fish_cancel` 立刻强杀整棵进程树。
- **PM 自主动态调档（`low` / `high` / `max`）**：通过 OpenCode 的 `--variant` 将 `effort` 开放给 Antigravity，小修小补用 `low`、常规开发用 `high`、复杂模块/并发/疑难返工/核心审计自动切 `max`，兼顾速度、成本与质量。
- **本地零成本验货 + 独立只读审计**：施工完成后先跑本地 `fish_verify`（不耗模型额度），再新开完全干净的上下文执行 `fish_audit` 独立挑刺，发现问题自动打回返工，直到双绿灯。
- **Windows / macOS / Linux 实战排雷开箱即用**：已内置修复 `stdin=DEVNULL` 防管道死锁、`shutil.which` 路径预解析、任务临时文件避开 `.cmd` 转义、`taskkill /T /F` 与进程组清理、清理 ANSI 控制符、锁定 `mcp<2`。

---

## 仓库结构

```text
antigravity-deepseek-fish/
├── fish_server.py           # 核心异步 MCP 胶水服务（语言无关，5 个工具）
├── requirements.txt         # Python 依赖（锁定 mcp<2）
├── mcp_config.example.json  # Antigravity MCP 配置示例
├── fish.example.json        # 目标项目可选配置文件示例（适合混合栈/自定义验货）
├── rules/
│   └── pm-mode.md           # 放入目标项目 .agents/rules/ 的 PM 铁律模板
├── LICENSE                  # MIT + NO CLAUDE License (MITNC-1.0)
└── README.md                # 本使用文档
```

---

## MCP 工具一览

| 工具名 | 模式 | 说明 |
| --- | --- | --- |
| `fish_implement(repo_path, task, effort="high", verify_commands=None, timeout_sec=1800)` | 异步 | 派单给 DeepSeek Flash 在目标仓库施工并跑通验货命令，立即返回 `job_id` |
| `fish_audit(repo_path, spec_summary, effort="high", timeout_sec=900)` | 异步 | 新开干净进程，只读审查 `git diff` 与源码并给出 `【通过】/【需返工】` 结论 |
| `fish_status(job_id="", wait_sec=120)` | 长轮询 | 在服务端等待任务完成（上限 150s），完成即返完整结果，否则返回近期输出继续等待；留空列出所有任务 |
| `fish_cancel(job_id)` | 同步 | 强制终止运行中的任务及全部子进程 |
| `fish_verify(repo_path, verify_commands=None)` | 同步 | 不耗模型额度，本地按序执行验货命令（优先级：参数 > `.fish.json` > 自动识别），全绿返回 PASS |

> **关于模型**：默认锁定 `deepseek/deepseek-flash`（DeepSeek V4.1 Flash，支持 `low` / `high` / `max` 三档思考强度）。如需切换其他 OpenCode 支持的模型，可在 MCP 配置的 `env` 中设置 `FISH_MODEL`，或在单个项目的 `.fish.json` 中指定 `"model"`。

---

## 多语言与混合栈配置（可选 `.fish.json`）

对于单一标准仓库（如根目录有 `Cargo.toml`、`*.sln/*.csproj`、`go.mod`、`package.json`、`pyproject.toml`、`pom.xml`），**零配置即可自动识别验货命令**。

如果你的项目是**前后端混合栈**（如 C#/.NET + TypeScript）、**Monorepo 子目录结构**，或有自定义冒烟测试/团队编码红线，只需在项目根目录（或 `.agents/fish.json`）放一个 `.fish.json`，参考 [`fish.example.json`](fish.example.json)：

```json
{
  "verify": [
    "dotnet test",
    "cd frontend && npx tsc --noEmit",
    "cd frontend && npm test"
  ],
  "rules": [
    "严格遵循本项目既有架构与命名规范，不要引入未经审批的第三方依赖",
    "生产路径严禁静默吞错或使用 any/强制断言逃避类型检查"
  ]
}
```

- `verify`：`fish_implement` 会要求大肥鱼完工前跑通这些命令，`fish_verify` 会按顺序本地二次验货。
- `rules`：自动追加进 `fish_implement` 的施工任务书和 `fish_audit` 的独立审计清单。

---

## 快速上手（保姆级 5 步部署）

以下以 **Windows PowerShell** 为例（脚本同样兼容 macOS / Linux，路径改为对应虚拟环境即可）。

### 前置环境准备

确保本机已安装并配置好以下工具：
1. **目标项目对应的编译/运行工具链**（如 Rust、.NET SDK、Node.js、Python、Go、JDK 等）
2. **Python 3.10+**（运行 MCP 服务本身）：`python --version`
3. **Git**：已配置 `git config --global user.name` 与 `user.email`
4. **OpenCode CLI + DeepSeek API Key**：
   ```powershell
   npm install -g opencode-ai
   opencode auth login   # 选择 deepseek 并填入 API Key
   opencode models deepseek   # 确认能看到 deepseek/deepseek-flash
   ```

### 第 1 步：克隆仓库并安装独立虚拟环境

推荐放到短路径目录（如 `C:\mcp-fish`）：

```powershell
git clone https://github.com/Nightmiao/antigravity-deepseek-fish.git C:\mcp-fish
cd C:\mcp-fish
python -m venv .venv
.\.venv\Scripts\pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
```

验证依赖：
```powershell
.\.venv\Scripts\python.exe -c "import mcp; print('OK')"
# 输出 OK 即成功
```

### 第 2 步：本地零成本自检（排雷）

找任意一个已有的代码仓库（如 `C:\your-project`），在 `C:\mcp-fish` 下运行：

```powershell
cd C:\mcp-fish
.\.venv\Scripts\python.exe -c "import asyncio, fish_server; print('opencode路径:', fish_server._find_opencode()); print(asyncio.run(fish_server.fish_verify(r'C:\your-project')))"
```

看到 `opencode` 真实路径（非 `None`）以及 `=== 本地验货结果：PASS ... ===`，说明本地环境畅通无阻。

### 第 3 步：接入 Antigravity

1. 打开 Antigravity，在 Agent 面板右上角点击 `...` → **MCP Servers** → **Manage MCP Servers** → **View raw config**，打开你的 `mcp_config.json`。
   > 💡 常见路径可能是 `%USERPROFILE%\.gemini\config\mcp_config.json` 或 `%USERPROFILE%\.gemini\antigravity\mcp_config.json`，**务必以软件里 View raw config 实际打开的那个为准**。
2. 参考 [`mcp_config.example.json`](mcp_config.example.json)，在 `"mcpServers"` 中追加 `deepseek-fish` 配置（Windows 路径保留双反斜杠 `\\`）：
   ```json
   {
     "mcpServers": {
       "deepseek-fish": {
         "command": "C:\\mcp-fish\\.venv\\Scripts\\python.exe",
         "args": [
           "C:\\mcp-fish\\fish_server.py"
         ]
       }
     }
   }
   ```
   *(macOS / Linux 将 `command` 改为 `/path/to/mcp-fish/.venv/bin/python` 即可)*
3. 保存后回到 **Manage MCP Servers** 点击 **Refresh**（或重启 Antigravity 窗口），确认 `deepseek-fish` 连接正常且 5 个工具均为启用状态。
   > ⚠️ **每次更新 `fish_server.py`（尤其是增删工具或参数）后，务必在 Manage MCP Servers 里点一次 Refresh 或重启窗口**，否则 Antigravity 仍会使用旧的工具参数缓存。

### 第 4 步：在目标项目中部署 PM 铁律

在任意语言的目标项目根目录执行：

```powershell
cd C:\your-project
Add-Content .gitignore "`n.fish_*_tmp.md"
New-Item -ItemType Directory -Force -Path .agents\rules
Copy-Item C:\mcp-fish\rules\pm-mode.md .agents\rules\pm-mode.md
# 如果是混合技术栈或自定义验货命令，可顺手复制一份 .fish.json 按需修改：
# Copy-Item C:\mcp-fish\fish.example.json .fish.json
git add -A
git commit -m "chore: initial baseline"
```

> ⚠️ **两个必看注意点**：
> 1. **规则文件必须放在 `.agents/rules/pm-mode.md`**（不能直接扔在仓库根目录，否则 Antigravity 不会按 `always_on` 自动加载！）。
> 2. **必须先做一次初始 Git 提交**，`fish_audit` 依赖 `git diff HEAD` 抓取变更，且回滚需要有基线存档。

### 第 5 步：开新对话，直接当甩手甲方！

用 Antigravity 打开该项目文件夹，**新开一个对话窗口**（确保 `.agents/rules/pm-mode.md` 被加载），像甲方老板一样提需求即可：

> 「我想给这个项目加一个 XXX 功能，要求处理好 XXX 边界条件。你先整理 SPEC，确认没问题直接安排施工、验货和审计，做完告诉我怎么运行测试。」

接下来猫猫会自动完成：
1. 编写 `SPEC.md` → 2. 打 Git 基线存档 → 3. 选定思考强度调用 `fish_implement` 并通过 `fish_status` 异步等完 → 4. 调用 `fish_verify` 本地验货 → 5. 调用 `fish_audit` 独立审计（挑出毛病自动打回返工）→ 6. 输出一段干净的人话验收报告与体验命令。

随时不满意，直接说一句：**「推翻重来，退回上个版本」**，猫猫就会用 Git 干净回滚。

---

## 踩坑与排雷记录（为什么我们的代码长这样）

本方案是在真实多语言项目联调中反复打磨出来的，所有踩过的坑都已内置填平：

| 踩过的坑 | 原因 | 本项目内置解决方案 |
| --- | --- | --- |
| `No module named 'mcp.server.fastmcp'` | 直接 `pip install mcp` 会装到 2.x，官方已将 `FastMCP` 改名 | `requirements.txt` 锁定 `mcp>=1.0.0,<2.0.0` |
| `fish_implement` 卡死 3 分钟被超时掐断 | 子进程继承 MCP `stdin` 管道导致 `opencode` 死锁；且 Antigravity 单次 MCP 调用有 ~180s 硬上限 | 子进程强制 `stdin=subprocess.DEVNULL`，并改为后台异步任务 + `fish_status` 长轮询 |
| Windows 下报找不到 `cargo` / `npm` 等工具 | Windows 上 `subprocess` 查找可执行文件看父进程 PATH，忽略传入的 `env["PATH"]` | 固定命令用 `_resolve()` 预解析路径，验货命令走 `shell=True` 继承补全后的 `PATH` |
| 超时或取消后残留孤儿进程 | Windows 下 `.CMD` 会拉起 `cmd.exe` → `node` 进程树，普通 `terminate()` 杀不干净 | 封装 `_kill_tree()`，Windows 调 `taskkill /T /F`，POSIX 杀整个进程组 |
| 更新脚本后 Antigravity 看不到新参数（如 `effort`） | Antigravity 会缓存 MCP 工具 Schema | 改完 `fish_server.py` 后必须在 Manage MCP Servers 点 **Refresh** 或重启窗口 |
| 放根目录的 `pm-mode.md` 不自动触发 | Antigravity 只按 `always_on` 自动加载 `.agents/rules/` 下的规则 | 明确部署到 `.agents/rules/pm-mode.md` |
| 纯只读审计偶发误判编译器/Linter 警告 | 审计进程不跑构建，静态猜测可能把未触发的警告判为阻塞 | 在审计任务书中明确告知以本地 `fish_verify` 实测为准，聚焦真实逻辑与安全隐患 |

---

## 许可证与致谢

- 开源/源码可用协议：[MIT + NO CLAUDE License (MITNC-1.0)](LICENSE)（`LicenseRef-MITNC-1.0`）
- 制作人：**[Nightmiao](https://github.com/Nightmiao)** & **Gemini Neon**
- 欢迎提 Issue 或 Fork 定制你的专属研发流水线！
