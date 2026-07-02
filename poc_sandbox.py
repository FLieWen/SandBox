"""
OpenHands 沙箱底层机制 POC
目标：拉起容器 → 发送命令 → 接收输出
不带 LLM，纯代码执行
"""
import platform
import logging

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

from openhands.workspace import DockerWorkspace


def detect_platform() -> str:
    """检测 CPU 架构 (arm64 / amd64)"""
    machine = platform.machine().lower()
    if "arm" in machine or "aarch64" in machine:
        return "linux/arm64"
    return "linux/amd64"


def main():
    print("=" * 60)
    print("OpenHands Sandbox POC - 开始")
    print("=" * 60)

    # 1. 拉起沙箱容器
    print("\n[1/4] 拉取镜像并启动沙箱容器...")
    platform_arch = detect_platform()
    print(f"   检测到 CPU 架构: {platform_arch}")

    with DockerWorkspace(
        server_image="ghcr.io/openhands/agent-server:latest-python",
        host_port=8010,
        platform=platform_arch,
    ) as workspace:
        print("   容器已启动，Action Execution Server 就绪 ✓")

        # 2. 执行第一条命令：基本信息
        print("\n[2/4] 执行命令: uname -a && pwd && whoami")
        result = workspace.execute_command("uname -a && pwd && whoami")
        print(f"   exit_code: {result.exit_code}")
        print(f"   stdout:")
        for line in result.stdout.split("\n"):
            if line.strip():
                print(f"     {line}")
        if result.stderr:
            print(f"   stderr: {result.stderr}")

        # 3. 执行第二条命令：Python 脚本 + 写入文件（测试有状态）
        print("\n[3/4] 执行 Python 脚本（写入文件到 /tmp）...")
        code = (
            "import sys, os; "
            "print(f'Python {sys.version}'); "
            "print(f'cwd={os.getcwd()}'); "
            "open('/tmp/poc_test.txt', 'w').write('OpenHands sandbox POC - success!'); "
            "print('File written.')"
        )
        result = workspace.execute_command(f"python3 -c \"{code}\"")
        print(f"   exit_code: {result.exit_code}")
        print(f"   stdout:")
        for line in result.stdout.split("\n"):
            if line.strip():
                print(f"     {line}")

        # 4. 验证有状态：读取之前写入的文件
        print("\n[4/4] 验证有状态：读取 /tmp/poc_test.txt")
        result = workspace.execute_command("cat /tmp/poc_test.txt")
        print(f"   exit_code: {result.exit_code}")
        print(f"   stdout: {result.stdout.strip()}")

        if "success" in result.stdout:
            print("\n" + "=" * 60)
            print("✓ POC 成功！沙箱核心链路已跑通。")
            print("  - 命令执行 ✓")
            print("  - Python 环境 ✓")
            print("  - 有状态确认（文件跨命令持久化）✓")
            print("=" * 60)
        else:
            print("\n✗ 有状态验证失败，请检查输出")

    # with 块结束后，容器自动销毁
    print("\n容器已自动回收 ✓")


if __name__ == "__main__":
    main()
