"""
Jenius 沙箱调度网关 —— FastAPI 入口

启动方式:
    cd gateway
    source ../venv/bin/activate
    uvicorn gateway.main:app --host 0.0.0.0 --port 8080 --reload

端点:
    POST   /api/v1/sandbox/session        → 创建沙箱，返回 session_id
    POST   /api/v1/sandbox/execute         → 在沙箱中执行代码
    DELETE /api/v1/sandbox/session/{id}    → 销毁沙箱
    GET    /health                         → 健康检查
"""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException

from .config import settings
from .models import (
    SessionCreateRequest,
    SessionResponse,
    ExecuteRequest,
    ExecuteResponse,
    DestroyResponse,
    HealthResponse,
    ErrorResponse,
)
from .sandbox_manager import SandboxManager, CapacityFullError
from .gc import GarbageCollector

# ── 日志 ──
logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("sandbox.gateway")

# ── 全局实例 ──
manager = SandboxManager()
gc = GarbageCollector(manager)


# ── 生命周期 ──
@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用启动/关闭"""
    logger.info("=" * 50)
    logger.info("Sandbox Gateway starting...")
    logger.info(f"  Image: {settings.sandbox_image}")
    logger.info(f"  Port range: {settings.host_port_start}-{settings.host_port_end}")
    logger.info(f"  Memory limit: {settings.max_memory}")
    logger.info(f"  CPU limit: {settings.max_cpu} core(s)")
    logger.info(f"  Network: {'enabled' if settings.enable_network else 'disabled'}")
    logger.info(f"  GC interval: {settings.gc_interval_seconds}s")
    logger.info(f"  Idle timeout: {settings.session_idle_timeout_seconds}s")
    logger.info("=" * 50)

    gc.start()
    yield  # 应用运行中
    await gc.stop()
    await manager.shutdown()
    logger.info("Sandbox Gateway stopped")


app = FastAPI(
    title="Jenius Sandbox Gateway",
    version="1.0.0",
    description="有状态代码沙箱调度网关",
    lifespan=lifespan,
)


# ── 端点 ──

@app.post(
    "/api/v1/sandbox/session",
    response_model=SessionResponse,
    status_code=201,
    tags=["Session"],
    summary="创建沙箱会话",
    description="拉取镜像、启动 Docker 容器、等待服务就绪，返回 session_id。",
)
async def create_session(body: SessionCreateRequest):
    try:
        session = await manager.create_session(
            language=body.language,
            image=body.image,
        )
    except CapacityFullError as e:
        logger.warning(f"Capacity full: {e.active_count}/{e.max_count}")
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

    return SessionResponse(
        session_id=session.session_id,
        status="running",
        host_port=session.host_port,
        created_at=session.created_at,
        last_active_at=session.last_active_at,
    )


@app.post(
    "/api/v1/sandbox/execute",
    response_model=ExecuteResponse,
    tags=["Session"],
    summary="在沙箱中执行代码",
    description="向指定 session 的容器发送代码，通过异步启动 + 事件轮询获取结果。",
)
async def execute_code(body: ExecuteRequest):
    try:
        result = await manager.execute(
            session_id=body.session_id,
            code=body.code,
            timeout=body.timeout,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.exception(f"Execute failed on {body.session_id}")
        raise HTTPException(status_code=500, detail=str(e))

    return ExecuteResponse(
        session_id=body.session_id,
        exit_code=result["exit_code"],
        stdout=result["stdout"],
        stderr=result["stderr"],
    )


@app.delete(
    "/api/v1/sandbox/session/{session_id}",
    response_model=DestroyResponse,
    tags=["Session"],
    summary="销毁沙箱会话",
    description="停止容器、释放端口、清理会话记录。",
)
async def destroy_session(session_id: str):
    ok = await manager.destroy_session(session_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Session not found: {session_id}")
    return DestroyResponse(session_id=session_id, status="terminated")


@app.get(
    "/api/v1/sandbox/sessions",
    tags=["Session"],
    summary="列出活跃会话（调试用）",
)
async def list_sessions():
    sessions = []
    for sid, s in manager._sessions.items():
        sessions.append({
            "session_id": sid,
            "host_port": s.host_port,
            "idle_seconds": s.idle_seconds,
            "created_at": s.created_at.isoformat(),
        })
    return {"count": len(sessions), "sessions": sessions}


@app.get(
    "/health",
    response_model=HealthResponse,
    tags=["System"],
    summary="健康检查",
)
async def health():
    return HealthResponse(
        status="ok",
        active_sessions=manager.active_sessions,
        uptime_seconds=manager.uptime_seconds,
    )
