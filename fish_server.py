import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Literal

from mcp.server.fastmcp import FastMCP

MODEL = os.environ.get("FISH_MODEL", "deepseek/deepseek-flash")
EFFORTS = ("low", "high", "max")
EffortLevel = Literal["low", "high", "max"]

mcp = FastMCP("deepseek-fish")

# Antigravity 单次 MCP 工具调用上限约 180 秒，所有同步等待都要留出余量
CALL_BUDGET_SEC = 150
JOBS_DIR = Path(__file__).resolve().parent / "jobs"
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


# ----------------------------------------------------------------------------
# 基础环境与进程工具
# ----------------------------------------------------------------------------
def _build_env() -> dict[str, str]:
    """构造干净的子进程环境，兜底补全常见工具链路径并移除代理变量防止回环冲突。"""
    env = os.environ.copy()
    home = Path.home()
    extra_paths = [
        str(home / ".cargo" / "bin"),
        str(home / ".dotnet" / "tools"),
        str(home / "go" / "bin"),
    ]
    if os.name == "nt":
        appdata = env.get("APPDATA", "")
        if appdata:
            extra_paths.append(str(Path(appdata) / "npm"))
    else:
        extra_paths.extend([str(home / ".local" / "bin"), "/usr/local/bin"])

    current_path = env.get("PATH", "")
    path_parts = [p.lower() if os.name == "nt" else p for p in current_path.split(os.pathsep) if p]
    for p in extra_paths:
        key = p.lower() if os.name == "nt" else p
        if p and Path(p).exists() and key not in path_parts:
            current_path = f"{p}{os.pathsep}{current_path}" if current_path else p
            path_parts.insert(0, key)

    env["PATH"] = current_path
    env["PYTHONIOENCODING"] = "utf-8"
    for proxy_key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        env.pop(proxy_key, None)
    return env


def _clean(text: str) -> str:
    return ANSI_RE.sub("", text or "")


def _truncate(text: str, limit: int = 4000) -> str:
    text = _clean(text).strip()
    if len(text) <= limit:
        return text
    return f"...(前文已截断，仅保留末尾 {limit} 字符)...\n{text[-limit:]}"


def _resolve(cmd: list[str], env: dict[str, str]) -> list[str]:
    # Windows 下 subprocess 按父进程 PATH 查找程序，需用补全后的 PATH 先解析完整路径
    resolved = shutil.which(cmd[0], path=env["PATH"])
    return [resolved, *cmd[1:]] if resolved else cmd


def _popen_kwargs() -> dict:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {"start_new_session": True}


def _kill_tree(pid: int) -> None:
    # Windows 下 .CMD 包装脚本会拉起子进程树，必须整棵树清理防止孤儿进程残留
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
    else:
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass


def _run_cmd(cmd: list[str], cwd: Path, timeout: int) -> tuple[int, str]:
    """执行参数列表形式的命令（无 shell 解释，适合 git 等固定调用）。"""
    env = _build_env()
    try:
        proc = subprocess.Popen(
            _resolve(cmd, env),
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,  # 不继承 MCP 的 stdio 管道，否则子进程可能阻塞读 stdin
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_popen_kwargs(),
        )
    except FileNotFoundError as e:
        return -1, f"[环境错误] 找不到可执行程序：{e}"
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out or ""
    except subprocess.TimeoutExpired:
        _kill_tree(proc.pid)
        proc.communicate()
        return -1, f"[熔断触发] 执行超过 {timeout} 秒仍未完成，已强制中止。"


def _run_shell(cmd_str: str, cwd: Path, timeout: int) -> tuple[int, str]:
    """执行单条验货 shell 命令（兼容 .cmd 包装脚本、多命令 && 与 cd 子目录）。"""
    env = _build_env()
    try:
        proc = subprocess.Popen(
            cmd_str,
            shell=True,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_popen_kwargs(),
        )
    except OSError as e:
        return -1, f"[环境错误] 命令启动失败：{e}"
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out or ""
    except subprocess.TimeoutExpired:
        _kill_tree(proc.pid)
        proc.communicate()
        return -1, f"[超时熔断] 命令超过 {timeout} 秒未完成，已强制中止。"


def _find_opencode() -> str | None:
    return shutil.which("opencode", path=_build_env()["PATH"])


def _git_summary(repo: Path) -> str:
    _, git_status = _run_cmd(["git", "status", "--short"], cwd=repo, timeout=15)
    _, git_stat = _run_cmd(["git", "diff", "--stat"], cwd=repo, timeout=15)
    return (
        f"=== 变更文件 ===\n{git_status.strip() or '(无变更或非 Git 仓库)'}\n\n"
        f"=== Diff 统计 ===\n{git_stat.strip() or '(无)'}"
    )


# ----------------------------------------------------------------------------
# 多语言项目配置与技术栈自动识别
# ----------------------------------------------------------------------------
def _load_project_config(repo: Path) -> tuple[dict, str]:
    """读取可选的项目配置 .fish.json 或 .agents/fish.json。"""
    for candidate in (repo / ".fish.json", repo / ".agents" / "fish.json"):
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data, ""
                return {}, f"[配置警告] {candidate.name} 顶层必须是 JSON 对象，已忽略。"
            except (OSError, json.JSONDecodeError) as e:
                return {}, f"[配置警告] 读取 {candidate.name} 失败：{e}，已回退到自动检测。"
    return {}, ""


def _normalize_str_list(value: object) -> list[str]:
    if isinstance(value, str):
        v = value.strip()
        return [v] if v else []
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    return []


def _detect_verify_commands(repo: Path) -> list[str]:
    """根据仓库根目录特征自动推断常见语言/框架的验货命令（支持混合技术栈）。"""
    cmds: list[str] = []

    # Rust
    if (repo / "Cargo.toml").is_file():
        cmds.extend(["cargo clippy --all-targets -- -D warnings", "cargo test"])

    # .NET / C# / F#
    if any(repo.glob("*.sln")) or any(repo.glob("*.csproj")) or any(repo.glob("*.fsproj")):
        cmds.append("dotnet test")

    # Go
    if (repo / "go.mod").is_file():
        cmds.extend(["go vet ./...", "go test ./..."])

    # Node / TypeScript
    pkg_file = repo / "package.json"
    if pkg_file.is_file():
        scripts: dict = {}
        try:
            pkg = json.loads(pkg_file.read_text(encoding="utf-8"))
            if isinstance(pkg, dict) and isinstance(pkg.get("scripts"), dict):
                scripts = pkg["scripts"]
        except (OSError, json.JSONDecodeError):
            pass

        if "typecheck" in scripts:
            cmds.append("npm run typecheck")
        elif (repo / "tsconfig.json").is_file():
            cmds.append("npx tsc --noEmit")
        if "lint" in scripts:
            cmds.append("npm run lint")
        test_script = str(scripts.get("test", ""))
        if test_script and "no test specified" not in test_script.lower():
            cmds.append("npm test")
        if "build" in scripts:
            cmds.append("npm run build")

    # Python
    pyproject = repo / "pyproject.toml"
    has_python = pyproject.is_file() or (repo / "pytest.ini").is_file() or (repo / "setup.py").is_file()
    if has_python:
        py_text = ""
        if pyproject.is_file():
            try:
                py_text = pyproject.read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
        if (repo / "ruff.toml").is_file() or (repo / ".ruff.toml").is_file() or "tool.ruff" in py_text:
            cmds.append("ruff check .")
        if (repo / "pytest.ini").is_file() or "pytest" in py_text or (repo / "tests").is_dir():
            cmds.append("pytest")
        else:
            cmds.append("python -m unittest discover")

    # Java / Kotlin
    if (repo / "pom.xml").is_file():
        cmds.append("mvn test")
    elif (repo / "build.gradle").is_file() or (repo / "build.gradle.kts").is_file():
        if os.name == "nt" and (repo / "gradlew.bat").is_file():
            cmds.append("gradlew.bat test")
        elif os.name != "nt" and (repo / "gradlew").is_file():
            cmds.append("./gradlew test")
        else:
            cmds.append("gradle test")

    return cmds


def _resolve_verify_commands(
    repo: Path,
    explicit: list[str] | None,
    cfg: dict,
) -> tuple[list[str], str]:
    """按优先级解析验货命令：调用参数 > .fish.json > 自动检测。"""
    exp = _normalize_str_list(explicit)
    if exp:
        return exp, "参数指定"
    from_cfg = _normalize_str_list(cfg.get("verify"))
    if from_cfg:
        return from_cfg, ".fish.json"
    detected = _detect_verify_commands(repo)
    if detected:
        return detected, "自动检测"
    return [], "未配置"


# ----------------------------------------------------------------------------
# 后台任务系统
# ----------------------------------------------------------------------------
def _job_worker(job_id: str) -> None:
    job = _jobs[job_id]
    env = _build_env()
    code = -1
    try:
        with open(job["log"], "w", encoding="utf-8", errors="replace") as log:
            proc = subprocess.Popen(
                job["cmd"],
                cwd=str(job["repo"]),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                **_popen_kwargs(),
            )
            job["pid"] = proc.pid
            try:
                code = proc.wait(timeout=job["timeout"])
            except subprocess.TimeoutExpired:
                _kill_tree(proc.pid)
                proc.wait()
                job["note"] = f"[熔断触发] 超过 {job['timeout']} 秒仍未完成，已强制中止。"
            if job.get("cancelled"):
                job["note"] = "[已取消] 任务被手动终止。"
    except Exception as e:  # noqa: BLE001 - 任何异常都要回报给调用方
        job["note"] = f"[启动失败] {e}"
    finally:
        job["tmp_file"].unlink(missing_ok=True)
        if job["kind"] == "implement":
            job["git"] = _git_summary(job["repo"])
        job["exit_code"] = code
        job["finished"] = time.time()
        job["status"] = "done"
        job["event"].set()


def _resolve_effort(effort: str) -> str | None:
    e_key = (effort or "high").strip().lower()
    return e_key if e_key in EFFORTS else None


def _start_job(
    kind: str,
    repo: Path,
    tmp_file: Path,
    content: str,
    prompt: str,
    timeout_sec: int,
    effort: str,
    model_id: str,
    warning: str = "",
) -> str:
    opencode_bin = _find_opencode()
    if not opencode_bin:
        return "[环境错误] 未在 PATH 中找到 opencode，请确认已全局安装 opencode-ai。"

    with _jobs_lock:
        for jid, j in _jobs.items():
            if j["status"] == "running" and j["repo"] == repo and (kind == "implement" or j["kind"] == "implement"):
                return f"[拒绝] 该仓库已有任务 {jid}（{j['kind']}）在运行，请先用 fish_status 等它完成或 fish_cancel 取消。"

        JOBS_DIR.mkdir(exist_ok=True)
        job_id = f"{kind[:5]}-{time.strftime('%H%M%S')}-{uuid.uuid4().hex[:4]}"
        tmp_file.write_text(content, encoding="utf-8")
        _jobs[job_id] = {
            "kind": kind,
            "repo": repo,
            "effort": effort,
            "model": model_id,
            "cmd": [opencode_bin, "run", "-m", model_id, "--variant", effort, prompt],
            "tmp_file": tmp_file,
            "timeout": max(60, timeout_sec),
            "log": JOBS_DIR / f"{job_id}.log",
            "status": "running",
            "started": time.time(),
            "event": threading.Event(),
        }
    threading.Thread(target=_job_worker, args=(job_id,), daemon=True).start()
    prefix = f"{warning}\n" if warning else ""
    return (
        f"{prefix}[已派单] job_id = {job_id}（思考强度: {effort}）\n"
        f"大肥鱼已在后台开工（上限 {max(60, timeout_sec)} 秒）。\n"
        f"请立即调用 fish_status(job_id=\"{job_id}\") 等待结果；若返回“仍在运行”，继续再次调用，直到状态为“已完成”。"
    )


def _read_log(job: dict) -> str:
    try:
        return job["log"].read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _report(job_id: str, job: dict) -> str:
    elapsed = int((job.get("finished") or time.time()) - job["started"])
    if job["status"] != "done":
        return (
            f"=== 任务 {job_id}：仍在运行（effort={job['effort']}，已 {elapsed} 秒 / 上限 {job['timeout']} 秒）===\n"
            f"请继续调用 fish_status(job_id=\"{job_id}\")。\n\n"
            f"--- 最近输出 ---\n{_truncate(_read_log(job), 1500) or '(暂无输出，大肥鱼思考中…)'}"
        )
    title = "大肥鱼输出" if job["kind"] == "implement" else "独立审计报告"
    parts = [
        f"=== 任务 {job_id}：已完成（effort={job['effort']}，耗时 {elapsed} 秒，退出码 {job['exit_code']}）===",
        job.get("note", ""),
        f"=== {title} ===\n{_truncate(_read_log(job))}",
        job.get("git", ""),
    ]
    return "\n\n".join(p for p in parts if p)


# ----------------------------------------------------------------------------
# MCP 工具（语言无关，支持任意技术栈）
# ----------------------------------------------------------------------------
@mcp.tool()
def fish_implement(
    repo_path: str,
    task: str,
    effort: EffortLevel = "high",
    verify_commands: list[str] | None = None,
    timeout_sec: int = 1800,
) -> str:
    """【异步】委派 DeepSeek Flash (OpenCode) 在任意语言/技术栈的代码仓库内编写或修改代码，并运行项目对应的检查与测试。
    本工具立即返回 job_id，不会等待完成。调用后必须反复调用 fish_status(job_id) 直到状态为“已完成”，再汇报结果。
    参数说明：
    - effort: 思考强度（由 PM 按难度决策）："low"（小改动）| "high"（常规开发，默认）| "max"（复杂逻辑/并发/疑难返工）
    - verify_commands: 可选，指定大肥鱼完工前必须跑通的验货命令列表（不传则优先读项目 .fish.json，否则自动识别技术栈）
    - timeout_sec: 大肥鱼总工作时长上限（默认 30 分钟）。"""
    repo = Path(repo_path).resolve()
    if not repo.is_dir():
        return f"[路径错误] 目录不存在：{repo_path}"

    effort_val = _resolve_effort(effort)
    if not effort_val:
        return f"[参数错误] 不支持的 effort：{effort}，可选值：low / high / max"

    cfg, warn = _load_project_config(repo)
    cmds, _ = _resolve_verify_commands(repo, verify_commands, cfg)
    extra_rules = _normalize_str_list(cfg.get("rules"))
    model_id = str(cfg.get("model") or MODEL).strip() or MODEL

    if cmds:
        verify_block = "4. 完成修改后必须依次运行以下验货命令，直到零报错且全部通过：\n" + "\n".join(
            f"   - `{c}`" for c in cmds
        )
    else:
        verify_block = "4. 完成修改后必须运行当前仓库对应技术栈的静态检查/类型检查、构建与测试命令，直到全部通过。"

    extra_block = ""
    if extra_rules:
        extra_block = "\n# 项目附加规范\n" + "\n".join(f"- {r}" for r in extra_rules) + "\n"

    content = (
        "# 施工任务书\n\n"
        f"{task}\n\n"
        "# 通用工程约束\n"
        "1. 严格遵循当前仓库的技术栈、目录结构与代码风格，不要引入未经要求的新依赖或无关语言工具。\n"
        "2. 生产代码必须规范处理错误与边界条件，禁止静默吞错、滥用强制解包/裸断言或破坏类型安全。\n"
        "3. 保持模块边界清晰，避免无意义的冗余拷贝、死代码和范围外重构。\n"
        f"{verify_block}\n"
        "5. 不要修改或提交本临时任务文件，完成后用中文简短汇报改动要点与检查结果。\n"
        f"{extra_block}"
    )
    return _start_job(
        "implement",
        repo,
        repo / ".fish_task_tmp.md",
        content,
        "请读取并严格执行当前目录下 .fish_task_tmp.md 中的任务要求，完成后用中文简短汇报结果。",
        timeout_sec,
        effort_val,
        model_id,
        warning=warn,
    )


@mcp.tool()
def fish_audit(
    repo_path: str,
    spec_summary: str,
    effort: EffortLevel = "high",
    timeout_sec: int = 900,
) -> str:
    """【异步】新开完全干净的 DeepSeek Flash 进程，只审查 git diff 与源码，禁止修改文件（适用于任意编程语言）。
    本工具立即返回 job_id。调用后必须反复调用 fish_status(job_id) 直到状态为“已完成”，再汇报审计结论。
    思考强度 effort 选择建议：
    - "low": 极简变更抽查
    - "high": 常规审计（默认）
    - "max": 核心逻辑/安全并发/大改动深度审计"""
    repo = Path(repo_path).resolve()
    if not repo.is_dir():
        return f"[路径错误] 目录不存在：{repo_path}"

    effort_val = _resolve_effort(effort)
    if not effort_val:
        return f"[参数错误] 不支持的 effort：{effort}，可选值：low / high / max"

    cfg, warn = _load_project_config(repo)
    extra_rules = _normalize_str_list(cfg.get("rules"))
    model_id = str(cfg.get("model") or MODEL).strip() or MODEL

    diff_code, diff_text = _run_cmd(["git", "diff", "HEAD"], cwd=repo, timeout=20)
    if diff_code != 0 or not diff_text.strip():
        _, diff_text = _run_cmd(["git", "diff"], cwd=repo, timeout=20)
    diff_block = (
        _truncate(diff_text, 12000)
        if diff_text.strip()
        else "（当前无未提交 diff，请直接只读检查仓库中的核心源码目录）"
    )
    extra_block = ""
    if extra_rules:
        extra_block = "\n## 项目附加规范\n" + "\n".join(f"- {r}" for r in extra_rules) + "\n"

    content = (
        "# 独立代码审计任务（只读模式）\n\n"
        "严禁修改、创建或删除任何文件！你只负责挑刺。\n"
        "注意：本地已跑过项目对应的静态检查与测试，请聚焦真实逻辑、边界、安全与架构隐患，不要凭主观猜测将未实际触发的编译器/Linter 警告判为阻塞项。\n\n"
        f"## 需求摘要\n{spec_summary}\n\n"
        f"## 待审计变更\n```diff\n{diff_block}\n```\n"
        f"{extra_block}\n"
        "## 审计清单\n"
        "1. 实现是否偏离需求、违背 SPEC 或遗漏关键边界条件？\n"
        "2. 生产路径是否存在未处理异常、静默吞错、空引用/越界/强制解包崩溃或资源泄漏？\n"
        "3. 是否存在明显的性能隐患、阻塞异步/主线程、并发竞态、安全漏洞或类型安全退化？\n"
        "4. 代码是否遵循项目既有架构与编码规范，是否存在残留调试代码或无关改动？\n"
        "5. 给出明确结论：【通过】或【需返工】，并按严重程度（高/中/低）列出具体文件与行号。\n"
    )
    return _start_job(
        "audit",
        repo,
        repo / ".fish_audit_tmp.md",
        content,
        "请读取当前目录下 .fish_audit_tmp.md 并严格以只读模式执行代码审计，严禁修改任何文件，最后用中文输出审计结论。",
        timeout_sec,
        effort_val,
        model_id,
        warning=warn,
    )


@mcp.tool()
async def fish_status(job_id: str = "", wait_sec: int = 120) -> str:
    """查询大肥鱼后台任务。会在服务端最多等待 wait_sec 秒（上限 150），任务一完成立即返回完整结果；
    仍未完成则返回“仍在运行”和最近输出，此时请再次调用本工具继续等待。job_id 留空则列出所有任务。"""
    if not job_id:
        with _jobs_lock:
            if not _jobs:
                return "(当前没有任何任务)"
            return "\n".join(
                f"{jid}  {j['kind']}  effort={j['effort']}  {'已完成' if j['status'] == 'done' else '运行中'}  {j['repo']}"
                for jid, j in _jobs.items()
            )
    job = _jobs.get(job_id)
    if not job:
        return f"[未知任务] {job_id}（MCP 服务重启后内存中的任务会丢失，日志仍在 {JOBS_DIR}）"
    deadline = time.monotonic() + max(0, min(wait_sec, CALL_BUDGET_SEC))
    while not job["event"].is_set() and time.monotonic() < deadline:
        await asyncio.sleep(1)
    return _report(job_id, job)


@mcp.tool()
def fish_cancel(job_id: str) -> str:
    """强制终止一个正在运行的大肥鱼任务（连同子进程）。"""
    job = _jobs.get(job_id)
    if not job:
        return f"[未知任务] {job_id}"
    if job["status"] == "done":
        return f"任务 {job_id} 已经结束，无需取消。"
    job["cancelled"] = True
    if job.get("pid"):
        _kill_tree(job["pid"])
    return f"已发送终止信号给任务 {job_id}，可用 fish_status 确认。"


@mcp.tool()
async def fish_verify(repo_path: str, verify_commands: list[str] | None = None) -> str:
    """不消耗模型额度，在本地按顺序运行项目的静态检查、构建与测试命令（同步，总时长上限 150 秒）。
    验货命令优先级：
    1. 本次传入的 verify_commands 列表（支持多语言/混合栈，例如 ["dotnet test", "npx tsc --noEmit", "npm test"]）
    2. 项目根目录的 .fish.json（或 .agents/fish.json）中的 "verify" 字段
    3. 自动识别技术栈（Rust / .NET / Go / Node·TS / Python / Java·Gradle·Maven）。"""
    repo = Path(repo_path).resolve()
    if not repo.is_dir():
        return f"[路径错误] 目录不存在：{repo_path}"

    cfg, warn = _load_project_config(repo)
    cmds, source = _resolve_verify_commands(repo, verify_commands, cfg)
    if not cmds:
        return (
            f"{warn + chr(10) if warn else ''}"
            "[未检测到验货命令] 仓库根目录未匹配到常见构建配置，也没有 .fish.json。\n"
            "请通过 verify_commands 参数传入要执行的命令列表，或在仓库根目录创建 .fish.json 配置 \"verify\"。"
        )

    deadline = time.monotonic() + CALL_BUDGET_SEC
    summary_lines: list[str] = []
    last_out = ""

    for idx, cmd_str in enumerate(cmds, 1):
        remaining = int(deadline - time.monotonic())
        if remaining < 5:
            return (
                f"=== 本地验货超时（总预算 {CALL_BUDGET_SEC} 秒已耗尽）===\n"
                + "\n".join(summary_lines)
                + f"\n[{idx}/{len(cmds)}] 未执行：{cmd_str}\n建议拆分为多次 fish_verify 或在本地终端运行耗时较长的构建。"
            )
        t0 = time.monotonic()
        code, out = await asyncio.to_thread(_run_shell, cmd_str, repo, remaining)
        dur = int(time.monotonic() - t0)
        if code != 0:
            header = f"{warn}\n" if warn else ""
            prev = ("\n".join(summary_lines) + "\n") if summary_lines else ""
            return (
                f"{header}=== 本地验货失败（来源: {source}）===\n"
                f"{prev}[{idx}/{len(cmds)}] FAIL（退出码 {code}，耗时 {dur}s）：{cmd_str}\n\n"
                f"{_truncate(out)}"
            )
        summary_lines.append(f"[{idx}/{len(cmds)}] PASS（{dur}s）：{cmd_str}")
        last_out = out

    header = f"{warn}\n" if warn else ""
    return (
        f"{header}=== 本地验货结果：PASS（来源: {source}，共 {len(cmds)} 项全绿）===\n"
        + "\n".join(summary_lines)
        + (f"\n\n--- 最后一项输出 ---\n{_truncate(last_out, 1500)}" if last_out.strip() else "")
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
