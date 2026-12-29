import asyncio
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
# 基础工具函数
# ----------------------------------------------------------------------------
def _build_env() -> dict[str, str]:
    """构造干净的子进程环境，兜底补全 cargo/npm 路径并移除代理变量防止回环冲突。"""
    env = os.environ.copy()
    extra_paths = [str(Path.home() / ".cargo" / "bin")]
    if os.name == "nt":
        appdata = env.get("APPDATA", "")
        if appdata:
            extra_paths.append(str(Path(appdata) / "npm"))
    else:
        extra_paths.extend([str(Path.home() / ".local" / "bin"), "/usr/local/bin"])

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
    # Windows 下 opencode.CMD -> cmd.exe -> node，必须连子进程一起终止，否则会留下孤儿进程
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
    else:
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass


def _run_cmd(cmd: list[str], cwd: Path, timeout: int) -> tuple[int, str]:
    env = _build_env()
    try:
        proc = subprocess.Popen(
            _resolve(cmd, env),
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,  # 不继承 MCP 的 stdio 管道，否则 opencode 会阻塞读 stdin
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
            "cmd": [opencode_bin, "run", "-m", MODEL, "--variant", effort, prompt],
            "tmp_file": tmp_file,
            "timeout": max(60, timeout_sec),
            "log": JOBS_DIR / f"{job_id}.log",
            "status": "running",
            "started": time.time(),
            "event": threading.Event(),
        }
    threading.Thread(target=_job_worker, args=(job_id,), daemon=True).start()
    return (
        f"[已派单] job_id = {job_id}（思考强度: {effort}）\n"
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
# MCP 工具
# ----------------------------------------------------------------------------
@mcp.tool()
def fish_implement(
    repo_path: str,
    task: str,
    effort: EffortLevel = "high",
    timeout_sec: int = 1800,
) -> str:
    """【异步】委派 DeepSeek Flash (OpenCode) 在指定 Rust 仓库内编写或修改代码，并自动跑通 clippy 和测试。
    本工具立即返回 job_id，不会等待完成。调用后必须反复调用 fish_status(job_id) 直到状态为“已完成”，再汇报结果。
    思考强度 effort 由 PM 根据任务难度动态决策：
    - "low": 简单改文案/小补丁
    - "high": 常规功能开发（默认）
    - "max": 复杂模块/并发逻辑/疑难 bug/返工修复
    timeout_sec 为大肥鱼总工作时长上限（默认 30 分钟）。"""
    repo = Path(repo_path).resolve()
    if not repo.is_dir():
        return f"[路径错误] 目录不存在：{repo_path}"

    effort_val = _resolve_effort(effort)
    if not effort_val:
        return f"[参数错误] 不支持的 effort：{effort}，可选值：low / high / max"

    content = (
        "# 施工任务书\n\n"
        f"{task}\n\n"
        "# 硬性约束\n"
        "1. 生产代码禁止滥用 .unwrap() / .expect()，必须规范使用 Result / Option 处理错误。\n"
        "2. 避免无意义的 .clone()，保持模块边界清晰。\n"
        "3. 完成修改后必须运行 `cargo clippy --all-targets -- -D warnings` 和 `cargo test`，直到零警告且全部通过。\n"
        "4. 不要修改或提交本临时任务文件，完成后用中文简短汇报改动要点与检查结果。\n"
    )
    return _start_job(
        "implement",
        repo,
        repo / ".fish_task_tmp.md",
        content,
        "请读取并严格执行当前目录下 .fish_task_tmp.md 中的任务要求，完成后用中文简短汇报结果。",
        timeout_sec,
        effort_val,
    )


@mcp.tool()
def fish_audit(
    repo_path: str,
    spec_summary: str,
    effort: EffortLevel = "high",
    timeout_sec: int = 900,
) -> str:
    """【异步】新开完全干净的 DeepSeek Flash 进程，只审查 git diff 与源码，禁止修改文件。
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

    diff_code, diff_text = _run_cmd(["git", "diff", "HEAD"], cwd=repo, timeout=20)
    if diff_code != 0 or not diff_text.strip():
        _, diff_text = _run_cmd(["git", "diff"], cwd=repo, timeout=20)
    diff_block = (
        _truncate(diff_text, 12000)
        if diff_text.strip()
        else "（当前无未提交 diff，请直接只读检查 src/ 目录下的核心代码）"
    )
    content = (
        "# 独立代码审计任务（只读模式）\n\n"
        "严禁修改、创建或删除任何文件！你只负责挑刺。\n"
        "注意：本地已经通过 `cargo clippy --all-targets -- -D warnings` 和 `cargo test`，请聚焦真实逻辑/边界/安全问题，不要凭主观猜测将未实际触发的编译器或 Clippy 警告判为阻塞项。\n\n"
        f"## 需求摘要\n{spec_summary}\n\n"
        f"## 待审计变更\n```diff\n{diff_block}\n```\n\n"
        "## 审计清单\n"
        "1. 实现是否偏离需求或遗漏边界条件？\n"
        "2. 生产路径是否存在滥用 .unwrap() / .expect() / panic!？\n"
        "3. 是否存在明显的性能浪费（无意义 .clone()、阻塞异步线程）或潜在并发/逻辑漏洞？\n"
        "4. 给出明确结论：【通过】或【需返工】，并按严重程度列出具体文件与行号。\n"
    )
    return _start_job(
        "audit",
        repo,
        repo / ".fish_audit_tmp.md",
        content,
        "请读取当前目录下 .fish_audit_tmp.md 并严格以只读模式执行代码审计，严禁修改任何文件，最后用中文输出审计结论。",
        timeout_sec,
        effort_val,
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
async def fish_verify(repo_path: str) -> str:
    """不消耗模型额度，直接在本地运行 cargo clippy 和 cargo test 验货（同步，约 2.5 分钟内返回）。"""
    repo = Path(repo_path).resolve()
    if not repo.is_dir():
        return f"[路径错误] 目录不存在：{repo_path}"

    half = CALL_BUDGET_SEC // 2
    clippy_code, clippy_out = await asyncio.to_thread(
        _run_cmd, ["cargo", "clippy", "--all-targets", "--", "-D", "warnings"], repo, half
    )
    if clippy_code != 0:
        return f"[CLIPPY 失败] 退出码 {clippy_code}\n{_truncate(clippy_out)}"

    test_code, test_out = await asyncio.to_thread(_run_cmd, ["cargo", "test"], repo, half)
    status = "PASS（Clippy 零警告 + 测试全绿）" if test_code == 0 else f"TEST 失败（退出码 {test_code}）"
    return f"=== 本地验货结果：{status} ===\n{_truncate(test_out)}"


if __name__ == "__main__":
    mcp.run(transport="stdio")
