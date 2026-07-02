# OpenHands 沙箱集成架构文档

> **最后更新**: 2026-06-16 (网关改进轮)

## 当前进度

```
✅ 第一步：POC 底层机制验证                  (2026-06-15 完成)
✅ 第二步：Jenius 沙箱调度网关                (2026-06-16 完成)
✅ 第二步加固：容量控制 + timeout 修复 + Bug 修复 (2026-06-16 完成)
⬜ 第三步：对接 Jenius (LangChain Tool)
⬜ 第四步：企业级加固上线
```

### 第二步加固改进内容 (2026-06-16)

基于 [CAPACITY_CONTROL_PLAN.md](CAPACITY_CONTROL_PLAN.md) 和 [INTEGRATION_PLAN.md](INTEGRATION_PLAN.md) 的发现：

| 改进项 | 说明 |
|--------|------|
| 容量控制 | `asyncio.Semaphore` 限制 max_sessions=20，超限排队 30s 后返回 503 |
| Timeout 修复 | `command_timeout` 60→180s，不再静默截断用户 timeout，大包安装正常 |
| 端口分配安全 | `_allocate_port()` 跳过已占用端口，避免冲突 |
| stdout/stderr 去重 Bug | 移除 `s not in stdout_parts` 检查，合法重复输出不再丢失 |

### 网关测试结果 (2026-06-16 改进后重测)

```
POST /session                          → sandbox-xxx, status="running"                        ✅
POST /execute (python3 sum 1..100)     → exit_code=0, stdout="5050"                           ✅
POST /execute (uname -a)               → exit_code=0, Linux x86_64, Python 3.13.14             ✅
POST /execute (pip --version)          → exit_code=0, pip 26.1.2                               ✅
POST /execute (curl pypi.org)          → exit_code=0, HTTP/2 200 (外网可达)                     ✅
POST /execute (pip install requests)   → exit_code=0, timeout=180 生效 🆕                      ✅
POST /execute (import requests)        → exit_code=0, "requests 2.34.2" (跨调用持久化)         ✅
POST /execute (echo > file / cat file) → exit_code=0, "hello from sandbox" (文件持久化)        ✅
DELETE /session/{id}                   → status="terminated" + Semaphore 释放 🆕               ✅
GET /health                            → {"status":"ok","active_sessions":0}                  ✅
容量满 503                              → "CAPACITY_FULL", "服务器繁忙，请稍后再试" 🆕           ✅ (代码就绪)
GC 后台任务                             → 60s 扫描, 30min 空闲回收, 走 destroy_session 释放槽位 ✅
```

### 项目文件结构

```
sandbox/
├── poc_sandbox.py              # 第一步 POC 脚本
├── ARCHITECTURE.md              # 本文档（架构、进度、测试结果）
├── INTEGRATION_PLAN.md          # 第三步对接 Jenius 方案
├── CAPACITY_CONTROL_PLAN.md     # 容量控制方案（已实现）
├── CLAUDE.md                    # Claude Code 项目指引
├── gateway/
│   ├── main.py                  # FastAPI 入口 (5 端点 + 503 容量满处理)
│   ├── sandbox_manager.py       # Docker 容器 + Semaphore 容量控制 + REST 协议
│   ├── models.py                # Pydantic 模型 (含 CapacityErrorResponse)
│   ├── config.py                # 集中配置 (含 max_sessions, command_timeout=180)
│   ├── gc.py                    # GC 后台任务 (走 destroy_session 释放槽位)
│   ├── requirements.txt         # fastapi, uvicorn, docker, httpx, pydantic-settings
│   └── README.md                # 网关启动和 API 文档
└── venv/                        # Python 虚拟环境
```

### 网关启动方式

```bash
cd ~/fh/project/sandbox
source venv/bin/activate
uvicorn gateway.main:app --host 0.0.0.0 --port 8080
# ⚠ 不要加 --reload（有状态服务，reload 会清空内存中的 session）
# ⚠ 需要用有 docker 组的用户启动（su - $USER 后的 shell）
```

---

## 第一步回顾：POC 在跑什么

```
poc_sandbox.py
  └─ DockerWorkspace(server_image="ghcr.io/openhands/agent-server:latest-python")
       ├── docker run -d --name agent-server-xxx -p 8010:8000 ghcr.io/...
       │     └── 容器内启动 FastAPI Action Execution Server（监听 8000）
       ├── 宿主机 8010 → 容器 8000 端口映射
       └── execute_command("ls -la")
             ├── POST http://localhost:8010/api/bash/start_bash_command
             │     └── 返回 command_id
             └── GET  http://localhost:8010/api/bash/bash_events/search
                   └── ?command_id__eq=<id>&kind__eq=BashOutput（轮询直到拿满输出）
```

**实际协议是异步的**：发起命令 → 获得 command_id → 轮询事件流拿 BashOutput → 拼接成完整输出。

一句话：**DockerWorkspace 帮你做了两件事 —— 管理容器生命周期 + 封装 REST 调用**。`execute_command` 本质就是 HTTP POST + 事件轮询。

---

## 全局：4 步架构全景图

```
┌─────────────────────────────────────────────────────────────┐
│  第三步：Jenius 平台 (LangGraph/LangChain)                    │
│                                                             │
│  ┌──────────┐    ┌──────────────────┐    ┌───────────────┐  │
│  │ System   │    │  Tool 封装        │    │ 状态管理       │  │
│  │ Prompt   │    │  @tool("sandbox") │    │  session_id    │  │
│  │ "你有持  │    │  def execute(     │    │  随对话生命周期 │  │
│  │  久化环  │    │    code,          │    │  注入到上下文   │  │
│  │  境..."  │    │    session_id     │    │                │  │
│  └──────────┘    └───────┬──────────┘    └───────────────┘  │
│                          │                                   │
└──────────────────────────┼───────────────────────────────────┘
                           │ HTTP POST
                           ▼
┌─────────────────────────────────────────────────────────────┐
│  第二步：Jenius 沙箱调度网关 (核心研发工作)                    │
│                                                             │
│  POST /api/v1/sandbox/session     → 创建容器，返回 session_id│
│  POST /api/v1/sandbox/execute     → 在容器中执行代码         │
│  DELETE /api/v1/sandbox/session/  → 销毁容器                 │
│                                                             │
│  ┌───────────┐  ┌───────────┐  ┌───────────┐               │
│  │ GC 回收器  │  │ 资源配额   │  │ 网络控制   │               │
│  │ 30min无动作│  │ 512M/1核  │  │ --network  │               │
│  │ → 强杀     │  │ 禁止挂载  │  │  none      │               │
│  └───────────┘  └───────────┘  └───────────┘               │
│                          │                                   │
│          调用 Docker SDK 或直接 HTTP                         │
│                          │                                   │
└──────────────────────────┼───────────────────────────────────┘
                           │
                           ▼
┌─────────────────────────────────────────────────────────────┐
│  第一步：OpenHands 沙箱（POC 阶段 ← 当前所处）               │
│                                                             │
│  Docker 容器 (agent-server:latest-python)                    │
│  ┌─────────────────────────────────────────────────┐        │
│  │  FastAPI Action Execution Server (:8000)         │        │
│  │  ┌──────────┐ ┌──────────┐ ┌──────────────────┐ │        │
│  │  │ Bash     │ │ Jupyter  │ │ 文件系统          │ │        │
│  │  │ Shell    │ │ IPython  │ │ /workspace        │ │        │
│  │  └──────────┘ └──────────┘ └──────────────────┘ │        │
│  └─────────────────────────────────────────────────┘        │
└─────────────────────────────────────────────────────────────┘
```

---

## 关键工程洞察

### 1. 为什么第一步 POC 至关重要

DockerWorkspace 暴露给我们的就是网关最终要实现的协议。POC 跑通后，网关开发本质上就是**把 `DockerWorkspace` 做的事情翻译成你自己的 REST API**：

| DockerWorkspace 做的事 | 你的网关 API |
|---|---|
| `docker run -d ... agent-server` | `POST /api/v1/sandbox/session` |
| `workspace.execute_command(cmd)` | `POST /api/v1/sandbox/execute` |
| `with` 块结束时 `docker rm -f` | `DELETE /api/v1/sandbox/session/{id}` |

### 2. 架构解耦的关键点

网关是**唯一的换插点**：

```
Jenius Agent 层  ←──（完全不变）──→  沙箱调度网关  ←──（唯一替换点）──→  底层运行时
                                                           ├── OpenHands（当前）
                                                           ├── Piston（轻量替代）
                                                           └── E2B（商业方案）
```

底层引擎怎么换，Jenius 层无感知。网关面对上层暴露的是 "执行命令并返回结果"，面对下层调用的是各引擎的容器 API。

### 3. 网关开发可参考的源码路径

POC 跑完后，DockerWorkspace 的源码（已在 venv 里）是网关开发的最佳参考：

- **容器管理**: `venv/lib/python3.13/site-packages/openhands/workspace/docker/workspace.py`
  - 核心方法：`_start_container()` — 镜像拉取、端口映射、容器启动
- **REST 通信**: `venv/lib/python3.13/site-packages/openhands/sdk/workspace/client.py`
  - 核心方法：`execute_command()` — 发送 HTTP POST 到容器
- **容器内协议**: FastAPI `/execute_action` 端点
  - 请求格式：`{"action": {"action": "run", "args": {"command": "..."}}}`
  - 响应格式：`{"observation": {"exit_code": 0, "content": "..."}}`

### 4. 当前 POC 验证的 5 个东西

| # | 验证点 | 对应网关需求 |
|---|---|---|
| 1 | 容器成功拉起 | `POST /session` 能返回 session_id |
| 2 | 命令执行返回正确 stdout | `POST /execute` 核心功能 |
| 3 | Python 环境就绪 | 沙箱预装依赖能力 |
| 4 | 文件跨命令持久化 | 有状态 —— 同 session 内环境保持 |
| 5 | 容器自动清理 | GC 回收机制基础 |

---

## 后续路线图

```
✅ 第一步：POC 跑通                    (2026-06-15)
✅ 第二步：写网关                      (2026-06-16)
  │   ├─ FastAPI 3 端点               ✅
  │   ├─ Docker SDK 容器管理           ✅
  │   ├─ 容器内异步协议封装             ✅
  │   ├─ GC 后台任务                   ✅
  │   ├─ 资源配额 + 安全配置            ✅
  │   ├─ 容量控制 (Semaphore + 503) 🆕 ✅ (2026-06-16)
  │   ├─ Timeout 修复 (60→180)     🆕 ✅ (2026-06-16)
  │   └─ 端口分配 + 去重 Bug 修复  🆕 ✅ (2026-06-16)
  │
  ▼
⬜ 第三步：对接 Jenius
  ├─ 写 LangChain Tool（@tool 装饰器 + session_id 注入）
  ├─ 调整 System Prompt
  └─ 预计 1 天
  │
  ▼
⬜ 第四步：加固上线
  └─ iptables 外网隔离、审计日志、Redis 持久化 session
```

---

## 开发中的踩坑记录

### 1. Docker 权限
- `docker` 组需要 `sudo usermod -aG docker $USER` 后重新登录才能生效
- `newgrp docker` 只对子 shell 生效，不影响当前 shell
- 网关进程必须在有 docker 组的 shell 中启动

### 2. uvicorn `--reload` 不适合有状态服务
- `--reload` 模式会在文件变更时重启进程，内存中所有 session 丢失
- 生产/测试环境必须用 `--reload` 之外的常态运行

### 3. `network_mode: "none"` 会破坏端口映射
- Docker 的 `--network none` 禁止容器访问任何网络，同时也禁用了端口映射
- 宿主机无法通过 `127.0.0.1:port` 访问容器内服务
- 网络隔离应在上层通过 iptables/防火墙实现

### 4. `read_only_rootfs: True` 可能导致容器启动失败
- 容器内 Agent Server 需要写 `/tmp`、日志目录等
- 根文件系统只读需配合 volume mount 使用

### 5. 容器内 API 响应格式与预期不符
- **预期**：`[{"content": "...", "exit_code": 0}]` 或单个 `/execute_action` 同步端点
- **实际**：`{"items": [{"stdout": "...", "stderr": null, "exit_code": 0}], "next_page_id": null}`
- 字段名是 `stdout`/`stderr` 不是 `content`，外层包了 `items` 对象

---

## POC 结果 (2026-06-15)

✅ **全部通过**：

| # | 验证点 | 结果 |
|---|--------|------|
| 1 | 容器成功拉起 | ✅ `docker run` 启动，健康检查返回 200 |
| 2 | 命令执行返回正确 stdout | ✅ `uname -a && pwd && whoami` → exit_code=0 |
| 3 | Python 环境就绪 | ✅ Python 3.13.14 (GCC 14.2.0) |
| 4 | 文件跨命令持久化 | ✅ 步骤3写入 `/tmp/poc_test.txt`，步骤4读取成功 |
| 5 | 容器自动清理 | ✅ `with` 块结束 → `docker stop` 自动回收 |

使用的镜像：`ghcr.io/openhands/agent-server:latest-python` (Digest: sha256:21f9f6ce...)
SDK 版本：宿主机 v1.28.1，容器内 v1.28.0
Docker：29.1.3 on linux/x86_64

---

## 容器内真实 REST API 协议（网关实测确认）

与最初猜测的单次 `/execute_action` 不同，实际是**异步启动 + 事件轮询**模式。

### 1. 健康检查

```bash
curl http://localhost:8011/health
# → 200 OK
```

### 2. 执行命令（两步异步）

**第一步：发起命令**
```bash
POST /api/bash/start_bash_command
Content-Type: application/json
{"command": "echo hello"}

# → {"command_id": "60824fce..."}
```

**第二步：轮询结果**
```bash
GET /api/bash/bash_events/search?command_id__eq=<id>&kind__eq=BashOutput&sort_order=TIMESTAMP&limit=100

# → {
#     "items": [
#       {
#         "id": "d70a59a1...",
#         "timestamp": "2026-06-16T01:14:28Z",
#         "command_id": "beb6c8c8...",
#         "order": 0,
#         "exit_code": 0,
#         "stdout": "hello\n",
#         "stderr": null,
#         "kind": "BashOutput"
#       }
#     ],
#     "next_page_id": null
#   }
```

轮询到 `exit_code != null` 表示命令执行完毕。

### 3. 网关封装的核心逻辑（sandbox_manager.py）

```python
async def execute(session_id, code, timeout=60):
    # 1. POST /api/bash/start_bash_command → 拿 command_id
    # 2. 轮询 GET /api/bash/bash_events/search → 收集 stdout/stderr
    # 3. 检测最后一条 event.exit_code != None → 执行完毕
    # 4. 返回 {"exit_code": 0, "stdout": "...", "stderr": "..."}
```

用户视角是同步的（一个 HTTP 请求拿到完整结果），网关内部处理异步轮询。

## 网关当前配置

```python
# config.py 中的默认值（可通过环境变量 SANDBOX_GW_* 覆盖）
sandbox_image        = "ghcr.io/openhands/agent-server:latest-python"
host_port_start      = 8011
host_port_end        = 8100
max_memory           = "512m"
max_cpu              = 1.0
network_mode         = "bridge"     # none 会破坏端口映射

# 容量控制 (🆕 2026-06-16)
max_sessions         = 20           # 最大并发沙箱数
capacity_wait_timeout = 30          # 满时排队最长秒数，超时 503

# 超时
command_timeout      = 180          # 硬上限 (🆕 60→180)，numpy 等大包安装需要
poll_interval        = 0.1          # 轮询间隔

# GC
gc_interval          = 60s
idle_timeout         = 1800s        # 30 分钟
```

## 网关 API 契约（已实现）

```python
# 创建会话
POST /api/v1/sandbox/session
  Request:  {}  # 或 {"language": "python"}
  Response: {"session_id": "uuid-xxxx", "status": "running"}

# 执行代码
POST /api/v1/sandbox/execute
  Request:  {"session_id": "uuid-xxxx", "code": "print('hello')"}
  Response: {"exit_code": 0, "stdout": "hello\n", "stderr": ""}

# 销毁会话
DELETE /api/v1/sandbox/session/{session_id}
  Response: {"session_id": "uuid-xxxx", "status": "terminated"}
```

## LangChain Tool 封装（第三步预览）

```python
from langchain_core.tools import tool
import requests

GATEWAY_URL = "http://sandbox-gateway/api/v1/sandbox"

@tool("stateful_code_sandbox")
def stateful_code_sandbox(code: str, session_id: str) -> str:
    """
    Jenius 的有状态代码沙箱。
    前一步定义的变量、创建的文件在同一次交互中会一直保留。
    pip install 安装的库在后续步骤中可直接使用。
    """
    response = requests.post(
        f"{GATEWAY_URL}/execute",
        json={"session_id": session_id, "code": code}
    )
    result = response.json()
    return f"exit_code={result['exit_code']}\nstdout:\n{result['stdout']}\nstderr:\n{result['stderr']}"

# 在 LangGraph 状态中维护 session_id
# 用户打开对话 → POST /session 获取 session_id → 注入到 graph state
# AI 每次调用工具都带上同一个 session_id
# 对话结束 → DELETE /session/{id}
```

## System Prompt 补充

```
你现在拥有一个持久化的代码执行环境（stateful sandbox）。
- 你可以分步骤执行任务，前一步的变量、文件、安装的库在后续步骤中均保持可用。
- 如果遇到 ImportError，先执行 pip install xxx 安装缺失的库，再运行代码。
- 不要在每次调用时重新安装已有依赖，先用 import 检查是否已安装。
- 编写文件后，可以在后续步骤中读取和修改它们。
```
