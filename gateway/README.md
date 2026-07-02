# Sandbox Gateway —— 有状态代码沙箱调度网关

## 快速启动

```bash
# 进入 sandbox 项目根目录
cd ~/fh/project/sandbox

# 激活虚拟环境
source venv/bin/activate

# 启动网关（开发模式）
uvicorn gateway.main:app --host 0.0.0.0 --port 8080 --reload
```

## API 端点

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/v1/sandbox/session` | 创建沙箱会话 |
| POST | `/api/v1/sandbox/execute` | 在沙箱中执行代码 |
| DELETE | `/api/v1/sandbox/session/{id}` | 销毁沙箱会话 |
| GET | `/api/v1/sandbox/sessions` | 列出活跃会话 |
| GET | `/health` | 健康检查 |

## 使用示例

```bash
# 1. 创建会话
curl -X POST http://localhost:8080/api/v1/sandbox/session \
  -H "Content-Type: application/json" \
  -d '{"language": "python"}'
# → {"session_id": "sandbox-abc123...", "status": "running"}

# 2. 执行命令
curl -X POST http://localhost:8080/api/v1/sandbox/execute \
  -H "Content-Type: application/json" \
  -d '{"session_id": "sandbox-abc123...", "code": "echo hello && python3 -c \"print(1+1)\""}'
# → {"exit_code": 0, "stdout": "hello\n2", "stderr": ""}

# 3. 验证有状态：先 pip install
curl -X POST http://localhost:8080/api/v1/sandbox/execute \
  -H "Content-Type: application/json" \
  -d '{"session_id": "sandbox-abc123...", "code": "pip install pandas -q && python3 -c \"import pandas; print(pandas.__version__)\""}'

# 4. 销毁会话
curl -X DELETE http://localhost:8080/api/v1/sandbox/session/sandbox-abc123...
# → {"session_id": "sandbox-abc123...", "status": "terminated"}
```

## 环境变量配置

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `SANDBOX_GW_SANDBOX_IMAGE` | `ghcr.io/openhands/agent-server:latest-python` | 沙箱镜像 |
| `SANDBOX_GW_MAX_MEMORY` | `512m` | 每个容器内存上限 |
| `SANDBOX_GW_MAX_CPU` | `1.0` | 每个容器 CPU 上限 |
| `SANDBOX_GW_ENABLE_NETWORK` | `false` | 是否允许容器访问外网 |
| `SANDBOX_GW_GC_INTERVAL_SECONDS` | `60` | GC 扫描间隔 |
| `SANDBOX_GW_SESSION_IDLE_TIMEOUT_SECONDS` | `1800` | 空闲 30 分钟自动回收 |
| `SANDBOX_GW_HOST_PORT_START` | `8011` | 容器端口起始范围 |
| `SANDBOX_GW_HOST_PORT_END` | `8100` | 容器端口上限 |

## 功能特性

- **有状态沙箱**：同一 session 内文件、变量、安装的库持久化
- **自动 GC**：空闲 30 分钟自动回收容器，防止资源泄漏
- **资源配额**：每个容器限制 512M 内存、1 核 CPU
- **安全加固**：默认断网、只读根文件系统、drop 全部 capabilities
- **异步架构**：FastAPI + asyncio，支持高并发
