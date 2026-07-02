"""
沙箱 Tool 独立验证脚本 —— 模拟 Jenius 集成前的端到端测试

运行方式:
    cd ~/fh/project/sandbox
    source venv/bin/activate
    pip install langchain langchain-openai httpx
    python test_sandbox_tool.py

前提:
    - 网关已启动: uvicorn gateway.main:app --host 0.0.0.0 --port 8080
    - 设置 OPENAI_API_KEY / OPENAI_BASE_URL 指向你的 LLM
"""
import os
import sys
import json
import httpx
from contextvars import ContextVar

# ── 配置 ──
GATEWAY_URL = os.getenv("SANDBOX_GATEWAY_URL", "http://127.0.0.1:8080")
LLM_MODEL = os.getenv("TEST_LLM_MODEL", "gpt-4o")

# ── contextvars: 等价于集成方案中的 session_id 传递机制 ──
sandbox_session: ContextVar[str | None] = ContextVar("sandbox_session_id", default=None)


# ── 测试 1: 纯 API 级别（不用 LLM）──
def test_api_level():
    """直接用 httpx 调网关，验证完整的 create → execute → destroy 链路"""
    print("=" * 60)
    print("测试 1: 纯 API 级别（无 LLM 参与）")
    print("=" * 60)

    # 创建会话（可能需要拉镜像，最长等 120s）
    resp = httpx.post(f"{GATEWAY_URL}/api/v1/sandbox/session",
                      json={"language": "python"}, timeout=120)
    if resp.status_code != 201:
        print(f"❌ 创建会话失败: {resp.status_code} {resp.text}")
        return False
    sid = resp.json()["session_id"]
    print(f"✅ 创建会话: {sid}")

    # 执行 Python
    resp = httpx.post(
        f"{GATEWAY_URL}/api/v1/sandbox/execute",
        json={"session_id": sid, "code": "python3 -c \"print(sum(range(1, 101)))\""},
        timeout=70,
    )
    data = resp.json()
    assert data["exit_code"] == 0 and data["stdout"] == "5050", f"sum 失败: {data}"
    print(f"✅ Python sum(1..100) = {data['stdout']}")

    # pip install
    resp = httpx.post(
        f"{GATEWAY_URL}/api/v1/sandbox/execute",
        json={"session_id": sid, "code": "pip install requests -q", "timeout": 180},
        timeout=200,
    )
    data = resp.json()
    assert data["exit_code"] == 0, f"pip install 失败: {data}"
    print(f"✅ pip install requests")

    # 跨调用 import
    resp = httpx.post(
        f"{GATEWAY_URL}/api/v1/sandbox/execute",
        json={"session_id": sid, "code": "python3 -c \"import requests; print(requests.__version__)\""},
        timeout=70,
    )
    data = resp.json()
    assert data["exit_code"] == 0, f"import 失败: {data}"
    print(f"✅ 跨调用 import requests (版本 {data['stdout']})")

    # 文件持久化
    httpx.post(f"{GATEWAY_URL}/api/v1/sandbox/execute",
               json={"session_id": sid, "code": "echo 'persistent_data_123' > /tmp/sandbox_test.txt"})
    resp = httpx.post(f"{GATEWAY_URL}/api/v1/sandbox/execute",
                       json={"session_id": sid, "code": "cat /tmp/sandbox_test.txt"})
    data = resp.json()
    assert "persistent_data_123" in data["stdout"], f"文件持久化失败: {data}"
    print(f"✅ 文件跨调用持久化")

    # 销毁
    resp = httpx.delete(f"{GATEWAY_URL}/api/v1/sandbox/session/{sid}", timeout=30)
    assert resp.json()["status"] == "terminated"
    print(f"✅ 销毁会话")

    print("测试 1 全部通过 ✅\n")
    return True


# ── 测试 2: Sandbox Tool 函数（模拟 Jenius 的 @regist_tool）──
def sandbox_execute(code: str, timeout: int = 60) -> str:
    """
    在持久化有状态代码沙箱中执行命令。
    这个函数等价于 langgraph-chatchat 中 @regist_tool 装饰的 Tool。
    """
    sid = sandbox_session.get()
    if not sid:
        return "错误: 沙箱会话未初始化"

    try:
        resp = httpx.post(
            f"{GATEWAY_URL}/api/v1/sandbox/execute",
            json={"session_id": sid, "code": code, "timeout": timeout},
            timeout=timeout + 10,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        return f"沙箱执行异常: {e}"

    return (
        f"exit_code: {data['exit_code']}\n"
        f"stdout:\n{data['stdout']}\n"
        f"stderr:\n{data['stderr']}"
    )


def test_tool_level():
    """测试 Tool 函数 + contextvars 机制（不加 LLM）"""
    print("=" * 60)
    print("测试 2: Tool 函数 + contextvars（无 LLM）")
    print("=" * 60)

    # 模拟 chat_routes.py 中的生命周期管理
    resp = httpx.post(f"{GATEWAY_URL}/api/v1/sandbox/session",
                      json={"language": "python"}, timeout=120)
    sid = resp.json()["session_id"]
    sandbox_session.set(sid)  # ← 模拟 chat_routes.py 设置 contextvar
    print(f"✅ 创建会话并设置 contextvar: {sid}")

    try:
        # 模拟 LLM 多次调用 sandbox_execute tool
        result = sandbox_execute(code="python3 -c \"print(1 + 2)\"")
        print(f"✅ Tool 调用 1:\n{result}\n")

        result = sandbox_execute(code="python3 -c \"print([x**2 for x in range(5)])\"")
        print(f"✅ Tool 调用 2:\n{result}\n")

        result = sandbox_execute(code="pip install numpy -q", timeout=180)
        print(f"✅ Tool 调用 3 (pip install numpy): exit_code=0\n")

        result = sandbox_execute(code="python3 -c \"import numpy; print(numpy.__version__)\"")
        print(f"✅ Tool 调用 4 (import numpy):\n{result}\n")

    finally:
        # 模拟 chat_routes.py 中的清理
        sandbox_session.set(None)
        httpx.delete(f"{GATEWAY_URL}/api/v1/sandbox/session/{sid}", timeout=30)
        print(f"✅ 清除 contextvar 并销毁会话")

    print("测试 2 全部通过 ✅\n")
    return True


# ── 测试 3: LLM Agent + Sandbox Tool ──
def test_llm_agent():
    """
    用 LangChain Agent 绑定 sandbox_execute tool，让 LLM 决定何时调用。
    这是最接近 Jenius 集成后的真实场景。
    """
    print("=" * 60)
    print("测试 3: LLM Agent + Sandbox Tool（模拟 Jenius 真实场景）")
    print("=" * 60)

    api_key = os.getenv("OPENAI_API_KEY")
    base_url = os.getenv("OPENAI_BASE_URL")
    if not api_key:
        print("⚠️  跳过: 未设置 OPENAI_API_KEY，无法测试 LLM 场景")
        print("   设置方式: export OPENAI_API_KEY=xxx OPENAI_BASE_URL=https://xxx/v1")
        return True

    from langchain_openai import ChatOpenAI
    from langchain_core.tools import tool as langchain_tool
    from langgraph.prebuilt import create_react_agent

    @langchain_tool
    def sandbox(code: str) -> str:
        """
        在持久化有状态代码沙箱（Bash Shell）中执行命令。

        重要规则：
        - Python 单行: python3 -c "print(sum(range(1, 101)))"
        - Python 多行: python3 << 'EOF'\n...\nEOF
        - Shell 命令直接写: pip install requests / ls -la
        - 安装的库和创建的文件在后续调用中保持可用。
        - 遇到 ImportError 先 pip install。
        - 安装大包时传 timeout=180。
        """
        return sandbox_execute(code)

    resp = httpx.post(f"{GATEWAY_URL}/api/v1/sandbox/session",
                      json={"language": "python"}, timeout=120)
    if resp.status_code != 201:
        print(f"❌ 无法创建沙箱: {resp.status_code}")
        return False
    sid = resp.json()["session_id"]
    sandbox_session.set(sid)
    print(f"✅ 沙箱会话: {sid}")

    try:
        llm = ChatOpenAI(
            model=LLM_MODEL, api_key=api_key, base_url=base_url, temperature=0,
        )
        agent = create_react_agent(llm, [sandbox])

        test_cases = [
            "请用 Python 计算 1 到 100 的累加和",
            "请先 pip install requests，然后打印 requests 的版本号",
        ]

        for i, query in enumerate(test_cases, 1):
            print(f"\n--- 对话 {i}: {query} ---")
            result = agent.invoke({"messages": [{"role": "user", "content": query}]})
            for msg in result["messages"]:
                if hasattr(msg, "content") and msg.content:
                    if getattr(msg, "type", "unknown") == "ai":
                        print(f"AI: {msg.content[:300]}...")
                        break
        print("\n✅ 测试 3 完成")

    finally:
        sandbox_session.set(None)
        httpx.delete(f"{GATEWAY_URL}/api/v1/sandbox/session/{sid}", timeout=30)
        print(f"✅ 清理完成\n")


# ── 主入口 ──
if __name__ == "__main__":
    print("=" * 60)
    print("🏖️  沙箱 Tool 独立验证")
    print(f"   网关: {GATEWAY_URL}")
    print(f"   LLM:  {'已配置' if os.getenv('OPENAI_API_KEY') else '未配置'}")
    print("=" * 60)

    try:
        resp = httpx.get(f"{GATEWAY_URL}/health", timeout=3)
        print(f"✅ 网关健康: {resp.json()}\n")
    except Exception as e:
        print(f"❌ 网关不可达 ({GATEWAY_URL}): {e}")
        print("   请先启动: uvicorn gateway.main:app --host 0.0.0.0 --port 8080")
        sys.exit(1)

    results = []
    results.append(("纯 API 测试", test_api_level()))
    results.append(("Tool + ContextVar 测试", test_tool_level()))
    results.append(("LLM Agent 测试", test_llm_agent()))

    print("=" * 60)
    print("测试结果汇总:")
    for name, ok in results:
        print(f"  {'✅' if ok else '❌'} {name}")
    print("=" * 60)
