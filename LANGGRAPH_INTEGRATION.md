# 沙箱 MCP 接入 langgraph-chatchat 方案

> 远程服务器已通，剩下数据库配置 + prompt + 可选代码改动

---

## 一、数据库配置（必须）

```sql
INSERT INTO mcp_conf (url, transport, name, is_use, kwargs)
VALUES (
    'http://localhost:8091/sse',
    'sse',
    'sandbox',
    1,
    '{"headers": {"Authorization": "Bearer sk-sandbox-default-change-me"}}'
);
```

restart langgraph-chatchat 后，`init_tool_searcher()` 会自动连接 MCP Server，发现 `sandbox_execute` 工具并向量化索引。

---

## 二、System Prompt（必须）

在 `prompt_settings.yaml` 的 `jenius_prompts.tools_system_prompts` 段末尾追加：

```yaml
## 代码执行环境

你拥有一个持久化有状态代码沙箱，调用 sandbox_execute 工具执行代码。
沙箱底层是 Bash Shell 环境，同一 session_id 的多次调用共享容器环境。

规则：
- Python 单行: python3 -c "print(sum(range(1, 101)))"
- Python 多行: python3 << 'EOF'\n...\nEOF
- Shell 命令直接写: pip install / ls / cat
- 写文件用 /workspace 或 /tmp，根目录 / 只读
- 安装的库和创建的文件在同一 session_id 内保持可用
- 遇到 ImportError 先 pip install
- 安装大包时传 timeout=180
- 闲置 30 分钟容器自动回收
```

---

## 三、session_id 注入（强烈建议）

**问题**：`sandbox_execute` 需要 `session_id` 参数，但 LLM 不知道当前对话的 `thread_id`。需要工具拦截器自动注入。

**改两个文件**：

### 3.1 `tools_factory/toolsearcher.py`

在现有 `auth_header_interceptor` 旁边新增：

```python
from contextvars import ContextVar

# 沙箱 session_id 注入
sandbox_thread_id: ContextVar[str | None] = ContextVar("sandbox_thread_id", default=None)


def sandbox_session_interceptor(request, handler):
    """自动将 thread_id 注入 sandbox_execute 的 session_id 参数"""
    if request.tool_name == "sandbox_execute":
        tid = sandbox_thread_id.get()
        if tid and "session_id" not in request.arguments:
            request.arguments["session_id"] = tid
    return handler(request)
```

然后在 `get_client_config()` 或创建 `MultiServerMCPClient` 的地方，把 `sandbox_session_interceptor` 加到 `tool_interceptors` 列表里（跟 `auth_header_interceptor` 放一起）。

### 3.2 `api_server/chat_routes.py`

在 `openai_stream_output()` 中，`graph.astream()` 前后：

```python
from chatchat.server.agent.tools_factory.toolsearcher import sandbox_thread_id

# graph.astream() 之前
sandbox_thread_id.set(body.thread_id)

try:
    async for mode, payload in graph.astream(...):
        yield ...
finally:
    sandbox_thread_id.set(None)
```

---

## 四、验证

重启 langgraph-chatchat 后发消息：

> 帮我用 Python 计算 1 到 100 的和

LLM 应自动调用 `sandbox_execute(code="python3 -c \"print(sum(range(1,101)))\"")`，返回 5050。

查看 MCP Server 日志确认：

```bash
# 远程服务器
journalctl -u sandbox-mcp -f

# 或 VM 终端
tail -f /tmp/sandbox-mcp.log
```

预期看到 `[Pool] Created`, `[Pool] Reuse`, `httpx: POST .../execute` 等日志。

---

## 五、改动总览

| 文件 | 操作 | 行数 |
|------|------|------|
| `mcp_conf` 表 | 插入 1 行 | 1 SQL |
| `prompt_settings.yaml` | 追加沙箱指引 | +15 行 |
| `tools_factory/toolsearcher.py` | 新增 ContextVar + interceptor | +15 行 |
| `api_server/chat_routes.py` | set/clear contextvar | +5 行 |

不新建任何文件，不改 graph/State 结构。
