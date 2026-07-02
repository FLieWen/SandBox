"""
网关配置 —— 所有可调参数集中管理
"""
import os
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # ── 沙箱镜像 ──
    sandbox_image: str = "ghcr.io/openhands/agent-server:latest-python"
    sandbox_platform: str = "linux/amd64"  # 或 linux/arm64
    container_port: int = 8000  # 容器内 Agent Server 的端口
    host_port_start: int = 8011  # 宿主机端口起始（每次+1 避免冲突）
    host_port_end: int = 8100    # 宿主机端口上限

    # ── 资源配额 ──
    max_memory: str = "512m"     # 每个容器最大内存
    max_cpu: float = 1.0         # 每个容器最大 CPU 核数
    max_disk: str = "2g"         # 每个容器最大磁盘（需 Docker storage opts）

    # ── 安全 ──
    # 注意：network_mode="none" 会禁用端口映射，导致宿主机无法访问容器服务。
    # 如需网络隔离，用 bridge + 外层防火墙/iptables 实现。
    network_mode: str = "bridge"     # bridge=默认, none=断网(会破坏端口映射)
    enable_network: bool = True      # 是否允许容器访问外网（关闭时通过 iptables 阻断）
    read_only_rootfs: bool = False   # ⚠ 容器需要写 /tmp 等目录，不能设为 True
    no_new_privileges: bool = True
    drop_capabilities: str = ""     # 空=不限制, "ALL"=移除所有（可能影响容器启动）

    # ── 容量控制 ──
    max_sessions: int = 20               # 最大并发沙箱数
    capacity_wait_timeout: int = 30      # 满时排队最长等待秒数，超时返回 503

    # ── 超时 ──
    command_timeout: int = 180    # 单次命令执行超时硬上限（秒），大包安装（numpy）需 180s
    poll_interval: float = 0.1    # 轮询命令结果的间隔（秒）

    # ── GC 垃圾回收 ──
    gc_interval_seconds: int = 60           # GC 扫描间隔
    session_idle_timeout_seconds: int = 1800  # 30 分钟无操作 → 回收
    gc_enabled: bool = True

    # ── 日志 ──
    log_level: str = "INFO"

    class Config:
        env_prefix = "SANDBOX_GW_"
        env_file = ".env"


# 全局单例
settings = Settings()
