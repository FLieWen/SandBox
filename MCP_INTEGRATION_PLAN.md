<!-- 入参是skill的根目录地址 -->
<!-- 一句话三条命令同时执行不要调三次沙箱 -->
<!-- 如果mcp跑的时间比较长，返回的时候有异步返回的机制吗 -->
<!-- skill加载  分段上传 -->

# 沙箱网关 MCP 化 + 服务器迁移 实施方案

> 2026-06-17 | 所有设计决策已确认

---

## 一、设计决策（已确认）

| # | 决策点 | 选择 | 理由 |
|---|--------|------|------|
| 1 | MCP 框架 | **FastMCP** | 快速开发，代码量少，维护简单 |
| 2 | Transport | **SSE** | Chatchat 与沙箱在不同服务器，需要跨网络；langgraph-chatchat 已支持 SSE |
| 3 | 网关绑定 | `127.0.0.1:8080` | 网关不对外暴露 |
| 4 | MCP Server 绑定 | `0.0.0.0:8090` | 供 Chatchat 跨服务器访问 |
| 5 | 鉴权 | **Token 鉴权** | MCP Server 验证 Token，防止未授权访问 |
| 6 | 沙箱复用 | **同 session_id 共享** | 同一个对话框的多轮对话复用同一个 Docker 容器（有状态交互的核心需求） |
| 7 | 生命周期 | **业务层 session_id + GC** | 不依赖 MCP 网络 session；MCP Server 维护沙箱池，30 分钟闲置自动销毁 |

---

## 二、架构全景图

```
┌────────────────────────────────────────────────────────────────────┐
│  服务器 B: langgraph-chatchat                                       │
│                                                                     │
│  ┌──────────────────────────────────────────────────────────────┐  │
│  │  MultiServerMCPClient                                        │  │
│  │  ┌────────────────────────────────────────────────────────┐  │  │
│  │  │  sandbox session (SSE)              Token: sk-xxx       │  │  │
│  │  │  ┌──────────────────────────────────────────────────┐  │  │  │
│  │  │  │  MCP Tool Interceptor                            │  │  │  │
│  │  │  │  自动注入 thread_id → session_id 参数              │  │  │  │
│  │  │  └──────────────────────────────────────────────────┘  │  │  │
│  │  └────────────────────────────────────────────────────────┘  │  │
│  └──────────────────────────────────────────────────────────────┘  │
│       │ SSE (跨服务器)                                              │
└───────┼──────────────────────────────────────────────────────────────┘
        │
        ▼
┌───────────────────────────────────────────────────────────────────────┐
│  服务器 A: Sandbox MCP Server (新增)                                   │
│                                                                       │
│  FastMCP (0.0.0.0:8090)                                               │
│  ┌─────────────────────────────────────────────────────────────────┐ │
│  │  Token 鉴权中间件                                                 │ │
│  │  Authorization: Bearer sk-sandbox-xxx                            │ │
│  └─────────────────────────────────────────────────────────────────┘ │
│  ┌─────────────────────────────────────────────────────────────────┐ │
│  │  SandboxPool                                                     │ │
│  │  _sandboxes: dict[str, SandboxInfo]                              │ │
│  │  ┌────────────┬────────────┬────────────┐                        │ │
│  │  │ thread-001 │ thread-002 │ thread-003 │  ...                   │ │
│  │  │ → sandbox  │ → sandbox  │ → sandbox  │                        │ │
│  │  │   -abc123  │   -def456  │   -ghi789  │                        │ │
│  │  │ idle: 12s  │ idle: 5m   │ idle: 45m  │ → GC 回收              │ │
│  │  └────────────┴────────────┴────────────┘                        │ │
│  │                                                                  │ │
│  │  Tool: sandbox_execute(session_id, code, timeout)                 │ │
│  │  GC: 每 60s 扫描，闲置 > 30min 自动销毁                            │ │
│  └─────────────────────────────────────────────────────────────────┘ │
│       │ HTTP (localhost)                                              │
│       ▼                                                              │
│  ┌─────────────────────────────────────────────────────────────────┐ │
│  │  Sandbox Gateway (现有，127.0.0.1:8080)                           │ │
│  │  POST /session | POST /execute | DELETE /session/{id}            │ │
│  │  Semaphore(20) | GC 1800s | command_timeout=180s                 │ │
│  └─────────────────────────────────────────────────────────────────┘ │
│       │ Docker SDK                                                    │
│       ▼                                                              │
│  ┌─────────────────────────────────────────────────────────────────┐ │
│  │  agent-server 容器 (Python 3.13 + Bash Shell)                     │ │
│  │  512M / 1 CPU / bridge network                                   │ │
│  └─────────────────────────────────────────────────────────────────┘ │
└───────────────────────────────────────────────────────────────────────┘
```

**数据流（一次对话中的两次工具调用）：**

```
第 1 轮: LLM 调用 sandbox_execute(session_id="thread-001", code="pip install numpy")
  → MCP Server: _sandboxes["thread-001"] 不存在
  → POST /session → 创建容器 → 存入 _sandboxes["thread-001"]
  → POST /execute → pip install numpy → 返回结果
  → 更新 last_active_at

第 2 轮: LLM 调用 sandbox_execute(session_id="thread-001", code="python3 -c 'import numpy; print(numpy.__version__)'")
  → MCP Server: _sandboxes["thread-001"] 已存在，复用！
  → POST /execute → import numpy → 返回 "2.4.6"
  → 更新 last_active_at

(30 分钟后无操作)
  → GC 扫描: _sandboxes["thread-001"].idle_seconds > 1800
  → DELETE /session/thread-001 → 销毁容器
```

---

## 三、项目迁移到服务器

### 3.1 需要迁移的文件

```
sandbox/
├── gateway/                      # === 现有代码，直接迁移 ===
│   ├── main.py
│   ├── sandbox_manager.py
│   ├── models.py
│   ├── config.py
│   ├── gc.py
│   ├── __init__.py
│   └── requirements.txt
├── mcp_server/                   # === 新增 ===
│   ├── __init__.py
│   ├── server.py                 # FastMCP Server 主程序
│   └── requirements.txt
├── .env                          # Token 等敏感配置
└── deploy/
    ├── sandbox-gateway.service   # systemd: 网关
    └── sandbox-mcp.service       # systemd: MCP Server
```

### 3.2 迁移步骤

```bash
# === 本地：打包 ===
cd ~/fh/project
tar czf sandbox-deploy.tar.gz \
  sandbox/gateway/ \
  sandbox/mcp_server/ \
  sandbox/.env

scp sandbox-deploy.tar.gz user@目标服务器:/opt/

# === 目标服务器：部署 ===
cd /opt
tar xzf sandbox-deploy.tar.gz
cd sandbox

# 虚拟环境
python3 -m venv venv
source venv/bin/activate
pip install -r gateway/requirements.txt
pip install -r mcp_server/requirements.txt

# 验证 Docker
docker ps

# 安装 systemd 服务
sudo cp deploy/sandbox-gateway.service /etc/systemd/system/
sudo cp deploy/sandbox-mcp.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now sandbox-gateway sandbox-mcp
```

### 3.3 systemd 服务文件

```ini
# sandbox-gateway.service — 网关（只监听 localhost）
[Unit]
Description=Sandbox Gateway
After=docker.service
Requires=docker.service

[Service]
Type=simple
User=sandbox
WorkingDirectory=/opt/sandbox
EnvironmentFile=/opt/sandbox/.env
ExecStart=/opt/sandbox/venv/bin/uvicorn gateway.main:app --host 127.0.0.1 --port 8080
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```ini
# sandbox-mcp.service — MCP Server（对外暴露）
[Unit]
Description=Sandbox MCP Server
After=sandbox-gateway.service
Requires=sandbox-gateway.service

[Service]
Type=simple
User=sandbox
WorkingDirectory=/opt/sandbox
EnvironmentFile=/opt/sandbox/.env
ExecStart=/opt/sandbox/venv/bin/python -m mcp_server.server
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

---

## 四、MCP Server 实现

### 4.1 `mcp_server/server.py` — 完整设计

```python
"""
沙箱 MCP Server (FastMCP + SSE)

核心设计:
- 业务层 session_id 管理沙箱生命周期（不依赖 MCP 网络 session）
- 沙箱池: dict[session_id → SandboxInfo]
- 同 session_id 复用容器（多轮对话共享有状态环境）
- 后台 GC: 30 分钟闲置自动销毁
- Token 鉴权: SSE 端点验证 Authorization header
"""
import os
import time
import asyncio
import logging
from dataclasses import dataclass, field
from typing import Optional

import httpx
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import Response

# ── 配置 ──
GATEWAY_URL = os.getenv("SANDBOX_GATEWAY_URL", "http://127.0.0.1:8080")
MCP_AUTH_TOKEN = os.getenv("SANDBOX_MCP_TOKEN", "sk-sandbox-default-change-me")
GC_INTERVAL = int(os.getenv("SANDBOX_MCP_GC_INTERVAL", "60"))        # GC 扫描间隔（秒）
IDLE_TIMEOUT = int(os.getenv("SANDBOX_MCP_IDLE_TIMEOUT", "1800"))    # 闲置超时（秒），默认 30 分钟
MAX_SANDBOXES = int(os.getenv("SANDBOX_MCP_MAX_SANDBOXES", "50"))    # 沙箱池上限

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("sandbox.mcp")


# ── 数据结构 ──
@dataclass
class SandboxInfo:
    gateway_session_id: str      # 网关返回的 session_id，如 "sandbox-abc123"
    created_at: float
    last_active_at: float

    def touch(self):
        self.last_active_at = time.time()

    @property
    def idle_seconds(self) -> float:
        return time.time() - self.last_active_at


# ── 沙箱池 ──
class SandboxPool:
    """管理 session_id → 网关沙箱的映射，含 GC"""

    def __init__(self):
        self._sandboxes: dict[str, SandboxInfo] = {}
        self._lock = asyncio.Lock()
        self._gc_task: Optional[asyncio.Task] = None

    async def get_or_create(self, session_id: str) -> SandboxInfo:
        """获取已有沙箱，或创建新的"""
        async with self._lock:
            if session_id in self._sandboxes:
                info = self._sandboxes[session_id]
                info.touch()
                logger.info(f"[Pool] Reusing sandbox for {session_id}: {info.gateway_session_id} "
                            f"(active={len(self._sandboxes)})")
                return info

            # 容量检查
            if len(self._sandboxes) >= MAX_SANDBOXES:
                raise RuntimeError(f"Sandbox pool full ({MAX_SANDBOXES} max)")

            # 创建新沙箱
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
            self._sandboxes[session_id] = info
            logger.info(f"[Pool] Created sandbox for {session_id}: {gsid} "
                        f"(active={len(self._sandboxes)})")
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
                logger.info(f"[Pool] Destroyed {session_id} → {info.gateway_session_id}")
            except Exception as e:
                logger.warning(f"[Pool] Destroy error for {session_id}: {e}")
        return True

    async def gc(self) -> int:
        """回收闲置超时的沙箱"""
        now = time.time()
        to_kill = [
            sid for sid, info in self._sandboxes.items()
            if (now - info.last_active_at) > IDLE_TIMEOUT
        ]
        for sid in to_kill:
            logger.info(f"[GC] Idle timeout: {sid} (idle={self._sandboxes[sid].idle_seconds:.0f}s)")
            await self.destroy(sid)
        if to_kill:
            logger.info(f"[GC] Reclaimed {len(to_kill)} sandboxes (remaining={len(self._sandboxes)})")
        return len(to_kill)

    async def start_gc(self):
        """启动后台 GC 任务"""
        async def loop():
            while True:
                await asyncio.sleep(GC_INTERVAL)
                try:
                    await self.gc()
                except Exception:
                    logger.exception("[GC] Error during GC scan")
        self._gc_task = asyncio.create_task(loop())
        logger.info(f"[GC] Started (interval={GC_INTERVAL}s, timeout={IDLE_TIMEOUT}s, "
                    f"max={MAX_SANDBOXES})")

    async def stop_gc(self):
        if self._gc_task:
            self._gc_task.cancel()
            try:
                await self._gc_task
            except asyncio.CancelledError:
                pass

    async def shutdown(self):
        """销毁所有沙箱"""
        await self.stop_gc()
        for sid in list(self._sandboxes.keys()):
            await self.destroy(sid)


# ── Token 鉴权 ──
async def auth_middleware(request: Request, call_next):
    """SSE 端点 Token 鉴权"""
    # 只在 SSE 端点鉴权（health 等可以放开）
    if request.url.path in ("/sse", "/messages"):
        auth = request.headers.get("Authorization", "")
        expected = f"Bearer {MCP_AUTH_TOKEN}"
        if auth != expected:
            return Response(status_code=401, content="Unauthorized")
    return await call_next(request)


# ── FastMCP 应用 ──
mcp = FastMCP(
    "Sandbox Code Executor",
    description="有状态代码沙箱 —— Bash Shell 环境，支持 pip install 和 Python 执行",
)

pool = SandboxPool()


@mcp.tool()
async def sandbox_execute(
    session_id: str,
    code: str,
    timeout: int = 60,
) -> str:
    """
    在持久化有状态代码沙箱（Bash Shell 环境）中执行命令。

    同一个 session_id 的多次调用共享同一个容器环境：
    - pip install 的库在后续调用中可直接 import
    - 创建的变量和文件持续存在
    - 30 分钟无操作后容器自动回收

    **关键规则：**
    - Python 单行：python3 -c "print(sum(range(1, 101)))"
    - Python 多行：python3 << 'EOF'
        import numpy as np
        print(np.__version__)
        EOF
    - Shell 命令：pip install requests / ls -la / cat file.txt
    - 遇到 ImportError 时先 pip install <包名>
    - 安装大包（numpy）时传入 timeout=180

    参数:
    - session_id: 会话 ID（由系统自动注入，同一对话保持不变）
    - code: 要执行的命令
    - timeout: 超时秒数（默认 60，大包安装建议 180）

    返回: exit_code / stdout / stderr
    """
    info = await pool.get_or_create(session_id)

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
        data = resp.json()

    result = (
        f"exit_code: {data['exit_code']}\n"
        f"stdout:\n{data['stdout']}\n"
        f"stderr:\n{data['stderr']}"
    )
    return result


# ── 启动 ──
if __name__ == "__main__":
    # 用 uvicorn 启动以实现 auth middleware
    import uvicorn
    from starlette.applications import Starlette
    from starlette.routing import Route, Mount

    async def startup():
        await pool.start_gc()
        logger.info(f"MCP Server starting on 0.0.0.0:8090")

    async def shutdown():
        await pool.shutdown()
        logger.info("MCP Server stopped")

    # FastMCP 提供了 SSE transport，用 Mount 挂载
    app = Starlette(
        routes=[
            Mount("/", app=mcp.sse_app()),           # SSE transport
        ],
        middleware=[auth_middleware],                 # Token 鉴权
        on_startup=[startup],
        on_shutdown=[shutdown],
    )

    uvicorn.run(app, host="0.0.0.0", port=8090)
```

### 4.2 `mcp_server/requirements.txt`

```
mcp>=1.0.0
fastmcp>=0.1.0
httpx>=0.28.0
uvicorn>=0.49.0
starlette>=0.45.0
```

### 4.3 `.env` 文件

```bash
# 沙箱网关地址
SANDBOX_GATEWAY_URL=http://127.0.0.1:8080

# MCP Server Token 鉴权
SANDBOX_MCP_TOKEN=sk-sandbox-xxxxxxxxxxxxxxxxxxxx

# 沙箱池配置
SANDBOX_MCP_GC_INTERVAL=60        # GC 扫描间隔（秒）
SANDBOX_MCP_IDLE_TIMEOUT=1800     # 闲置超时（秒，30分钟）
SANDBOX_MCP_MAX_SANDBOXES=50      # 沙箱池上限
```

---

## 五、对接 langgraph-chatchat

### 5.1 核心问题：session_id 如何注入

`sandbox_execute` 工具需要 `session_id` 参数，但 LLM 不知道当前对话的 thread_id。需要 **MCP Tool Call Interceptor** 自动注入。

langgraph-chatchat 已经有 `auth_header_interceptor`（在 `toolsearcher.py`），同样的机制可以用于注入 `session_id`。

### 5.2 Interceptor 实现（langgraph-chatchat 侧）

```python
# chatchat/server/agent/tools_factory/toolsearcher.py 中
# 新增 sandbox_session_id_interceptor

from contextvars import ContextVar

# 在 chat_routes.py 中设置的 contextvar
sandbox_thread_id: ContextVar[str | None] = ContextVar("sandbox_thread_id", default=None)


def sandbox_session_interceptor(request, handler):
    """
    MCP Tool Call Interceptor:
    自动将 thread_id 注入到 sandbox_execute 的 session_id 参数。
    """
    if request.tool_name == "sandbox_execute":
        tid = sandbox_thread_id.get()
        if tid and "session_id" not in request.arguments:
            request.arguments["session_id"] = tid
    return handler(request)
```

### 5.3 chat_routes.py 改动（最小化）

```python
# chat_routes.py 的 openai_stream_output() 中

from chatchat.server.agent.tools_factory.toolsearcher import sandbox_thread_id

# 在 graph.astream() 之前设置
sandbox_thread_id.set(body.thread_id)

try:
    async for mode, payload in graph.astream(...):
        ...
finally:
    sandbox_thread_id.set(None)
```

**langgraph-chatchat 改动汇总：**

| 文件 | 改动 | 行数 |
|------|------|------|
| `toolsearcher.py` | 新增 `sandbox_thread_id` ContextVar + `sandbox_session_interceptor` | +15 |
| `chat_routes.py` | graph.astream() 前后 set/clear contextvar | +3 |
| `mcp_conf` 表 | 插入一行 sandbox MCP Server 配置 | +1 SQL |
| prompt YAML | 追加沙箱使用指引 | +15 行 |

### 5.4 数据库配置

```sql
INSERT INTO mcp_conf (url, transport, name, is_use, kwargs)
VALUES (
    'http://<sandbox-server-ip>:8090/sse',
    'sse',
    'sandbox',
    1,
    '{"headers": {"Authorization": "Bearer sk-sandbox-xxxxxxxxxxxxxxxxxxxx"}}'
);
```

### 5.5 System Prompt

```yaml
# prompt_settings.yaml
jenius_prompts:
  tools_system_prompts: |
    ...现有内容...

    ## 代码执行环境

    你拥有一个持久化的有状态代码沙箱，调用 sandbox_execute 工具执行代码。
    沙箱底层是 Bash Shell 环境，同一个 session_id 内的多次调用共享环境。

    规则：
    - Python 单行: python3 -c "print(sum(range(1, 101)))"
    - Python 多行: python3 << 'EOF'\n...\nEOF
    - Shell 命令直接写: pip install xxx / ls / cat 等
    - 安装的库和创建的文件在同一会话中保持可用
    - 遇到 ImportError 先 pip install
    - 安装大包时传 timeout=180
    - 不要重复安装已有依赖
```

---

## 六、安全模型

```
外部请求 → MCP Server (0.0.0.0:8090)
              │
              ├─ Token 鉴权 (Authorization: Bearer sk-sandbox-xxx)
              │    └─ 失败 → 401 Unauthorized
              │
              ├─ SandboxPool: 最多 MAX_SANDBOXES 个沙箱
              │    └─ 超限 → RuntimeError
              │
              └─ 网关 (127.0.0.1:8080)
                   ├─ Semaphore(20) 容量控制
                   ├─ Cap drop + no_new_privileges
                   └─ 容器 512M / 1 CPU / bridge network
```

---

## 七、验证计划

### 7.1 MCP Server 独立测试

```bash
# 1. 启动网关
systemctl start sandbox-gateway

# 2. 启动 MCP Server
systemctl start sandbox-mcp

# 3. 测试 Token 鉴权
curl http://127.0.0.1:8090/sse
# → 401 Unauthorized

curl -H "Authorization: Bearer sk-sandbox-xxx" http://127.0.0.1:8090/sse
# → SSE stream (200)

# 4. MCP Inspector 调试
npx @modelcontextprotocol/inspector python -m mcp_server.server
```

### 7.2 端到端测试

```bash
# 在 langgraph-chatchat 服务器上:
# 1. 确保 mcp_conf 表已配置 sandbox MCP Server
# 2. 启动 Chatchat
# 3. 发消息: "帮我用 Python 计算 1 到 100 的和"
# 预期: AI 调用 sandbox_execute(session_id="<thread_id>", code="python3 -c \"print(sum(range(1,101)))\"")
#        → 返回 5050

# 4. 继续发: "现在 pip install requests 然后打印版本号"
# 预期: 同 session_id，复用容器 → pip install 成功 → import 成功
```

---

## 八、与直连 HTTP Tool 方案的最终对比

| 维度 | MCP 方案 (本文档) | 直连 HTTP Tool (原方案) |
|------|-------------------|------------------------|
| langgraph-chatchat 改动 | ~20 行（interceptor + contextvar） | ~80 行（新建 tool + 改 3 文件） |
| session_id 传递 | Interceptor 自动注入，LLM 无感知 | contextvars 手动传递 |
| 沙箱生命周期 | MCP Server 沙箱池 + GC | chat_routes.py finally 块 |
| 多轮对话复用 | ✅ 天然支持（同 session_id 复用） | ✅ 同 contextvar 生命周期 |
| 工具发现 | 自动（MCP list_tools） | 手动注册 + vectorize |
| 跨服务器 | ✅ SSE 标准协议 | ⚠️ 需处理 HTTP 超时/重试 |
| 鉴权 | ✅ Token (SSE header) | ❌ 网关无鉴权 |
| 运维 | +1 进程 (MCP Server) | 无额外进程 |
| 调试 | MCP Inspector 可视化 | curl |
