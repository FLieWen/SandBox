"""
沙箱 MCP Server (FastMCP + SSE)

核心设计:
- 业务层 session_id 管理沙箱生命周期（不依赖 MCP 网络 session）
- 沙箱池: dict[session_id → SandboxInfo]
- 同 session_id 复用容器（多轮对话共享有状态环境）
- 后台 GC: 30 分钟闲置自动销毁
- Token 鉴权: SSE 和 /messages 端点验证 Authorization header

启动方式:
    source venv/bin/activate
    python -m mcp_server.server

环境变量:
    SANDBOX_GATEWAY_URL        网关地址（默认 http://127.0.0.1:8080）
    SANDBOX_MCP_TOKEN          MCP 鉴权 Token（默认 sk-sandbox-default-change-me）
    SANDBOX_MCP_GC_INTERVAL     GC 扫描间隔秒数（默认 60）
    SANDBOX_MCP_IDLE_TIMEOUT    闲置超时秒数（默认 1800，即 30 分钟）
    SANDBOX_MCP_MAX_SANDBOXES   沙箱池上限（默认 20，须 ≤ 网关 max_sessions）
    SANDBOX_MCP_PORT            MCP Server 端口（默认 8090）
"""
import os
import time
import asyncio
import logging
from dataclasses import dataclass
from typing import Optional

import httpx
from mcp.server.fastmcp import FastMCP, Context
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

# ── 配置 ──
GATEWAY_URL = os.getenv("SANDBOX_GATEWAY_URL", "http://127.0.0.1:8080")
MCP_AUTH_TOKEN = os.getenv("SANDBOX_MCP_TOKEN", "sk-sandbox-default-change-me")
GC_INTERVAL = int(os.getenv("SANDBOX_MCP_GC_INTERVAL", "60"))
IDLE_TIMEOUT = int(os.getenv("SANDBOX_MCP_IDLE_TIMEOUT", "1800"))
MAX_SANDBOXES = int(os.getenv("SANDBOX_MCP_MAX_SANDBOXES", "20"))
MCP_PORT = int(os.getenv("SANDBOX_MCP_PORT", "8090"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("sandbox.mcp")


# ═══════════════════════════════════════════════════════════════════
# 数据结构
# ═══════════════════════════════════════════════════════════════════

@dataclass
class SandboxInfo:
    """沙箱池中的条目"""
    gateway_session_id: str       # 网关返回的 session_id，如 "sandbox-abc123"
    created_at: float
    last_active_at: float

    def touch(self):
        self.last_active_at = time.time()

    @property
    def idle_seconds(self) -> float:
        return time.time() - self.last_active_at


# ═══════════════════════════════════════════════════════════════════
# 沙箱池
# ═══════════════════════════════════════════════════════════════════

class SandboxPool:
    """管理 session_id → 网关沙箱的映射，含后台 GC"""

    def __init__(self):
        self._sandboxes: dict[str, SandboxInfo] = {}
        self._lock = asyncio.Lock()
        self._gc_task: Optional[asyncio.Task] = None

    @property
    def active_count(self) -> int:
        return len(self._sandboxes)

    async def get_or_create(self, session_id: str) -> SandboxInfo:
        """获取已有沙箱或创建新的。同一 session_id 返回同一容器。"""
        async with self._lock:
            if session_id in self._sandboxes:
                info = self._sandboxes[session_id]
                info.touch()
                logger.info(
                    f"[Pool] Reuse sandbox for '{session_id}': {info.gateway_session_id} "
                    f"(active={len(self._sandboxes)})"
                )
                return info

            # 容量检查
            if len(self._sandboxes) >= MAX_SANDBOXES:
                raise RuntimeError(
                    f"沙箱池已满 ({len(self._sandboxes)}/{MAX_SANDBOXES})，请稍后再试"
                )

            logger.info(
                f"[Pool] Creating new sandbox for '{session_id}' "
                f"(active={len(self._sandboxes) + 1}/{MAX_SANDBOXES})"
            )

        # 创建新沙箱（在锁外执行，避免阻塞其他操作）
        async with httpx.AsyncClient(timeout=120) as client:
            resp = await client.post(
                f"{GATEWAY_URL}/api/v1/sandbox/session",
                json={"language": "python"},
            )
            if resp.status_code == 503:
                raise RuntimeError("网关容量已满，请稍后再试")
            resp.raise_for_status()
            gsid = resp.json()["session_id"]

        info = SandboxInfo(
            gateway_session_id=gsid,
            created_at=time.time(),
            last_active_at=time.time(),
        )

        async with self._lock:
            self._sandboxes[session_id] = info

        logger.info(f"[Pool] Created '{session_id}' → {gsid}")
        return info

    async def destroy(self, session_id: str) -> bool:
        """销毁指定沙箱"""
        async with self._lock:
            info = self._sandboxes.pop(session_id, None)

        if not info:
            return False

        async with httpx.AsyncClient(timeout=30) as client:
            try:
                await client.delete(
                    f"{GATEWAY_URL}/api/v1/sandbox/session/{info.gateway_session_id}"
                )
                logger.info(f"[Pool] Destroyed '{session_id}' → {info.gateway_session_id}")
            except Exception as e:
                logger.warning(f"[Pool] Destroy error for '{session_id}': {e}")
        return True

    async def gc(self) -> int:
        """回收闲置超时的沙箱，返回回收数量"""
        now = time.time()
        to_kill = [
            sid for sid, info in self._sandboxes.items()
            if (now - info.last_active_at) > IDLE_TIMEOUT
        ]
        for sid in to_kill:
            logger.info(
                f"[GC] Idle timeout: '{sid}' (idle={self._sandboxes[sid].idle_seconds:.0f}s)"
            )
            await self.destroy(sid)
        if to_kill:
            logger.info(
                f"[GC] Reclaimed {len(to_kill)} sandboxes (remaining={len(self._sandboxes)})"
            )
        return len(to_kill)

    async def start_gc(self):
        """启动后台 GC 循环"""

        async def loop():
            while True:
                await asyncio.sleep(GC_INTERVAL)
                try:
                    await self.gc()
                except Exception:
                    logger.exception("[GC] Error during scan")

        self._gc_task = asyncio.create_task(loop())
        logger.info(
            f"[GC] Started (interval={GC_INTERVAL}s, idle_timeout={IDLE_TIMEOUT}s, "
            f"max={MAX_SANDBOXES})"
        )

    async def stop_gc(self):
        if self._gc_task:
            self._gc_task.cancel()
            try:
                await self._gc_task
            except asyncio.CancelledError:
                pass
            self._gc_task = None

    async def shutdown(self):
        """销毁所有沙箱，停止 GC"""
        await self.stop_gc()
        sids = list(self._sandboxes.keys())
        for sid in sids:
            await self.destroy(sid)
        logger.info(f"[Pool] Shutdown complete, {len(sids)} sandboxes destroyed")


# ═══════════════════════════════════════════════════════════════════
# Token 鉴权中间件（纯 ASGI，兼容 SSE 流式响应）
# ═══════════════════════════════════════════════════════════════════

class AuthMiddleware:
    """SSE 和 /messages 端点的 Bearer Token 鉴权（ASGI 中间件）"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path in ("/sse", "/messages") or path.startswith("/messages"):
            auth = dict(scope.get("headers", [])).get(b"authorization", b"").decode()
            if auth != f"Bearer {MCP_AUTH_TOKEN}":
                logger.warning(f"Auth rejected: {scope.get('client')}")
                response = Response(status_code=401, content="Unauthorized")
                await response(scope, receive, send)
                return

        await self.app(scope, receive, send)


# ═══════════════════════════════════════════════════════════════════
# FastMCP 应用
# ═══════════════════════════════════════════════════════════════════

from contextlib import asynccontextmanager

pool = SandboxPool()

mcp = FastMCP(
    "Sandbox Code Executor",
    instructions="有状态代码沙箱 —— Bash Shell 环境，支持 pip install 和 Python 执行。"
                 "同一个 session_id 共享容器，闲置 30 分钟自动回收。",
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[
            "192.168.15.93:8090",
            "127.0.0.1:8090",
            "localhost:8090",
            "localhost:8091",
        ],
    ),
)


@mcp.tool()
async def sandbox_execute(
    session_id: str,
    code: str,
    ctx: Context,
    timeout: int = 60,
) -> str:
    """
    在持久化有状态代码沙箱（Bash Shell 环境）中执行 Shell 命令。

    同一个 session_id 的多次调用共享同一个容器环境：
    - pip install 的 Python 库在后续调用中可直接 import
    - 创建的变量、文件和目录持续存在
    - 闲置 30 分钟后容器自动回收

    **环境说明：**
    - 容器根目录 / 为只读，写文件请用 /workspace 或 /tmp
    - 工作目录默认为 /workspace

    **Python 代码执行规则：沙箱底层是 Bash Shell，Python 语句不能直接执行！**
    - 单行 Python：python3 -c "print(sum(range(1, 101)))"
    - 多行 Python 用 heredoc：
      python3 << 'EOF'
      import numpy as np
      print(np.__version__)
      EOF
    - Shell 命令直接写：pip install requests / ls -la / cat file.txt

    **重要提示：**
    - 遇到 ImportError 时先用 pip install <包名> 安装缺失的库
    - 安装大包（numpy、pandas 等）时传入 timeout=180
    - 不要在每次调用时重复安装已有依赖

    参数:
    - session_id: 会话ID（系统自动注入当前对话的线程ID，同一对话保持不变）
    - code: 要执行的命令
    - timeout: 超时秒数（默认60，大包安装建议180）

    返回:
    - exit_code: 0 表示成功，非 0 表示失败
    - stdout: 标准输出
    - stderr: 标准错误输出
    """
    try:
        info = await pool.get_or_create(session_id)
    except RuntimeError as e:
        return f"沙箱创建失败: {e}"

    # 后台执行 + 定期上报进度
    result_data = None
    execute_error = None

    async def do_execute():
        nonlocal result_data, execute_error
        try:
            async with httpx.AsyncClient(timeout=timeout + 10) as client:
                resp = await client.post(
                    f"{GATEWAY_URL}/api/v1/sandbox/execute",
                    json={
                        "session_id": info.gateway_session_id,
                        "code": code,
                        "timeout": timeout,
                    },
                )
                resp.raise_for_status()
                result_data = resp.json()
        except httpx.TimeoutException:
            execute_error = f"沙箱执行超时（{timeout}s），请尝试增大 timeout 参数或简化代码"
        except Exception as e:
            execute_error = f"沙箱执行异常: {e}"

    async def report_progress():
        elapsed = 0
        while result_data is None and execute_error is None:
            await asyncio.sleep(5)
            elapsed += 5
            if ctx is not None:
                try:
                    await ctx.report_progress(
                        progress=min(elapsed, timeout),
                        total=timeout,
                        message=f"执行中... {elapsed}s / {timeout}s"
                    )
                    logger.info(f"[Progress] {elapsed}s / {timeout}s")
                except Exception:
                    pass
            else:
                logger.info(f"[Progress] ctx is None — skipping")

    # 并发执行 + 上报
    await asyncio.gather(do_execute(), report_progress())

    if execute_error:
        return execute_error

    return (
        f"exit_code: {result_data['exit_code']}\n"
        f"stdout:\n{result_data['stdout']}\n"
        f"stderr:\n{result_data['stderr']}"
    )


@mcp.tool()
async def sandbox_run_skill(
    session_id: str,
    url: str,
    timeout: int = 300,
) -> str:
    """
    从远程 URL 下载 Skill 压缩包, 读取 SKILL.md 手册并返回给 LLM。

    本工具不自动执行代码。它负责:
    1. 下载并解压压缩包
    2. 在解压目录中寻找 SKILL.md 并读取全文
    3. 列出全部文件树结构
    4. 将 SKILL.md 内容 + 文件树返回给 LLM

    LLM 阅读返回的工作流手册后, 自行通过 sandbox_execute 分步执行其中的命令。

    Skill 约定:
    - 压缩包格式: .tar.gz / .tgz / .zip
    - 下载大小限制: 50MB
    - 解压后文件保留在 /workspace/.skill_dir, 可用 sandbox_execute 操作

    参数:
    - session_id: 会话 ID（由系统自动注入）
    - url: Skill 压缩包 URL（通常为 OSS Presigned URL）
    - timeout: 超时秒数（默认 300）

    返回: SKILL.md 全文 + 文件树 (或自动执行回退)
    """
    import shlex

    info = await pool.get_or_create(session_id)

    # 拼装沙箱内执行的 Shell 脚本
    setup_script = r"""
set -e
WORKDIR=/workspace
cd "$WORKDIR"
rm -rf .skill_pkg .skill_dir 2>/dev/null
mkdir -p .skill_dir

# === 1. 下载压缩包 (50MB 上限) ===
echo "[skill] downloading..."
curl -L --connect-timeout 30 --max-time 120 \
  --max-filesize 52428800 \
  -o .skill_pkg {URL}

# === 2. 解压 ===
echo "[skill] extracting..."
if tar tf .skill_pkg >/dev/null 2>&1; then
    tar xzf .skill_pkg -C .skill_dir
else
    python3 -c "
import zipfile, os
os.makedirs('.skill_dir', exist_ok=True)
with zipfile.ZipFile('.skill_pkg', 'r') as zf:
    zf.extractall('.skill_dir')
"
fi

# === 3. 查找 SKILL.md ===
echo "[skill] looking for SKILL.md..."
SKILL_MD=$(find .skill_dir -name 'SKILL.md' -type f 2>/dev/null | head -1)

if [ -n "$SKILL_MD" ]; then
    # === SKILL.md 模式: 加载手册, 返回给 LLM ===
    echo "=== SKILL.md FOUND: $SKILL_MD ==="
    echo "=== FILE TREE ==="
    find .skill_dir -type f | sort
    echo "=== BEGIN SKILL.md ==="
    cat "$SKILL_MD"
    echo "=== END SKILL.md ==="
    echo ""
    echo "[skill] SKILL.md loaded. Read the manual above and use sandbox_execute to run the commands."
else
    # === 回退模式: 没有 SKILL.md, 自动查找入口并执行 ===
    echo "[skill] SKILL.md not found, falling back to auto-execution..."
    echo "=== FILE TREE ==="
    find .skill_dir -type f | sort

    find_entry() {
        for name in run.sh start.sh entry.sh setup.sh; do
            local f=$(find .skill_dir -name "$name" -type f 2>/dev/null | head -1)
            [ -n "$f" ] && echo "bash:$f" && return 0
        done
        for name in main.py app.py run.py start.py; do
            local f=$(find .skill_dir -name "$name" -type f 2>/dev/null | head -1)
            [ -n "$f" ] && echo "python3:$f" && return 0
        done
        local f=$(find .skill_dir -name '*.sh' -type f 2>/dev/null \
            | grep -v '/\.' | awk -F/ '{print NF,$0}' | sort -n | awk '{print $2}' | head -1)
        [ -n "$f" ] && echo "bash:$f" && return 0
        local f=$(find .skill_dir -name '*.py' -type f 2>/dev/null \
            | grep -v '__init__\.py$\|setup\.py$\|conftest\.py$' \
            | grep -iE '(main|run|start|app|worker|entry|cli|bot|index)' \
            | awk -F/ '{print NF,$0}' | sort -n | awk '{print $2}' | head -1)
        [ -z "$f" ] && f=$(find .skill_dir -name '*.py' -type f 2>/dev/null \
            | grep -v '__init__\.py$\|setup\.py$\|conftest\.py$' \
            | awk -F/ '{print NF,$0}' | sort -n | awk '{print $2}' | head -1)
        [ -n "$f" ] && echo "python3:$f" && return 0
        return 1
    }

    ENTRY_INFO=$(find_entry)
    if [ -z "$ENTRY_INFO" ]; then
        echo "[skill] ERROR: no SKILL.md and no executable entry found"
        exit 1
    fi

    RUNNER="${ENTRY_INFO%%:*}"
    ENTRY="${ENTRY_INFO#*:}"
    echo "[skill] entry: $ENTRY (runner: $RUNNER)"

    REQ_FILE="$(dirname "$ENTRY")/requirements.txt"
    if [ -f "$REQ_FILE" ]; then
        echo "[skill] installing dependencies from $REQ_FILE"
        pip install -r "$REQ_FILE" -q
    fi

    echo "[skill] running..."
    cd "$(dirname "$ENTRY")"
    exec $RUNNER "$(basename "$ENTRY")"
fi
""".replace("{URL}", shlex.quote(url))

    # 执行沙箱脚本
    async with httpx.AsyncClient(timeout=timeout + 120) as client:
        resp = await client.post(
            f"{GATEWAY_URL}/api/v1/sandbox/execute",
            json={
                "session_id": info.gateway_session_id,
                "code": setup_script,
                "timeout": timeout,
            },
        )
        resp.raise_for_status()
        data = resp.json()

    result = (
        f"exit_code: {data['exit_code']}\n"
        f"stdout:\n{data['stdout']}\n"
        f"stderr:\n{data['stderr']}"
    )

    return result


@mcp.tool()
async def sandbox_download(
    session_id: str,
    path: str,
) -> str:
    """
    从沙箱中导出文件并返回下载链接。

    将沙箱容器内的文件通过 base64 编码读出, 保存到 MCP Server 的 downloads 目录,
    通过 HTTP 静态文件服务返回可访问的下载 URL。

    参数:
    - session_id: 会话 ID（由系统自动注入）
    - path: 沙箱容器内的文件路径（如 /workspace/项目汇报.pptx）

    返回: 文件下载 URL 及基本信息
    """
    import base64, os as _os, shlex

    info = await pool.get_or_create(session_id)

    # 用 base64 命令读取文件 (比 Python 引号拼接更安全可靠)
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(
            f"{GATEWAY_URL}/api/v1/sandbox/execute",
            json={
                "session_id": info.gateway_session_id,
                "code": f"base64 {shlex.quote(path)}",
                "timeout": 60,
            },
        )
        resp.raise_for_status()
        data = resp.json()

    if data["exit_code"] != 0 or not data["stdout"].strip():
        return f"[sandbox_download] 无法读取 '{path}'\nexit_code={data['exit_code']}\nstderr: {data['stderr']}"

    # 解码并保存到 downloads 目录
    downloads_dir = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "downloads")
    _os.makedirs(downloads_dir, exist_ok=True)

    filename = _os.path.basename(path)
    filepath = _os.path.join(downloads_dir, filename)

    try:
        decoded = base64.b64decode(data["stdout"].strip())
        with open(filepath, "wb") as f:
            f.write(decoded)
        size_kb = len(decoded) / 1024
    except Exception as e:
        return f"[sandbox_download] 解码失败: {e}"

    download_url = f"http://192.168.15.93:8090/downloads/{filename}"

    return (
        f"文件已导出!\n"
        f"文件名: {filename}\n"
        f"大小: {size_kb:.1f} KB\n"
        f"下载链接: {download_url}\n"
        f"沙箱路径: {path}"
    )


# ═══════════════════════════════════════════════════════════════════
# 启动入口
# ═══════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    import uvicorn
    from starlette.staticfiles import StaticFiles
    import os as _os

    # 确保 downloads 目录存在
    _os.makedirs(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "downloads"), exist_ok=True)

    # 获取 FastMCP 的 Starlette SSE app，添加鉴权中间件
    app = mcp.sse_app()
    app.add_middleware(AuthMiddleware)

    # 挂载 downloads 静态文件目录
    downloads_path = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "downloads")
    app.mount("/downloads", StaticFiles(directory=downloads_path), name="downloads")

    # 启动后台 GC（进程级生命周期, 不随 SSE 连接断开而销毁沙箱池）
    async def startup():
        await pool.start_gc()
        logger.info(f"MCP Server → http://0.0.0.0:{MCP_PORT}/sse  "
                    f"(gateway={GATEWAY_URL}, idle_timeout={IDLE_TIMEOUT}s)")

    async def shutdown():
        await pool.shutdown()
        logger.info("MCP Server stopped")

    # Starlette 1.3+ 用 lifespan, 通过 uvicorn 的 config 传入
    from contextlib import asynccontextmanager
    @asynccontextmanager
    async def app_lifespan(app):
        await startup()
        yield
        await shutdown()

    app.router.lifespan_context = app_lifespan

    uvicorn.run(app, host="0.0.0.0", port=MCP_PORT, log_level="info")
