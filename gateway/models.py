"""
网关 API 的 Pydantic 请求/响应模型
"""
from datetime import datetime
from typing import Optional
from pydantic import BaseModel, Field


# ── 创建会话 ──

class SessionCreateRequest(BaseModel):
    """POST /api/v1/sandbox/session"""
    language: str = Field(default="python", description="沙箱语言环境（预留字段）")
    image: Optional[str] = Field(default=None, description="自定义镜像（可选，默认使用配置的镜像）")


class SessionResponse(BaseModel):
    """创建会话的响应"""
    session_id: str
    status: str = "running"
    host_port: int
    created_at: datetime
    last_active_at: datetime


# ── 执行代码 ──

class ExecuteRequest(BaseModel):
    """POST /api/v1/sandbox/execute"""
    session_id: str = Field(..., description="沙箱会话 ID")
    code: str = Field(..., description="要执行的 Python 代码或 Shell 命令")
    timeout: int = Field(default=60, description="超时（秒），默认 60")


class ExecuteResponse(BaseModel):
    """执行代码的响应"""
    session_id: str
    exit_code: int
    stdout: str
    stderr: str = ""


# ── 销毁会话 ──

class DestroyResponse(BaseModel):
    """DELETE /api/v1/sandbox/session/{id}"""
    session_id: str
    status: str = "terminated"


# ── 健康检查 ──

class HealthResponse(BaseModel):
    status: str = "ok"
    active_sessions: int
    uptime_seconds: float


# ── 错误 ──

class ErrorResponse(BaseModel):
    error: str
    detail: Optional[str] = None


class CapacityErrorResponse(BaseModel):
    """容量满时的错误响应"""
    error: str = "CAPACITY_FULL"
    message: str = "服务器繁忙，请稍后再试"
    active_sessions: int
    max_sessions: int
