# 沙箱 MCP Server 启动指南

## 快速启动

```bash
cd ~/fh/project/sandbox && source venv/bin/activate

# 1. 杀死旧进程
pkill -9 -f mcp_server.server 2>/dev/null
pkill -9 -f "gateway.main" 2>/dev/null

# 2. 启动网关（终端 1）
uvicorn gateway.main:app --host 127.0.0.1 --port 8080

# 3. 启动 MCP Server（终端 2）
python -m mcp_server.server
```

## 环境变量

```bash
# 必改
export SANDBOX_MCP_TOKEN=sk-sandbox-你的随机token

# 可选（都有默认值）
export SANDBOX_MCP_PORT=8090
export SANDBOX_MCP_MAX_SANDBOXES=20
export SANDBOX_MCP_IDLE_TIMEOUT=1800      # 闲置 30 分钟回收
export SANDBOX_GATEWAY_URL=http://127.0.0.1:8080
export SANDBOX_GW_MAX_SESSIONS=20
export SANDBOX_GW_COMMAND_TIMEOUT=180
```

## systemd（生产环境）

```bash
# 安装
sudo cp deploy/*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now sandbox-gateway sandbox-mcp

# 日常操作
sudo systemctl restart sandbox-mcp    # 重启 MCP
journalctl -u sandbox-mcp -f          # 查看日志
```

## 对接客户端

**Claude Desktop** — 配置文件 `claude_desktop_config.json`：

```json
{
  "mcpServers": {
    "sandbox": {
      "url": "http://<IP>:8090/sse",
      "headers": {
        "Authorization": "Bearer <TOKEN>"
      }
    }
  }
}
```

配置后完全退出 Claude Desktop 再重新打开。右下角 🔨 出现 `sandbox_execute` 即成功。

**langgraph-chatchat** — `mcp_conf` 表插入一行：

```sql
INSERT INTO mcp_conf (url, transport, name, is_use, kwargs)
VALUES ('http://<IP>:8090/sse', 'sse', 'sandbox', 1,
        '{"headers": {"Authorization": "Bearer <TOKEN>"}}');
```

## 验证

```bash
# 401（无 Token 拒绝）
curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8090/sse

# 200（Token 正确）
curl -s -o /dev/null -w "%{http_code}" -H "Authorization: Bearer <TOKEN>" http://127.0.0.1:8090/sse

# MCP Inspector 调试
npx @modelcontextprotocol/inspector
```

## Tool 使用要点

**sandbox_execute(session_id, code, timeout)**:
- 沙箱是 Bash Shell，Python 代码必须用 `python3 -c "..."` 或 heredoc 包装
- 写文件用 `/workspace` 或 `/tmp`，根目录 `/` 只读
- 同 `session_id` 共享容器：安装的库/创建的文件跨调用保持
- 大包安装传 `timeout=180`
- 闲置 30 分钟容器自动回收

## 故障速查

| 现象 | 解决 |
|------|------|
| Claude 连不上 (421) | `server.py` 的 `allowed_hosts` 加服务器 IP |
| 401 | Token 不匹配 |
| 沙箱创建失败 | 检查网关是否在跑：`curl 127.0.0.1:8080/health` |
| 写文件权限错误 | 改用 `/workspace` 或 `/tmp` |
