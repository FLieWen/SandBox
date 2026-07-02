# Jenius Sandbox Gateway

有状态 Docker 代码执行沙箱调度网关 —— 为 Jenius LLM 平台提供安全、隔离的代码执行环境。

A standalone service that manages Docker-based code execution sandboxes, sitting between the Jenius LLM platform (langgraph-chatchat) and OpenHands agent-server containers.

## 架构概览 / Architecture

```
Jenius LLM Agent  ──HTTP──▶  Sandbox Gateway (this repo)  ──Docker SDK──▶  OpenHands agent-server containers
```

网关是唯一的**换插点** —— 底层容器运行时 (OpenHands / Piston / E2B) 可替换，上层 LLM 平台无感知。

## 特性 / Features

- **有状态会话**: 同一 session 内变量、文件、pip 安装的包跨调用持久化
- **资源隔离**: 每个沙箱独立 Docker 容器，512MB 内存 / 1 CPU 限制
- **容量控制**: `asyncio.Semaphore` 限制最大 20 并发，超限排队后返回 503
- **自动回收**: 后台 GC 每 60 秒扫描，30 分钟无操作自动销毁
- **异步协议封装**: 将容器内异步 start + 事件轮询协议封装为同步 HTTP 响应
- **可配置**: 全部参数通过 `SANDBOX_GW_*` 环境变量覆盖

## 快速开始 / Quick Start

### 前置条件

- Python 3.10+
- Docker (需要 `docker` 组成员权限)

```bash
# 确保 docker 可用
docker ps
# 如果报 permission denied:
# sudo usermod -aG docker $USER
# 然后重新登录
```

### 安装 & 启动

```bash
cd ~/fh/project/sandbox

# 创建虚拟环境并安装依赖
python3 -m venv venv
source venv/bin/activate
pip install -r gateway/requirements.txt

# 启动网关 (⚠ 不要加 --reload)
uvicorn gateway.main:app --host 0.0.0.0 --port 8080
```

### 快速测试

```bash
# 健康检查
curl http://127.0.0.1:8080/health

# 创建沙箱会话
SID=$(curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/session \
  -H 'Content-Type: application/json' \
  -d '{"language":"python"}' | python3 -c "import sys,json;print(json.load(sys.stdin)['session_id'])")

echo "Session: $SID"

# 执行 Python 代码
curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/execute \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"'"$SID"'","code":"python3 -c \"print(sum(range(1,101)))\""}'
# → {"exit_code":0,"stdout":"5050\n","stderr":""}

# 验证有状态：安装依赖后跨调用使用
curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/execute \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"'"$SID"'","code":"pip install requests"}'

curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/execute \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"'"$SID"'","code":"python3 -c \"import requests; print(requests.__version__)\""}'

# 大包安装需增加超时
curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/execute \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"'"$SID"'","code":"pip install numpy","timeout":180}'

# 销毁会话
curl -s -X DELETE http://127.0.0.1:8080/api/v1/sandbox/session/$SID
```

## API 端点

| Method | Path | Purpose |
|--------|------|---------|
| `POST` | `/api/v1/sandbox/session` | 创建沙箱容器，返回 `session_id` |
| `POST` | `/api/v1/sandbox/execute` | 在指定 session 中执行代码 |
| `DELETE` | `/api/v1/sandbox/session/{id}` | 销毁容器，释放资源 |
| `GET` | `/api/v1/sandbox/sessions` | 列出活跃会话 (调试用) |
| `GET` | `/health` | 健康检查，返回活跃会话数 |

### 创建会话

```bash
POST /api/v1/sandbox/session
Content-Type: application/json

{"language": "python"}   # 可选，默认 python
```

Response:
```json
{
  "session_id": "sandbox-xxxxxxxx",
  "status": "running",
  "host_port": 8011,
  "created_at": "2026-07-02T10:00:00Z",
  "last_active_at": "2026-07-02T10:00:00Z"
}
```

### 执行代码

```bash
POST /api/v1/sandbox/execute
Content-Type: application/json

{
  "session_id": "sandbox-xxxxxxxx",
  "code": "python3 -c \"print('hello')\"",
  "timeout": 60            # 可选，默认 180
}
```

Response:
```json
{
  "session_id": "sandbox-xxxxxxxx",
  "exit_code": 0,
  "stdout": "hello\n",
  "stderr": ""
}
```

> ⚠️ **重要**: 容器内运行的是 bash shell，Python 代码必须用 `python3 -c "..."` 包裹或使用 heredoc。

### 销毁会话

```bash
DELETE /api/v1/sandbox/session/{session_id}
```

Response:
```json
{"session_id": "sandbox-xxxxxxxx", "status": "terminated"}
```

## 项目结构 / Project Structure

```
sandbox/
├── gateway/                     # 网关核心
│   ├── main.py                  # FastAPI 入口 (5 端点 + 生命周期 + GC)
│   ├── sandbox_manager.py       # Docker 容器管理 + 异步协议封装 + 容量控制
│   ├── models.py                # Pydantic 请求/响应模型
│   ├── config.py                # 集中配置 (SANDBOX_GW_* 环境变量覆盖)
│   ├── gc.py                    # 后台 GC: 扫描空闲会话，回收资源
│   ├── requirements.txt         # Python 依赖
│   └── README.md                # 网关详细文档
├── mcp_server/                  # MCP Server 实现 (FastMCP + SSE)
├── skill-creator/               # Skill 创建工具
├── poc_sandbox.py               # POC 验证脚本 (OpenHands SDK 直调)
├── demo.py                      # 功能演示脚本
├── test_sandbox_tool.py         # 沙箱 Tool 单测
├── test_mcp_e2e.py              # MCP 端到端测试
├── ARCHITECTURE.md              # 完整架构文档 (含 POC 历史、测试结果、协议细节)
├── INTEGRATION_PLAN.md          # 对接 Jenius LangChain Tool 方案
├── CAPACITY_CONTROL_PLAN.md     # 容量控制设计文档
├── LANGGRAPH_INTEGRATION.md     # LangGraph 集成说明
├── MCP_INTEGRATION_PLAN.md      # MCP 化 + 服务器迁移方案
├── MCP_DEPLOY.md                # MCP 部署文档
├── SKILL_EXECUTION_DESIGN.md    # Skill 执行设计
├── SKILL_USAGE.md               # Skill 使用说明
└── venv/                        # Python 虚拟环境 (git ignored)
```

## 配置 / Configuration

所有配置在 [gateway/config.py](gateway/config.py) 中，可通过 `SANDBOX_GW_*` 环境变量覆盖：

| 环境变量 | 默认值 | 说明 |
|---------|--------|------|
| `SANDBOX_GW_SANDBOX_IMAGE` | `ghcr.io/openhands/agent-server:latest-python` | 沙箱镜像 |
| `SANDBOX_GW_HOST_PORT_START` | `8011` | 宿主机端口范围起始 |
| `SANDBOX_GW_HOST_PORT_END` | `8100` | 宿主机端口范围结束 |
| `SANDBOX_GW_MAX_MEMORY` | `512m` | 单容器内存限制 |
| `SANDBOX_GW_MAX_CPU` | `1.0` | 单容器 CPU 限制 |
| `SANDBOX_GW_MAX_SESSIONS` | `20` | 最大并发沙箱数 |
| `SANDBOX_GW_COMMAND_TIMEOUT` | `180` | 命令执行超时 (秒) |
| `SANDBOX_GW_GC_INTERVAL_SECONDS` | `60` | GC 扫描间隔 |
| `SANDBOX_GW_SESSION_IDLE_TIMEOUT_SECONDS` | `1800` | 空闲会话 TTL (30分钟) |
| `SANDBOX_GW_ENABLE_NETWORK` | `true` | 容器外网访问 |
| `SANDBOX_GW_LOG_LEVEL` | `INFO` | 日志级别 |

## 容器协议 / Container Protocol

网关与 OpenHands agent-server 通过**异步启动 + 事件轮询**协议通信：

1. `POST /api/bash/start_bash_command` → 返回 `command_id`
2. 轮询 `GET /api/bash/bash_events/search?command_id__eq=<id>&kind__eq=BashOutput` 直到 `exit_code != null`
3. 响应格式: `{"items": [{"stdout": "...", "stderr": "..., "exit_code": 0}]}`

网关 (`sandbox_manager.execute()`) 将此异步协议封装为同步 HTTP 响应。

## 重要注意事项 / Gotchas

### Bash Shell 沙箱
容器运行的是 **bash shell**，不是 Python 解释器。Python 代码必须用 `python3 -c "..."` 包裹。

### Docker 权限
网关必须在有 `docker` 组成员的 shell 中启动。`newgrp docker` 只影响子 shell。

### 不要用 --reload
uvicorn `--reload` 会在文件变更时重启进程，清空所有内存中的 session 状态。

### network_mode: "none" 会破坏端口映射
`network_mode: "none"` 禁用了端口映射，宿主机无法访问容器。使用 `bridge` + iptables 实现网络隔离。

### read_only_rootfs 可能导致容器启动失败
容器需要写 `/tmp`、日志等目录，rootfs 只读需配合 volume mount。

## 路线图 / Roadmap

- [x] POC 底层机制验证 (2026-06-15)
- [x] 网关核心开发 (2026-06-16)
- [x] 容量控制 + timeout 修复 (2026-06-16)
- [x] MCP Server 实现 (2026-06-17)
- [x] Skill 执行系统 (2026-06-22)
- [ ] 对接 Jenius (LangChain Tool)
- [ ] 企业级加固 (iptables 隔离、审计日志、Redis 持久化)

## 相关文档 / Related Docs

- [ARCHITECTURE.md](ARCHITECTURE.md) — 完整架构、POC 结果、踩坑记录
- [INTEGRATION_PLAN.md](INTEGRATION_PLAN.md) — 对接 Jenius LangChain Tool 方案
- [CAPACITY_CONTROL_PLAN.md](CAPACITY_CONTROL_PLAN.md) — 容量控制设计
- [MCP_INTEGRATION_PLAN.md](MCP_INTEGRATION_PLAN.md) — MCP 化实施方案
- [gateway/README.md](gateway/README.md) — 网关详细文档

## License

Internal project for Jenius platform.
