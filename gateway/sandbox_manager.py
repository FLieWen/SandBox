"""
沙箱管理器 —— 负责 Docker 容器生命周期 + 与容器内 Agent Server 通信

核心职责：
1. 创建/销毁 Docker 容器
2. 通过 REST API 向容器发送代码并获取执行结果
3. 维护 session 状态（创建时间、最后活跃时间等）
"""
import uuid
import time
import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

import docker
import httpx
from docker.errors import NotFound, APIError

from .config import settings

logger = logging.getLogger("sandbox.gateway.manager")


class CapacityFullError(Exception):
    """沙箱容量已满"""
    def __init__(self, active_count: int, max_count: int):
        self.active_count = active_count
        self.max_count = max_count
        super().__init__(f"容量已满: {active_count}/{max_count}")


class Session:
    """单个沙箱会话的状态"""
    def __init__(self, session_id: str, container, host_port: int):
        self.session_id = session_id
        self.container = container
        self.host_port = host_port
        self.created_at = datetime.now(timezone.utc)
        self.last_active_at = datetime.now(timezone.utc)
        self.container_id = container.id

    def touch(self):
        """更新最后活跃时间"""
        self.last_active_at = datetime.now(timezone.utc)

    @property
    def idle_seconds(self) -> float:
        """已空闲的秒数"""
        return (datetime.now(timezone.utc) - self.last_active_at).total_seconds()


class SandboxManager:
    """沙箱会话管理"""

    def __init__(self):
        self._sessions: dict[str, Session] = {}
        self._docker = docker.from_env()
        self._port_counter = settings.host_port_start
        self._started_at = time.time()
        self._semaphore = asyncio.Semaphore(settings.max_sessions)
        logger.info(f"SandboxManager initialized (max_sessions={settings.max_sessions})")

    # ── 属性 ──

    @property
    def active_sessions(self) -> int:
        return len(self._sessions)

    @property
    def uptime_seconds(self) -> float:
        return time.time() - self._started_at

    # ── 会话管理 ──

    async def create_session(self, language: str = "python",
                             image: Optional[str] = None) -> Session:
        """
        创建新沙箱：
        0. 等待容量槽位（超时返回 CapacityFullError）
        1. 分配宿主机端口
        2. 启动 Docker 容器
        3. 等待容器内 Agent Server 就绪
        """
        # Step 0: 等待容量槽位
        try:
            acquired = await asyncio.wait_for(
                self._semaphore.acquire(),
                timeout=settings.capacity_wait_timeout,
            )
        except asyncio.TimeoutError:
            raise CapacityFullError(
                active_count=self.active_sessions,
                max_count=settings.max_sessions,
            )

        try:
            host_port = self._allocate_port()
            image_name = image or settings.sandbox_image

            logger.info(f"Creating session on port {host_port} with image {image_name} "
                        f"(active={self.active_sessions + 1}/{settings.max_sessions})")

            # Docker 运行参数
            run_kwargs = {
                "image": image_name,
                "command": ["--host", "0.0.0.0", "--port", str(settings.container_port)],
                "ports": {f"{settings.container_port}/tcp": host_port},
                "detach": True,
                "remove": True,
                "mem_limit": settings.max_memory,
                "nano_cpus": int(settings.max_cpu * 1e9),
                "security_opt": [f"no-new-privileges:{str(settings.no_new_privileges).lower()}"],
                "ulimits": [docker.types.Ulimit(name="nofile", soft=65536, hard=65536)],
            }

            # 网络模式
            # 注意：不能用 "none"（会禁用端口映射，宿主机无法访问容器服务）
            # 如需外网隔离，在上层通过 iptables 或防火墙实现
            if settings.network_mode:
                run_kwargs["network_mode"] = settings.network_mode

            # 只读根文件系统
            if settings.read_only_rootfs:
                run_kwargs["read_only"] = True

            # 安全：drop capabilities（如配置为空则跳过）
            caps = [c.strip() for c in settings.drop_capabilities.split(",") if c.strip()]
            if caps:
                run_kwargs["cap_drop"] = caps

            try:
                container = self._docker.containers.run(**run_kwargs)
            except docker.errors.ImageNotFound:
                logger.info(f"Image {image_name} not found locally, pulling...")
                self._docker.images.pull(image_name, platform=settings.sandbox_platform)
                container = self._docker.containers.run(**run_kwargs)

            # 等待容器内服务就绪
            await self._wait_for_ready(host_port)

            session_id = f"sandbox-{uuid.uuid4().hex[:12]}"
            session = Session(session_id, container, host_port)
            self._sessions[session_id] = session

            logger.info(f"Session {session_id} created (container={container.id[:12]}, port={host_port})")
            return session
        except Exception:
            self._semaphore.release()  # 创建失败，释放槽位
            raise

    async def execute(self, session_id: str, code: str, timeout: int = 60) -> dict:
        """
        在指定会话的沙箱中执行代码：
        1. POST /api/bash/start_bash_command → 获取 command_id
        2. 轮询 GET /api/bash/bash_events → 收集 BashOutput
        3. 拼接完整输出并返回
        """
        session = self._get_session(session_id)
        session.touch()

        # 使用用户指定的 timeout，但不超过硬上限
        if timeout > settings.command_timeout:
            logger.info(
                f"Requested timeout {timeout}s exceeds hard limit "
                f"{settings.command_timeout}s, capping to hard limit"
            )
        effective_timeout = min(timeout, settings.command_timeout)
        base_url = f"http://127.0.0.1:{session.host_port}"

        async with httpx.AsyncClient(timeout=httpx.Timeout(effective_timeout + 10)) as client:
            # Step 1: 发起命令
            start_resp = await client.post(
                f"{base_url}/api/bash/start_bash_command",
                json={"command": code},
            )
            start_resp.raise_for_status()
            resp_data = start_resp.json()
            logger.debug(f"start_bash_command response: {resp_data}")
            command_id = resp_data.get("command_id") or resp_data.get("id")
            if not command_id:
                raise RuntimeError(f"Unexpected start_bash_command response (no command_id): {resp_data}")
            logger.debug(f"Command started: {command_id} on session {session_id}")

            # Step 2: 轮询获取输出
            stdout_parts = []
            stderr_parts = []
            exit_code = -1
            deadline = time.time() + effective_timeout

            while time.time() < deadline:
                resp = await client.get(
                    f"{base_url}/api/bash/bash_events/search",
                    params={
                        "command_id__eq": command_id,
                        "kind__eq": "BashOutput",
                        "sort_order": "TIMESTAMP",
                        "limit": 100,
                    },
                )
                resp.raise_for_status()
                events = resp.json()

                # 处理响应格式: {"items": [...], "next_page_id": null}
                event_list = (
                    events if isinstance(events, list)
                    else events.get("items", events.get("events", events.get("data", [])))
                )

                if event_list:
                    for event in event_list:
                        if isinstance(event, str):
                            stdout_parts.append(event)
                        else:
                            s = event.get("stdout") or ""
                            e = event.get("stderr") or ""
                            if s:
                                stdout_parts.append(s)
                            if e:
                                stderr_parts.append(e)
                            if event.get("exit_code") is not None:
                                exit_code = event["exit_code"]

                    last_event = event_list[-1]
                    if isinstance(last_event, dict) and last_event.get("exit_code") is not None:
                        break

                await asyncio.sleep(settings.poll_interval)

            # 合并输出
            stdout = "".join(stdout_parts)
            stderr = "".join(stderr_parts)

            logger.debug(f"Command {command_id} finished: exit_code={exit_code}, "
                         f"stdout_len={len(stdout)}, session={session_id}")

            return {
                "exit_code": exit_code,
                "stdout": stdout.strip(),
                "stderr": stderr.strip(),
            }

    async def destroy_session(self, session_id: str) -> bool:
        """销毁沙箱容器，释放容量槽位"""
        session = self._sessions.pop(session_id, None)
        if not session:
            return False

        logger.info(f"Destroying session {session_id} (container={session.container_id[:12]})")
        try:
            session.container.stop(timeout=5)
        except (NotFound, APIError) as e:
            logger.warning(f"Container stop error (may already be gone): {e}")

        # 归还容量槽位
        self._semaphore.release()
        logger.debug(f"Semaphore released for {session_id} (active={self.active_sessions})")
        return True

    async def gc_idle_sessions(self) -> int:
        """回收空闲超过 idle_timeout 的会话"""
        threshold = settings.session_idle_timeout_seconds
        to_kill = [
            sid for sid, s in self._sessions.items()
            if s.idle_seconds > threshold
        ]

        for sid in to_kill:
            logger.info(f"GC: killing idle session {sid} (idle={self._sessions[sid].idle_seconds:.0f}s)")
            await self.destroy_session(sid)

        if to_kill:
            logger.info(f"GC: reclaimed {len(to_kill)} idle sessions")
        return len(to_kill)

    async def shutdown(self):
        """关闭网关时清理所有会话"""
        logger.info(f"Shutting down, cleaning {len(self._sessions)} sessions...")
        for sid in list(self._sessions.keys()):
            await self.destroy_session(sid)
        logger.info("All sessions cleaned up")

    # ── 内部方法 ──

    def _get_session(self, session_id: str) -> Session:
        session = self._sessions.get(session_id)
        if not session:
            raise ValueError(f"Session not found: {session_id}")
        return session

    def _allocate_port(self) -> int:
        """分配下一个可用端口（跳过已占用的端口）"""
        used_ports = {s.host_port for s in self._sessions.values()}
        start = self._port_counter
        while True:
            port = self._port_counter
            self._port_counter += 1
            if self._port_counter > settings.host_port_end:
                self._port_counter = settings.host_port_start

            if port not in used_ports:
                return port

            if self._port_counter == start:
                raise RuntimeError(
                    f"No available ports in range "
                    f"{settings.host_port_start}-{settings.host_port_end}"
                )

    async def _wait_for_ready(self, port: int, max_wait: int = 60) -> None:
        """等待容器内服务健康检查通过"""
        base_url = f"http://127.0.0.1:{port}"
        async with httpx.AsyncClient(timeout=httpx.Timeout(2.0)) as client:
            for _ in range(max_wait * 2):  # 每 0.5 秒一次
                try:
                    resp = await client.get(f"{base_url}/health")
                    if resp.status_code == 200:
                        return
                except (httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError):
                    pass
                await asyncio.sleep(0.5)
        raise RuntimeError(f"Container on port {port} did not become ready within {max_wait}s")
