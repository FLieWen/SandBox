"""
GC 垃圾回收模块 —— 定时扫描并回收空闲会话
"""
import asyncio
import logging
from asyncio import Task
from typing import Optional

from .config import settings

logger = logging.getLogger("sandbox.gateway.gc")


class GarbageCollector:
    """后台 GC 任务管理器"""

    def __init__(self, manager):
        self._manager = manager  # SandboxManager 实例
        self._task: Optional[Task] = None

    async def _gc_loop(self):
        """GC 主循环 —— 每隔 gc_interval_seconds 扫描一次"""
        logger.info(
            f"GC started: interval={settings.gc_interval_seconds}s, "
            f"idle_timeout={settings.session_idle_timeout_seconds}s"
        )
        while True:
            await asyncio.sleep(settings.gc_interval_seconds)
            try:
                killed = await self._manager.gc_idle_sessions()
                logger.debug(
                    f"GC scan: killed={killed}, active={self._manager.active_sessions}"
                )
            except Exception:
                logger.exception("GC scan error")

    def start(self):
        """启动 GC 后台任务"""
        if not settings.gc_enabled:
            logger.info("GC is disabled in settings")
            return
        if self._task is not None:
            logger.warning("GC task is already running")
            return
        self._task = asyncio.create_task(self._gc_loop())
        logger.info("GC background task started")

    async def stop(self):
        """停止 GC"""
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None
        logger.info("GC background task stopped")
