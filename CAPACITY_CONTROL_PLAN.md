# 沙箱网关容量控制方案

> 目标：支持最多 20 个并发 Docker 容器，超限排队等待，"服务繁忙"时向前端返回明确提示。

## 现状

| 能力 | 当前 |
|------|------|
| 最大并发限制 | ❌ 无，端口范围 `8011-8100`（90个）但无硬上限 |
| 超限排队 | ❌ 不存在，满了直接抛 Docker 异常 |
| "繁忙"语义 | ❌ 只返回 HTTP 500 `{"detail": "..."}` |

## 改动文件

| 文件 | 操作 | 行数 |
|------|------|------|
| `gateway/config.py` | 加 2 个配置项 | +4 |
| `gateway/sandbox_manager.py` | `create_session` 加 Semaphore + 等待逻辑 | ~+25 |
| `gateway/models.py` | 新增 `CapacityFullError` + 错误响应模型 | +15 |
| `gateway/main.py` | `create_session` 端点捕获满状态 → 503 | ~+5 |

## 1. `config.py` — 新增配置

```python
# ── 容量控制 ──
max_sessions: int = 20               # 最大并发沙箱数
capacity_wait_timeout: int = 30      # 满时排队最长等待秒数，超时返回 503
```

## 2. `sandbox_manager.py` — 核心逻辑

### 2a. 初始化 Semaphore

```python
import asyncio

class SandboxManager:
    def __init__(self):
        # ... 现有代码 ...
        self._semaphore = asyncio.Semaphore(settings.max_sessions)
```

### 2b. 改造 `create_session`

```python
class CapacityFullError(Exception):
    """沙箱容量已满"""
    def __init__(self, active_count: int, max_count: int):
        self.active_count = active_count
        self.max_count = max_count
        super().__init__(f"容量已满: {active_count}/{max_count}")


async def create_session(self, language: str = "python",
                         image: Optional[str] = None) -> Session:
    # Step 0: 等待槽位
    try:
        acquired = await asyncio.wait_for(
            self._semaphore.acquire(), timeout=settings.capacity_wait_timeout
        )
    except asyncio.TimeoutError:
        raise CapacityFullError(
            active_count=self.active_sessions,
            max_count=settings.max_sessions,
        )
    if not acquired:
        raise CapacityFullError(...)

    try:
        # Step 1-4: 原有创建逻辑（不变）
        host_port = self._allocate_port()
        image_name = image or settings.sandbox_image
        # ... Docker run ...
        # ... _wait_for_ready ...
        session_id = f"sandbox-{uuid.uuid4().hex[:12]}"
        session = Session(session_id, container, host_port)
        self._sessions[session_id] = session
        return session
    except Exception:
        self._semaphore.release()  # 创建失败，释放槽位
        raise
```

### 2c. 改造 `destroy_session`

销毁容器时**必须释放 Semaphore**，否则槽位永远不归还：

```python
async def destroy_session(self, session_id: str) -> bool:
    session = self._sessions.pop(session_id, None)
    if not session:
        return False

    logger.info(f"Destroying session {session_id} ...")
    try:
        session.container.stop(timeout=5)
    except (NotFound, APIError) as e:
        logger.warning(f"Container stop error: {e}")

    # ★ 归还槽位
    self._semaphore.release()

    return True
```

## 3. `models.py` — 新增错误模型

```python
class CapacityErrorResponse(BaseModel):
    """容量满时的错误响应"""
    error: str = "CAPACITY_FULL"
    message: str = "服务器繁忙，请稍后再试"
    active_sessions: int
    max_sessions: int
```

## 4. `main.py` — 端点适配

```python
@app.post("/api/v1/sandbox/session", response_model=SessionResponse, status_code=201)
async def create_session(body: SessionCreateRequest):
    try:
        session = await manager.create_session(
            language=body.language,
            image=body.image,
        )
    except CapacityFullError as e:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "CAPACITY_FULL",
                "message": "服务器繁忙，请稍后再试",
                "active_sessions": e.active_count,
                "max_sessions": e.max_count,
            },
        )
    except Exception as e:
        logger.exception("Failed to create session")
        raise HTTPException(status_code=500, detail=str(e))

    return SessionResponse(...)
```

## 行为矩阵

| 场景 | 行为 |
|------|------|
| 活跃 < 20，新请求到达 | 立即创建 |
| 活跃 = 20，新请求到达 | 排队等待（最多 30s） |
| 活跃 = 20，30s 内有人释放槽位 | 轮到即创建 |
| 活跃 = 20，30s 内无人释放 | 返回 503 `"服务器繁忙，请稍后再试"` |
| 创建过程中 Docker 报错 | 释放刚占的槽位，返回 500 |

## 并发安全

- `asyncio.Semaphore` 是线程不安全的但在 asyncio 单事件循环中是协程安全的
- `destroy_session` 中的 `self._semaphore.release()` 必须与 `create_session` 中的 `acquire()` 配对
- GC 回收空闲会话时走 `destroy_session`，自动归还槽位 ✅

## 验证方式

```bash
# 1. 快速打满 20 个会话（循环创建）
for i in $(seq 1 20); do
  curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/session \
    -H 'Content-Type: application/json' \
    -d '{"language": "python"}' &
done
wait

# 2. 第 21 个请求 → 应该排队或 503
curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/session \
  -H 'Content-Type: application/json' \
  -d '{"language": "python"}'
# 预期: HTTP 503, {"error":"CAPACITY_FULL","message":"服务器繁忙，请稍后再试",...}

# 3. 删除一个会话释放槽位
curl -s -X DELETE http://127.0.0.1:8080/api/v1/sandbox/session/<SID>

# 4. 再创建 → 应该成功
curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/session \
  -H 'Content-Type: application/json' \
  -d '{"language": "python"}'
# 预期: 201 Created
```

## 其他注意事项

1. **端口范围**：当前 `8011-8100`（90个），大于 20，足够用。
2. **资源配额**：`max_memory: 512m` × 20 = 10GB 内存，确保宿主机有足够资源。
3. **GC 联动**：空闲 30 分钟自动回收 → `destroy_session` → `semaphore.release()`，自动归还槽位。
4. **优雅关闭**：`shutdown()` 遍历所有 session → 逐个 `destroy_session` → 逐个归还槽位。
