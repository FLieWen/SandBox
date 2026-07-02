# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

This is the **Jenius Sandbox Gateway** — a standalone service that manages Docker-based code execution sandboxes. It sits between the Jenius LLM platform (langgraph-chatchat) and OpenHands agent-server containers, providing a stateful code execution environment.

**Three-layer architecture:**
```
Jenius LLM Agent  ──HTTP──▶  Sandbox Gateway (this repo)  ──Docker SDK──▶  OpenHands agent-server containers
```

The gateway is designed as the **single swap point** — the container runtime (OpenHands, Piston, E2B) can be replaced without touching the LLM layer.

## Key Commands

```bash
# Start gateway (MUST be run in a shell with docker group membership)
cd ~/fh/project/sandbox
source venv/bin/activate
uvicorn gateway.main:app --host 0.0.0.0 --port 8080
# ⚠ NEVER use --reload: it kills the process on file change, losing all in-memory sessions

# Health check
curl http://127.0.0.1:8080/health

# Test flow
curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/session \
  -H 'Content-Type: application/json' -d '{"language": "python"}'
# → {"session_id":"sandbox-xxx",...}

curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/execute \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"sandbox-xxx","code":"python3 -c \"print(1+1)\""}'
# → {"exit_code":0,"stdout":"2","stderr":""}

curl -s -X DELETE http://127.0.0.1:8080/api/v1/sandbox/session/sandbox-xxx
```

## Code Architecture

```
gateway/
├── main.py              # FastAPI app: 3 endpoints, health, lifespan (GC start/stop)
├── sandbox_manager.py   # Core: Docker container lifecycle + async protocol wrapper
├── models.py            # Pydantic request/response models
├── config.py            # All settings via pydantic-settings, overridable via SANDBOX_GW_* env vars
├── gc.py                # Background asyncio task: scans idle sessions, recycles via destroy_session
└── requirements.txt     # fastapi, uvicorn, docker, httpx, pydantic-settings
```

### Gateway API endpoints

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/api/v1/sandbox/session` | Create container, return session_id |
| POST | `/api/v1/sandbox/execute` | Execute code in session's container |
| DELETE | `/api/v1/sandbox/session/{id}` | Destroy container, release resources |
| GET | `/api/v1/sandbox/sessions` | List active sessions (debug) |
| GET | `/health` | Health check with active_sessions count |

### Container protocol (critical detail)

The gateway communicates with the OpenHands agent-server container via an **async start + event polling** protocol, NOT a simple request-response:

1. `POST /api/bash/start_bash_command` with `{"command": "..."}` → returns `command_id`
2. Poll `GET /api/bash/bash_events/search?command_id__eq=<id>&kind__eq=BashOutput&sort_order=TIMESTAMP&limit=100` until `exit_code != null`
3. Response format: `{"items": [{"stdout": "...", "stderr": "...", "exit_code": 0}], "next_page_id": null}`

The gateway (`sandbox_manager.execute()`) wraps this async protocol into a synchronous HTTP response. The caller sees one blocking request; internally the gateway polls with configurable interval.

### Session lifecycle

- **Create**: `POST /session` → Docker run with resource limits (512m mem, 1 CPU, cap_drop), wait for container health check
- **Execute**: `POST /execute` → forward to container, poll events, return combined output
- **Destroy**: `DELETE /session/{id}` → `docker stop`, pop from sessions dict
- **GC**: Background task every 60s, kills sessions idle for >30min (1800s)

## Important Gotchas

### Bash shell sandbox — Python must be wrapped
The container runs a **bash shell**, not a Python interpreter. Python code MUST use `python3 -c "..."` (single-line) or heredoc (multi-line). Raw Python statements like `print(1+1)` fail with shell syntax errors.

### Docker permissions
- Gateway must run in a shell with `docker` group membership (`sudo usermod -aG docker $USER` then re-login)
- `newgrp docker` only affects child shells, not the current one

### No --reload for stateful services
uvicorn `--reload` restarts the process on file change, destroying all in-memory session state. For dev, restart manually.

### network_mode: "none" breaks port mapping
Setting `network_mode: "none"` disables port mapping entirely — the host cannot reach the container's API. Use `bridge` + iptables for network isolation instead.

### read_only_rootfs can break containers
The agent-server writes to `/tmp`, logs, etc. Read-only rootfs needs volume mounts to work.

## Configuration

All settings in `gateway/config.py`, overridable via `SANDBOX_GW_*` environment variables:

| Env var | Default | Description |
|---------|---------|-------------|
| `SANDBOX_GW_SANDBOX_IMAGE` | `ghcr.io/openhands/agent-server:latest-python` | Container image |
| `SANDBOX_GW_MAX_MEMORY` | `512m` | Per-container memory limit |
| `SANDBOX_GW_MAX_CPU` | `1.0` | Per-container CPU limit |
| `SANDBOX_GW_HOST_PORT_START` | `8011` | Host port range start |
| `SANDBOX_GW_HOST_PORT_END` | `8100` | Host port range end |
| `SANDBOX_GW_ENABLE_NETWORK` | `true` | Container external network access |
| `SANDBOX_GW_GC_INTERVAL_SECONDS` | `60` | GC scan interval |
| `SANDBOX_GW_SESSION_IDLE_TIMEOUT_SECONDS` | `1800` | Idle session TTL (30min) |
| `SANDBOX_GW_COMMAND_TIMEOUT` | `60` | Command execution timeout |

## Related Projects & Documents

| Path | Purpose |
|------|---------|
| `/home/fh/fh/project/langgraph-chatchat/` | Jenius LLM platform (the upstream consumer of this gateway) |
| `INTEGRATION_PLAN.md` | Step-by-step plan for integrating the gateway into Jenius as a LangChain Tool |
| `CAPACITY_CONTROL_PLAN.md` | Reference design for adding 20-container concurrency limit with queuing |
| `ARCHITECTURE.md` | Full architecture document with POC history, test results, and protocol details |
| `poc_sandbox.py` | Original POC script using OpenHands DockerWorkspace SDK directly |
| `gateway/README.md` | Gateway-specific README with API examples |

## Testing without LangChain

The gateway can be fully tested standalone with curl — no LLM or Jenius needed:

```bash
SID=$(curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/session \
  -H 'Content-Type: application/json' -d '{"language":"python"}' | python3 -c "import sys,json;print(json.load(sys.stdin)['session_id'])")

# Basic Python execution
curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/execute \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"'"$SID"'","code":"python3 -c \"print(sum(range(1,101)))\""}'

# Verify statefulness: install then import
curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/execute \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"'"$SID"'","code":"pip install requests"}'
curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/execute \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"'"$SID"'","code":"python3 -c \"import requests; print(requests.__version__)\""}'

# Large packages need increased timeout
curl -s -X POST http://127.0.0.1:8080/api/v1/sandbox/execute \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"'"$SID"'","code":"pip install numpy","timeout":180}'

# Cleanup
curl -s -X DELETE http://127.0.0.1:8080/api/v1/sandbox/session/$SID
```
