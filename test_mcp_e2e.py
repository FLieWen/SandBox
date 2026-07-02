"""
MCP 沙箱端到端测试脚本

用法:
    source venv/bin/activate
    python test_mcp_e2e.py

前提:
    - 网关和 MCP Server 已启动
"""
import sys
import time
import asyncio
from mcp import ClientSession
from mcp.client.sse import sse_client

MCP_URL = "http://127.0.0.1:8090/sse"
TOKEN = "sk-sandbox-default-change-me"

OK, FAIL, SKIP = "✅", "❌", "⏭"


async def call(session, session_id, code, timeout=60):
    """调用 sandbox_execute，返回 (exit_code, stdout, stderr)"""
    result = await session.call_tool(
        "sandbox_execute",
        arguments={"session_id": session_id, "code": code, "timeout": timeout},
    )
    text = ""
    for c in result.content:
        if hasattr(c, "text"):
            text = c.text
            break
    exit_code = -999
    stdout = stderr = ""
    for line in text.split("\n"):
        if line.startswith("exit_code: "):
            exit_code = int(line.split(": ")[1])
        elif line == "stdout:":
            pass
        elif line == "stderr:":
            pass
    # Parse properly
    parts = text.split("stderr:\n", 1)
    upper = parts[0]
    stderr = parts[1] if len(parts) > 1 else ""
    if "\nstdout:\n" in upper:
        ec_part, stdout = upper.split("\nstdout:\n", 1)
        exit_code = int(ec_part.split(": ")[1])
    return exit_code, stdout.strip(), stderr.strip()


async def main():
    print("=" * 60)
    print("MCP 沙箱 端到端测试")
    print(f"服务器: {MCP_URL}")
    print("=" * 60)

    async with sse_client(MCP_URL, headers={"Authorization": f"Bearer {TOKEN}"}) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            sid = "e2e-test"

            # ── Test 1: 确保 numpy 可用 ──
            print(f"\n{OK} 检查 numpy ...")
            ec, out, err = await call(session, sid,
                "python3 -c 'import numpy; print(numpy.__version__)'", timeout=30)
            if ec != 0:
                print(f"   需要安装 numpy（这可能需要几分钟）...")
                t0 = time.time()
                ec, out, err = await call(session, sid,
                    "pip install numpy -q", timeout=300)
                dt = time.time() - t0
                print(f"   exit_code={ec} ({dt:.0f}s)")
                if ec != 0:
                    print(f"   stderr: {err[:200]}")
                    return 1
            else:
                print(f"   {OK} numpy {out} 已就绪")

            # ── Test 2: 写 demo.py 到容器 ──
            print(f"\n{OK} 上传 demo.py 到容器 ...")
            with open("demo.py") as f:
                demo_code = f.read()
            # heredoc 写入
            ec, out, err = await call(session, sid,
                f"cat > /workspace/demo.py << 'ENDOFPYTHON'\n{demo_code}\nENDOFPYTHON",
                timeout=30)
            print(f"   exit_code={ec}")
            if ec != 0:
                print(f"   stderr: {err[:200]}")
                return 1

            # ── Test 3: 运行 demo.py ──
            print(f"\n{OK} 运行 demo.py ...")
            t0 = time.time()
            ec, out, err = await call(session, sid,
                "cd /workspace && python3 demo.py", timeout=120)
            dt = time.time() - t0
            print(f"   exit_code={ec} ({dt:.0f}s)")

            if ec == 0:
                print(f"   ---- 沙箱输出 ----")
                for line in out.split("\n"):
                    print(f"   {line}")
                print(f"   ---- 输出结束 ----")
            else:
                print(f"   stdout: {out[:300]}")
                print(f"   stderr: {err[:300]}")

            # ── Test 4: 验证文件持久化 ──
            print(f"\n{OK} 验证生成的文件 ...")
            ec, out, err = await call(session, sid,
                "ls -la /workspace/sensor_data.npz /workspace/report.txt 2>&1",
                timeout=30)
            print(f"   exit_code={ec}")
            for line in out.split("\n")[:5]:
                print(f"   {line}")

            # ── Test 5: 读报告内容 ──
            print(f"\n{OK} 读取报告 ...")
            ec, out, err = await call(session, sid,
                "cat /workspace/report.txt", timeout=30)
            print(f"   exit_code={ec}")
            for line in out.split("\n"):
                print(f"   {line}")

            # ── Test 6: 隔离验证（不同 session_id 应看不到文件）──
            print(f"\n{OK} 隔离验证（新 session_id）...")
            ec, out, err = await call(session, "e2e-test-isolated",
                "ls /workspace/report.txt 2>&1", timeout=30)
            if ec != 0:
                print(f"   exit_code={ec}（隔离正常——新容器没有该文件）")
            else:
                print(f"   {FAIL} 隔离失败！新容器不应看到 report.txt")

    print("\n" + "=" * 60)
    print("测试完成")
    print("=" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
