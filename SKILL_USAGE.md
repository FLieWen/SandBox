# 沙箱 Skill 执行 — 使用与测试指南

## 一、功能说明

`sandbox_run_skill` 是 MCP Server 新增的工具。传入一个 Skill 压缩包 URL，沙箱自动完成：

```
下载压缩包 → 解压 → 找入口文件 → 自动装依赖 → 执行 → 清理 → 返回结果
```

与 `sandbox_execute` 使用**同一个 session_id**，共享已有容器环境（前面 pip install 的库直接可用）。

## 二、Skill 格式规范

### 压缩包要求

- 格式：`.tar.gz` / `.tgz` / `.zip`
- 大小限制：**≤ 50MB**（超过会被拒绝）

### 入口文件（自动识别）

沙箱按以下优先级自动查找入口，无需固定命名：

| 层级 | 匹配规则 | 执行方式 |
|------|----------|----------|
| 第 1 层 | `run.sh` / `start.sh` / `entry.sh` / `setup.sh` | `bash` |
| 第 2 层 | `main.py` / `app.py` / `run.py` / `start.py` | `python3` |
| 第 3 层 | 任意 `*.sh` 文件（第一个找到的） | `bash` |
| 第 4 层 | 任意 `*.py` 文件（第一个找到的） | `python3` |

### 可选依赖

入口文件同级目录下放 `requirements.txt`，执行入口前会自动 `pip install -r`。

### 最简示例

```bash
# 单文件 Skill: hello.tar.gz
#   └── main.py         # print("Hello from Skill!")
```

```bash
# 完整 Skill: analyze.tar.gz
#   ├── run.sh          # bash 入口 (优先执行)
#   ├── analyze.py      # 被 run.sh 调用
#   └── requirements.txt  # numpy
```

## 三、创建并测试 Skill

### 3.1 创建测试 Skill

```bash
mkdir /tmp/my_skill
cat > /tmp/my_skill/run.sh << 'EOF'
#!/bin/bash
echo "=== My Skill ==="
echo "Date: $(date)"
python3 -c "import sys; print('Python', sys.version.split()[0])"
echo "=== Done ==="
EOF
chmod +x /tmp/my_skill/run.sh

# 可选: 加依赖
cat > /tmp/my_skill/requirements.txt << 'EOF'
requests
EOF

# 打包
cd /tmp/my_skill && tar czf /tmp/my_skill.tar.gz .
```

### 3.2 启动 HTTP 托管

```bash
# 容器能访问的地址 (docker bridge 网关注: 172.17.0.1)
cd /tmp && python3 -m http.server 9999 &
# Skill URL: http://172.17.0.1:9999/my_skill.tar.gz
```

### 3.3 MCP 客户端测试

```python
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
                "session_id": "skill-test-001",
                "url": "http://172.17.0.1:9999/my_skill.tar.gz",
                "timeout": 300,
            })
            for c in result.content:
                if hasattr(c, "text"):
                    print(c.text)

asyncio.run(test())
```

### 3.4 Claude Desktop 测试

> 帮我在沙箱里执行这个 Skill：http://172.17.0.1:9999/my_skill.tar.gz

## 四、工具签名为 `sandbox_run_skill`

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `session_id` | str | 必填 | 会话 ID（系统自动注入） |
| `url` | str | 必填 | Skill 压缩包 URL |
| `timeout` | int | 300 | 超时秒数 |

返回格式与 `sandbox_execute` 一致：

```
exit_code: 0
stdout:
[skill] downloading...
[skill] extracting...
[skill] entry: .skill_dir/run.sh (runner: bash)
[skill] installing dependencies from .skill_dir/requirements.txt
[skill] running...
=== My Skill ===
Date: ...
=== Done ===
stderr:
...
```

## 五、执行过程日志

沙箱内 Shell 脚本会输出带 `[skill]` 前缀的步骤日志，方便排查：

| 日志 | 步骤 |
|------|------|
| `[skill] downloading...` | 下载压缩包 |
| `[skill] extracting...` | 解压 |
| `[skill] entry: ...` | 找到入口文件 |
| `[skill] installing dependencies from ...` | pip install -r |
| `[skill] no requirements.txt, skipping...` | 无依赖声明 |
| `[skill] running...` | 执行入口 |
| `[skill] ERROR: ...` | 异常 |

## 六、异常排查

| 现象 | 原因 | 解决 |
|------|------|------|
| `curl: (7) Failed to connect` | URL 不可达 | 检查 HTTP 服务是否启动，IP 容器内是否可达 |
| `curl: (63) Maximum file size exceeded` | 压缩包超 50MB | 减小 Skill 体积 |
| `[skill] ERROR: no entry point` | 包里没有 run.sh 或 main.py | 确认入口文件在压缩包根目录 |
| `exit_code: 7` | curl 连接失败 | 网络问题，检查容器联网 |
| 依赖安装超时 | pip install 太久 | 精简依赖或增加 timeout |

## 七、运行前提

```bash
# 确保 Gateway + MCP Server 已启动（一条命令）
cd ~/fh/project/sandbox && source venv/bin/activate && \
pkill -9 -f "gateway.main" 2>/dev/null; pkill -9 -f mcp_server.server 2>/dev/null; sleep 1 && \
sg docker -c "bash -c 'source venv/bin/activate && nohup uvicorn gateway.main:app --host 127.0.0.1 --port 8080 &'" && \
sleep 3 && \
nohup python -m mcp_server.server &

# 验证
curl http://127.0.0.1:8080/health
curl -H "Authorization: Bearer sk-sandbox-default-change-me" http://127.0.0.1:8090/sse
```
