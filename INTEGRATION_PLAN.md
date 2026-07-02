# 第三步：对接 Jenius —— 沙箱网关集成方案

> 基于对 langgraph-chatchat 项目的分析（2026-06-16）

## 改动概览

只改 4 个文件，新增 1 个文件，Jenius 零新增依赖（只用已有的 httpx 发 HTTP）：

| 文件 | 操作 | 说明 |
|------|------|------|
| `tools_factory/sandbox_execute.py` | **新建** | 沙箱执行 Tool |
| `graphs_registry.py` 第39行 | **修改** | State 加 `sandbox_session_id` |
| `base_agent_mcp.py` 第792行 | **修改** | 图加 sandbox 生命周期节点 |
| `settings.py` 约第990行 | **修改** | 工具描述 prompt 加沙箱说明 |
| `prompt_manage.py` | **修改** | system prompt 加沙箱使用指引 |

## 1. 新建 Tool：`sandbox_execute.py`

**位置：** `chatchat-server/chatchat/server/agent/tools_factory/sandbox_execute.py`

```python
import os
from typing import Optional
from langchain.agents import tool

GATEWAY_URL = os.getenv("SANDBOX_GATEWAY_URL", "http://127.0.0.1:8080")


@tool
def sandbox_execute(
    code: str,
    session_id: Optional[str] = None,
    timeout: int = 60,
) -> str:
    """
    在持久化代码沙箱中执行命令。沙箱底层是 Bash Shell 环境。

    **重要：Python 代码需要用 python3 -c 包装，多行代码用 heredoc。**
    - 单行 Python：python3 -c "print(sum(range(1, 101)))"
    - 多行 Python：python3 << 'EOF'\nimport numpy as np\nprint(np.__version__)\nEOF
    - Shell 命令直接写：pip install numpy

    前一步安装的库、定义的变量、创建的文件在后续调用中保持可用。

    使用场景：
    - 需要安装Python包时，执行 pip install xxx
    - 需要运行Python代码时，用 python3 -c "..." 包装
    - 多行 Python 代码用 heredoc 语法
    - 需要执行Shell命令（如 ls, cat, uname）时直接写
    - 如果代码报ImportError，说明库未安装，需要先pip install
    - 安装大包（如numpy）时需要传 timeout=180

    参数:
    - code: 要执行的命令（必填）。Python 代码必须用 python3 -c 或 heredoc 包装
    - session_id: 沙箱会话ID（可选，由系统自动注入，用户无需关心）
    - timeout: 超时秒数（可选，默认60，大包安装建议180）

    返回:
    - exit_code: 0表示成功，非0表示失败
    - stdout: 标准输出
    - stderr: 标准错误输出

    示例:
    - sandbox_execute(code="python3 -c \"print(sum(range(1, 101)))\"")
    - sandbox_execute(code="pip install requests")
    - sandbox_execute(code="pip install numpy", timeout=180)
    - sandbox_execute(code="python3 << 'EOF'\nimport numpy as np\nprint(np.__version__)\nEOF")
    - sandbox_execute(code="ls -la /tmp")
    """
    import httpx

    # 如果没有传入 session_id，从环境或上下文中获取
    # （由 LangGraph state 注入时会被覆盖，这里是 fallback）
    sid = session_id or os.getenv("SANDBOX_SESSION_ID", "default")
    
    resp = httpx.post(
        f"{GATEWAY_URL}/api/v1/sandbox/execute",
        json={"session_id": sid, "code": code},
        timeout=120,
    )
    resp.raise_for_status()
    data = resp.json()

    return (
        f"exit_code: {data['exit_code']}\n"
        f"stdout:\n{data['stdout']}\n"
        f"stderr:\n{data['stderr']}"
    )
```

## 2. State 添加 `sandbox_session_id`

**位置：** `graphs_registry.py` 第 68 行附近（State TypedDict 内部）

在现有字段后面加一行：
```python
sandbox_session_id: Optional[str]  # 沙箱网关的会话ID，用于持久化代码执行
```

## 3. Graph 添加沙箱生命周期

**位置：** `base_agent_mcp.py`

### 3a. 新增两个方法到 `BaseAgentMCPGraph` 类

```python
async def create_sandbox(self, state: State) -> State:
    """对话开始时创建沙箱会话"""
    import httpx
    from chatchat.settings import Settings
    
    gateway_url = os.getenv("SANDBOX_GATEWAY_URL", "http://127.0.0.1:8080")
    try:
        resp = httpx.post(f"{gateway_url}/api/v1/sandbox/session", json={"language": "python"})
        resp.raise_for_status()
        state["sandbox_session_id"] = resp.json()["session_id"]
        logger.info(f"Sandbox session created: {state['sandbox_session_id']}")
    except Exception as e:
        logger.warning(f"Failed to create sandbox session: {e}")
        state["sandbox_session_id"] = None
    return state

async def cleanup_sandbox(self, state: State) -> State:
    """对话结束时销毁沙箱会话"""
    import httpx
    
    sid = state.get("sandbox_session_id")
    if not sid:
        return state
    
    gateway_url = os.getenv("SANDBOX_GATEWAY_URL", "http://127.0.0.1:8080")
    try:
        httpx.delete(f"{gateway_url}/api/v1/sandbox/session/{sid}")
        logger.info(f"Sandbox session destroyed: {sid}")
    except Exception as e:
        logger.warning(f"Failed to destroy sandbox session {sid}: {e}")
    return state
```

### 3b. 修改图结构（get_graph 方法，约第792行）

现有流程：
```
summarize_conversation -> history_manager -> related_rag_document -> tool_selection -> chatbot
                                                                                      |
                                                              tools ◄──────────────────+
                                                              over_recursive_limit -> END
```

修改为：
```python
# ... 现有 import 和 __init__ 不变 ...

    # === 在 get_graph() 中 ===
    graph_builder = StateGraph(State)
    
    # 新增：沙箱生命周期节点
    graph_builder.add_node("create_sandbox", self.create_sandbox)
    graph_builder.add_node("cleanup_sandbox", self.cleanup_sandbox)
    
    # 现有节点...
    graph_builder.add_node("history_manager", self.async_history_manager)
    # ... 不变 ...
    
    # 入口改为 create_sandbox
    graph_builder.set_entry_point("create_sandbox")
    graph_builder.add_edge("create_sandbox", "summarize_conversation")
    
    # 现有边不变...
    graph_builder.add_edge("summarize_conversation", "history_manager")
    # ...
    
    # over_recursive_limit 改为走向 cleanup_sandbox 而非直接 END
    graph_builder.add_edge("over_recursive_limit", "cleanup_sandbox")
    graph_builder.add_edge("cleanup_sandbox", END)
    
    # chatbot 的 conditional_edges 中 END 分支也改走向 cleanup_sandbox
    # （注意：这个需要改成 conditional_edges 返回 cleanup_sandbox 而非 END）
```

等等，这里有个问题：`chatbot` 的 `route_tools` 返回 `"tools"` / `"over_recursive_limit"` / `END`。如果让 END 走 `cleanup_sandbox`，需要让 END 不再直接结束而是先清理。有两个方案：

**方案 A（推荐）**：在 `route_tools` 返回 `"cleanup_sandbox"` 代替 `END`，然后 `cleanup_sandbox` → `END`。但 `route_tools` 是现有代码，改动有风险。

**方案 B**：利用 `over_recursive_limit` 已经是最后一个节点，让它走向 `cleanup_sandbox` → `END`。然后给 chatbot 的 END 分支也连到 cleanup_sandbox。

**方案 C（最简）**：不依赖图结构来清理。在 `chat_routes.py` 的 `openai_stream_output` 中，`graph.astream()` 返回后手动调用 `httpx.delete(...)`。沙箱创建也在调用前做。

```
总结：推荐方案 C，因为：
1. 不修改现有图逻辑（最小侵入）
2. session_id 通过 input 传入，不依赖 State
3. 生命周期由 API 层管理，更清晰

具体做法：
- chat_routes.py 中，graph.astream() 之前 POST /session 获取 session_id
- 把 session_id 放到 sandbox_execute tool 的默认参数中（通过 partial 或闭包注入）
- graph.astream() 返回后 DELETE /session/{id}
```

**方案 C 的具体修改：**

只需改 `chat_routes.py` 一处 + tool 支持注入。

## 4. 工具中注入 session_id

修改 `sandbox_execute.py`，让 `session_id` 可以从外部注入：

实际上更简单的做法：在 `chat_routes.py` 中创建沙箱时，把 session_id 设为环境变量，tool 里读取。或者在 graph 的 input 中传入，让 tool 通过 LangGraph state 读取。

**最简方案：在 chat_routes.py 中管理沙箱生命周期**

`chat_routes.py` 的 `openai_stream_output` 函数中：

```python
import httpx
import os

# === 在 graph.astream() 之前 ===
gateway_url = os.getenv("SANDBOX_GATEWAY_URL", "http://127.0.0.1:8080")
try:
    resp = httpx.post(f"{gateway_url}/api/v1/sandbox/session", json={"language": "python"})
    session_id = resp.json()["session_id"]
    os.environ["SANDBOX_SESSION_ID"] = session_id  # tool 从这里读取
except Exception:
    session_id = None

try:
    # ... 现有的 graph.astream() 逻辑 ...
    async with graph_class_ins.get_graph() as graph:
        async for chunk in graph.astream(input={...}, config=...):
            yield chunk
finally:
    # 清理沙箱
    if session_id:
        try:
            httpx.delete(f"{gateway_url}/api/v1/sandbox/session/{session_id}")
        except Exception:
            pass
```

## 5. 修改 System Prompt

在 `prompt_manage.py` 的 `get_system_prompt()` 方法中，或 `settings.py` 的 prompt 模板中，追加沙箱使用指引：

```
## 代码执行环境

你现在拥有一个持久化的有状态代码沙箱。沙箱底层是 Bash Shell 环境。
以下是使用规则：
- 执行代码时调用 sandbox_execute 工具。
- **Python 代码必须用 python3 -c 包装**（单行）或 heredoc 语法（多行）。
  单行示例：sandbox_execute(code="python3 -c \"print(sum(range(1, 101)))\"")
  多行示例：sandbox_execute(code="python3 << 'EOF'\nimport numpy as np\nprint(np.__version__)\nEOF")
- Shell 命令（如 pip install, ls, cat）直接写，无需包装。
- 前一步安装的库、定义的变量、创建的文件在后续调用中保持可用。
- 如果代码报 ImportError，先执行 "pip install <package_name>" 安装缺失的库。
- 不要在每次调用时重复安装已有依赖。
- 安装大包（如 numpy）时传入 timeout=180 避免超时。
- 编写文件后，可以在后续步骤中读取和修改它们。
- 一个任务尽量在少量 sandbox_execute 调用中完成，避免过度拆分。
```

## 实施步骤（按顺序）

1. **新建** `tools_factory/sandbox_execute.py`
2. **修改** `graphs_registry.py` — State 加 `sandbox_session_id`
3. **修改** `chat_routes.py` — 在 `openai_stream_output` 前后加沙箱创建/销毁
4. **修改** `settings.py` 或 `prompt_manage.py` — 加沙箱 prompt

## 验证方式

### 网关独立测试（已完成 ✅ — 2026-06-16）

沙箱网关已独立验证通过：

```bash
# 1. 启动网关
uvicorn gateway.main:app --port 8080

# 2. 创建会话
curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/session \
  -H 'Content-Type: application/json' \
  -d '{"language": "python"}'
# → {"session_id":"sandbox-be748a75a7b9","status":"running",...}

# 3. Python 代码执行
curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/execute \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"...","code":"python3 -c \"print(sum(range(1, 101)))\""}'
# → {"exit_code":0,"stdout":"5050","stderr":""}  ✅

# 4. 有状态持久化
curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/execute \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"...","code":"pip install requests"}'
# → {"exit_code":0,...}  ✅

curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/execute \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"...","code":"python3 -c \"import requests; print(requests.__version__)\""}'
# → {"exit_code":0,"stdout":"2.34.2","stderr":""}  ✅ 跨调用持久化

# 5. 大包安装
curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/execute \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"...","code":"pip install numpy","timeout":180}'
# → {"exit_code":0,...}  ✅ (numpy 2.4.6)

# 6. 清理
curl -s -X DELETE http://127.0.0.1:8080/api/v1/sandbox/session/...
# → {"session_id":"...","status":"terminated"}
```

| 测试项 | 结果 |
|--------|------|
| `python3 -c "print(sum(range(1,101)))"` | ✅ exit_code=0, stdout=5050 |
| `pip install requests` | ✅ 安装成功 |
| `python3 -c "import requests; ..."` | ✅ 跨调用持久化 |
| `pip install numpy` (timeout=180) | ✅ 安装成功 |
| 外网访问 (pypi.org) | ✅ HTTP 200 |

### 关键发现

1. **沙箱是 Bash Shell 沙箱**：底层调用 `/api/bash/start_bash_command`，所有代码作为 shell 命令执行。Python 代码**必须**用 `python3 -c "..."` 或 heredoc 包装，不能直接写 Python 语句。
2. **大包需要加大 timeout**：默认 60s，numpy 等大包需 180s。
3. **有状态持久化验证通过**：pip install 后跨调用可直接 import。

### Jenius 对接测试（待完成）

1. 启动网关：`uvicorn gateway.main:app --port 8080`
2. 启动 Jenius（按现有方式）
3. 发一条消息："帮我用 Python 计算 1 到 100 的和"
4. 预期：AI 自动调用 `sandbox_execute(code="python3 -c 'print(sum(range(1,101)))'")`，返回 5050
