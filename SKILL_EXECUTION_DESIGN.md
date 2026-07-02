# 沙箱 Skill 远程执行功能 — 完整修改文档

> 版本: v1.0 | 日期: 2026-06-22 | 状态: 待实现

---

## 一、功能概述

在现有沙箱 MCP 基础上新增 `sandbox_run_skill` 工具。LLM 传入一个 Skill 压缩包 URL，沙箱自动**下载 → 解压 → 安装依赖 → 执行入口 → 返回结果**。

### 典型对话流程

```
用户: "帮我跑一下这个数据分析 skill: https://oss.example.com/skills/analyze.tar.gz"

LLM → sandbox_run_skill(url="https://oss.example.com/skills/analyze.tar.gz")
     → 下载 → 解压 → pip install -r requirements.txt → bash run.sh
     → 返回: exit_code=0, stdout="分析完成, 平均气温 24.7°C"
```

---

## 二、业务决策

| # | 决策点 | 选择 | 说明 |
|---|--------|------|------|
| 1 | URL 鉴权 | **不鉴权** | URL 自带签名（OSS Presigned URL / 内网链接），沙箱 curl 直连 |
| 2 | 入口优先级 | `run.sh`(bash) > `main.py`(python3) | run.sh 最高优先，适合有复杂启动逻辑的场景 |
| 3 | 大小限制 | **50MB** | curl `--max-filesize 52428800`，防恶意下载 |
| 4 | 依赖安装 | **自动** | 入口文件同级目录存在 `requirements.txt` 时，先 `pip install -r` |
| 5 | 超时 | **300s** | 覆盖下载(120s) + 依赖安装 + 执行 |
| 6 | 结果格式 | 与 `sandbox_execute` 一致 | `exit_code / stdout / stderr` |

---

## 三、执行流程

```
sandbox_run_skill(session_id="th-001", url="https://.../skill.tar.gz?sign=xxx", timeout=300)
  │
  ▼
┌──────────────────────────────────────────────────────┐
│  MCP Server (mcp_server/server.py)                   │
│                                                      │
│  1. pool.get_or_create("th-001")  ← 复用沙箱容器      │
│                                                      │
│  2. 拼装 Shell 脚本, 通过                            │
│     POST /execute 在容器内执行:                        │
│     ┌──────────────────────────────────────┐         │
│     │ # 下载 (50MB 上限)                     │         │
│     │ curl -L --max-filesize 52428800       │         │
│     │   -o /workspace/.skill_pkg "$URL"    │         │
│     │                                       │         │
│     │ # 解压                                  │         │
│     │ tar xzf / unzip → .skill_dir/          │         │
│     │                                       │         │
│     │ # 查找入口 (run.sh > main.py)          │         │
│     │ ENTRY = find -name run.sh ||           │         │
│     │         find -name main.py             │         │
│     │                                       │         │
│     │ # 自动安装依赖                          │         │
│     │ if [ -f requirements.txt ] →           │         │
│     │   pip install -r requirements.txt      │         │
│     │                                       │         │
│     │ # 执行                                  │         │
│     │ bash run.sh / python3 main.py          │         │
│     └──────────────────────────────────────┘         │
│                                                      │
│  3. 轮询获取 exit_code/stdout/stderr                 │
│                                                      │
│  4. 清理: rm -rf .skill_pkg .skill_dir               │
│     (fire-and-forget, 失败不影响结果)                  │
└──────────────────────────────────────────────────────┘
  │
  ▼
返回: exit_code/stdout/stderr
```

---

## 四、改动文件

| 文件 | 操作 | 行数 | 说明 |
|------|------|------|------|
| `mcp_server/server.py` | 修改 | +80 | 新增 `sandbox_run_skill` 工具 |
| `test_mcp_e2e.py` | 修改 | +30 | 新增 skill 执行测试用例 |

**不改**: `gateway/`、其他 MCP 文件、langgraph-chatchat。

---

## 五、新增代码

### 5.1 新增工具: `sandbox_run_skill`

**位置**: `mcp_server/server.py`，放在 `sandbox_execute` 函数之后、启动入口之前。

```python
@mcp.tool()
async def sandbox_run_skill(
    session_id: str,
    url: str,
    timeout: int = 300,
) -> str:
    """
    从远程 URL 下载 Skill 压缩包并在沙箱中执行。

    Skill 约定:
    - 压缩包格式: .tar.gz / .tgz / .zip
    - 入口文件优先级: run.sh (bash) > main.py (python3)
    - 入口文件同级存在 requirements.txt 时自动 pip install -r
    - 下载大小限制: 50MB

    执行步骤:
    1. 下载压缩包到 /workspace
    2. 自动识别格式并解压
    3. 查找入口文件 (run.sh > main.py)
    4. 自动安装 requirements.txt（如果存在）
    5. 执行入口文件
    6. 返回结果并清理临时文件

    参数:
    - session_id: 会话 ID（由系统自动注入）
    - url: Skill 压缩包 URL（通常为 OSS Presigned URL）
    - timeout: 超时秒数（默认 300）

    返回: exit_code / stdout / stderr
    """
    import shlex

    info = await pool.get_or_create(session_id)

    # ═══ 拼装沙箱内执行的 Shell 脚本 ═══
    download_script = r"""
set -e
WORKDIR=/workspace
cd "$WORKDIR"
rm -rf .skill_pkg .skill_dir 2>/dev/null
mkdir -p .skill_dir

# === 1. 下载压缩包 (50MB 上限) ===
echo "[skill] downloading..."
curl -L --connect-timeout 30 --max-time 120 \
  --max-filesize 52428800 \
  -o .skill_pkg "{URL}"

# === 2. 判断格式并解压 ===
echo "[skill] extracting..."
if tar tf .skill_pkg >/dev/null 2>&1; then
    tar xzf .skill_pkg -C .skill_dir
else
    unzip -q .skill_pkg -d .skill_dir
fi

# === 3. 查找入口文件 (run.sh > main.py) ===
ENTRY=""
if ENTRY=$(find .skill_dir -name run.sh -type f 2>/dev/null | head -1) && [ -n "$ENTRY" ]; then
    RUNNER=bash
elif ENTRY=$(find .skill_dir -name main.py -type f 2>/dev/null | head -1) && [ -n "$ENTRY" ]; then
    RUNNER=python3
else
    echo "[skill] ERROR: no entry point (run.sh or main.py) found"
    echo "Archive contents:"
    find .skill_dir -type f | head -20
    exit 1
fi
echo "[skill] entry: $ENTRY (runner: $RUNNER)"

# === 4. 自动安装依赖 ===
REQ_FILE="$(dirname "$ENTRY")/requirements.txt"
if [ -f "$REQ_FILE" ]; then
    echo "[skill] installing dependencies from $REQ_FILE"
    pip install -r "$REQ_FILE" -q
else
    echo "[skill] no requirements.txt, skipping dependency install"
fi

# === 5. 执行入口 ===
echo "[skill] running..."
cd "$(dirname "$ENTRY")"
exec $RUNNER "$(basename "$ENTRY")"
""".replace("{URL}", shlex.quote(url))  # shlex.quote 防命令注入

    # Step A: 下载 + 解压 + 依赖安装 + 执行
    async with httpx.AsyncClient(timeout=timeout + 120) as client:
        resp = await client.post(
            f"{GATEWAY_URL}/api/v1/sandbox/execute",
            json={
                "session_id": info.gateway_session_id,
                "code": download_script,
                "timeout": timeout,
            },
        )
        resp.raise_for_status()
        data = resp.json()

    result = (
        f"exit_code: {data['exit_code']}\n"
        f"stdout:\n{data['stdout']}\n"
        f"stderr:\n{data['stderr']}"
    )

    # Step B: 清理临时文件 (fire-and-forget, 失败不影响结果)
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            await client.post(
                f"{GATEWAY_URL}/api/v1/sandbox/execute",
                json={
                    "session_id": info.gateway_session_id,
                    "code": "rm -rf /workspace/.skill_pkg /workspace/.skill_dir",
                    "timeout": 10,
                },
            )
    except Exception:
        pass

    return result
```

### 5.2 关键设计点

**命令注入防护**: 使用 `shlex.quote(url)` 对 URL 做 Shell 转义，防止恶意 URL 注入命令。

**Shell 脚本可靠性**:
- `set -e`: 任意命令失败立即退出，不会继续执行后面的步骤
- 每个步骤都有 `echo` 日志，方便排查问题
- `find ... | head -1`: 取第一个匹配文件，避免多个入口冲突

**超时分配**:
```
总 timeout = 300s
  ├── 下载: --max-time 120s + --connect-timeout 30s
  ├── 解压: 快, 几秒
  ├── pip install: 可能在 60-120s
  └── 执行: 剩余时间
```

**两阶段执行**:
- Step A: 下载 + 执行, 用完整 timeout (300s)
- Step B: 清理, 独立请求 timeout=10s, fire-and-forget

---

## 六、Skill 规范

### 6.1 压缩包要求

```
skill.tar.gz (或 .zip)
  │
  ├── run.sh          ← 入口 (bash) — 优先级最高
  │   或
  ├── main.py         ← 入口 (python3) — run.sh 不存在时使用
  │
  ├── requirements.txt ← 可选, 依赖声明 (pip install -r)
  │
  └── ...其他文件      ← 入口可引用
```

### 6.2 示例: 数据分析 Skill

```bash
# run.sh
#!/bin/bash
echo "Analyzing data..."
python3 analyze.py
```

```python
# analyze.py (由 run.sh 调用)
import numpy as np
data = [1, 2, 3, 4, 5]
print(f"mean={np.mean(data)}, std={np.std(data)}")
```

```txt
# requirements.txt
numpy
```

打包: `tar czf analyze.tar.gz run.sh analyze.py requirements.txt`

上传到 OSS 后获得 Presigned URL:

```
https://oss.example.com/skills/analyze.tar.gz?AWSAccessKeyId=xxx&Signature=yyy&Expires=...
```

### 6.3 最简 Skill（单文件 main.py）

```python
# main.py — 无需 requirements.txt
print("Hello from skill!")
```

打包: `tar czf hello.tar.gz main.py`

---

## 七、异常场景处理

| 场景 | 行为 | 返回 |
|------|------|------|
| URL 不可达 | curl 失败 → `set -e` 触发退出 | exit_code≠0, stderr=curl 错误 |
| 文件超过 50MB | curl `--max-filesize` 中断 | exit_code≠0, stderr=cURL error |
| 非 tar/zip 格式 | tar+unzip 都失败 → exit 1 | exit_code=1 |
| 无入口文件 | find 找不到 → exit 1 | exit_code=1, stdout=包内文件列表 |
| pip install 失败 | `set -e` 触发退出 | exit_code≠0, stderr=pip 错误 |
| 执行超时 | 网关 180s 硬上限 (可改环境变量) | exit_code=-1 |
| session_id 无效 | gateway 返回 404 | RuntimeError |
| 网关容量满 (503) | gateway Semaphore 满 | RuntimeError("网关容量已满") |

---

## 八、验证

### 8.1 创建测试 Skill

```bash
# 1. 创建测试 skill
mkdir /tmp/test_skill
cat > /tmp/test_skill/run.sh << 'EOF'
#!/bin/bash
echo "=== Skill Started ==="
echo "Date: $(date)"
python3 -c "import sys; print('Python', sys.version)"
echo "=== Skill Done ==="
EOF
chmod +x /tmp/test_skill/run.sh

# 2. 创建 requirements.txt
cat > /tmp/test_skill/requirements.txt << 'EOF'
requests
EOF

# 3. 打包
cd /tmp/test_skill && tar czf /tmp/test_skill.tar.gz .

# 4. 启动简易 HTTP 服务
cd /tmp && python3 -m http.server 9999 &
```

### 8.2 MCP 客户端测试

```python
# test_skill_exec.py
import asyncio
from mcp import ClientSession
from mcp.client.sse import sse_client

async def test():
    async with sse_client(
        "http://127.0.0.1:8090/sse",
        headers={"Authorization": "Bearer sk-sandbox-default-change-me"}
    ) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            result = await session.call_tool("sandbox_run_skill", arguments={
                "session_id": "skill-test",
                "url": "http://192.168.15.93:9999/test_skill.tar.gz",
            })

            for c in result.content:
                if hasattr(c, "text"):
                    print(c.text)

asyncio.run(test())
```

### 8.3 Claude Desktop 测试

> 帮我在沙箱里执行这个 skill：http://192.168.15.93:9999/test_skill.tar.gz

预期输出:

```
exit_code: 0
stdout:
[skill] downloading...
[skill] extracting...
[skill] entry: .skill_dir/run.sh (runner: bash)
[skill] installing dependencies from .skill_dir/requirements.txt
[skill] running...
=== Skill Started ===
Date: Sun Jun 22 01:45:00 UTC 2026
Python 3.13.14
=== Skill Done ===
stderr:
```

---

## 九、后续可选优化

- **Skill 缓存**: 同一 URL 下载过的 Skill 缓存到宿主机，避免重复下载
- **进度回调**: 长耗时 Skill 通过 MCP 通知机制推送中间进度
- **Skill 元数据**: Skill 压缩包内含 `skill.json`，声明名称/版本/超时等
- **白名单**: 限制可下载的 URL 域名范围（安全加固）
