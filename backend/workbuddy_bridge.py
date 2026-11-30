"""WorkBuddy OpenAI-compatible bridge.

把 OpenAI ``/v1/chat/completions`` 请求转成 CodeBuddy CLI 的 ``-p`` 调用，
再把结果包装回 OpenAI 响应。项目 Admin 的「WorkBuddy (本机)」provider
默认指向 http://127.0.0.1:3000/v1 —— 本服务就是那个端点。

启动：
    cd backend && .venv/bin/python workbuddy_bridge.py

环境变量：
    WORKBUDDY_CLI              CLI 路径，默认 codebuddy
    WORKBUDDY_DEFAULT_MODEL    默认模型，默认 balanced-model
    WORKBUDDY_BRIDGE_PORT      监听端口，默认 3000
    WORKBUDDY_BRIDGE_TIMEOUT   单次 CLI 调用超时秒数，默认 300
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from config import load_env

load_env()

_WRAPPED_CLI = os.path.expanduser("~/.local/bin/codebuddy")
CLI = os.environ.get("WORKBUDDY_CLI") or (
    _WRAPPED_CLI if os.path.exists(_WRAPPED_CLI) else "codebuddy"
)
DEFAULT_MODEL = os.environ.get("WORKBUDDY_DEFAULT_MODEL", "balanced-model")
PORT = int(os.environ.get("WORKBUDDY_BRIDGE_PORT", "3000"))
TIMEOUT = int(os.environ.get("WORKBUDDY_BRIDGE_TIMEOUT", "300"))
API_KEY = os.environ.get("WORKBUDDY_API_KEY", "").strip()

# CLI 2.188 实际支持的模型（来自 codebuddy --help）
MODELS = [
    "fast-model",
    "balanced-model",
    "deep-model",
    "hy4std",
    "hy4flash-free",
    "hy4flash",
    "deepseek-v4.1-flash",
    "glm-5.4",
    "glm-5.3",
    "glm-5.3-flash",
    "glm-5.2",
    "space-bunny",
    "minimax-m3.1-flash",
    "kimi-k3.1-pro",
    "kimi-k3-1",
    "kimi-k2.8-preview",
    "deepseek-v4-pro",
    "step-5-preview",
    "mimo-v2.6-pro",
]

# 项目 Admin provider 里的历史模型名 → CLI 当前模型名
ALIASES = {
    "workbuddy": "balanced-model",
    "hy4-preview-f": "hy4std",
    "hy3": "hy4std",
    "hy3-x": "deep-model",
    "minimax-m3": "minimax-m3.1-flash",
    "minimax-m2.7": "minimax-m3.1-flash",
    "kimi-k3-1": "kimi-k3-1",
    "kimi-k2.7": "kimi-k2.8-preview",
    "kimi-k2.6": "kimi-k2.8-preview",
    "glm-5.1": "glm-5.2",
    "glm-5v-turbo": "balanced-model",
    "deepseek-v4.1-flash": "deepseek-v4.1-flash",
}

TOOL_PROTOCOL = """# Tool calling
When a tool is needed, reply with exactly one JSON object and nothing else:
{"thought":"<short reasoning>","action":{"name":"<tool_name>","args":{...}}}
If no tool is needed, answer normally as plain text. Do not wrap JSON in markdown.

Available tools:
{tools}
"""

app = FastAPI(title="WorkBuddy bridge", docs_url=None, redoc_url=None)


def _text_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return "" if content is None else str(content)


def _resolve_model(model: str) -> str:
    name = (model or "").strip() or DEFAULT_MODEL
    resolved = ALIASES.get(name, name)
    return resolved if resolved in MODELS else DEFAULT_MODEL


def _flatten_messages(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> tuple[str, str]:
    system_parts: list[str] = []
    dialog: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        content = _text_content(msg.get("content"))
        if role == "system":
            system_parts.append(content)
            continue
        if role == "tool":
            content = f"[tool result]\n{content}"
        elif msg.get("tool_calls"):
            names = []
            for call in msg.get("tool_calls") or []:
                if isinstance(call, dict):
                    fn = call.get("function") or {}
                    names.append(f"{fn.get('name')}({fn.get('arguments')})")
            content = (content + "\n" if content else "") + "[assistant tool calls] " + " ".join(names)
        dialog.append(f"[{role}]\n{content}")

    if tools:
        rows = []
        for item in tools:
            fn = (item.get("function") or item) if isinstance(item, dict) else {}
            params = json.dumps(fn.get("parameters") or {}, ensure_ascii=False, separators=(",", ":"))
            rows.append(f"- {fn.get('name')}: {fn.get('description', '')}\n  args: {params}")
        # 模板里的 JSON 示例含 {thought}/{action}/{...} 花括号，不能用 str.format
        system_parts.append(TOOL_PROTOCOL.replace("{tools}", "\n".join(rows)))

    return "\n\n".join(p for p in system_parts if p.strip()), "\n\n".join(dialog)


def _cli_env() -> dict[str, str]:
    """构造干净的 CLI 子进程环境。

    WorkBuddy agent 进程会注入一批 ``CODEBUDDY_*`` / ``WORKBUDDY_*`` 变量
    （如 ``CODEBUDDY_API_KEY_HELPER_DISABLED=1``、``WORKBUDDY_CONFIG_DIR``、
    ``NODE_OPTIONS`` shim），桥接若继承它们，CLI 会读不到用户在自己终端
    完成的登录，报 "Authentication required"。这里只保留基础环境变量，
    让桥接无论在哪里启动都能复用同一份登录态。
    """
    keep = {"HOME", "USER", "PATH", "LANG", "LC_ALL", "TERM", "TMPDIR", "SHELL"}
    env = {k: v for k, v in os.environ.items() if k in keep}
    env.setdefault("HOME", os.path.expanduser("~"))
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin")
    local_bin = os.path.join(env["HOME"], ".local", "bin")
    if local_bin not in env["PATH"].split(":"):
        env["PATH"] = local_bin + ":" + env["PATH"]
    return env


def _call_cli(system: str, prompt: str, model: str) -> str:
    argv = [
        CLI,
        "-p",
        "--output-format",
        "text",
        "--tools",
        "",
        "--no-session-persistence",
        "--model",
        model,
    ]
    if system.strip():
        argv += ["--system-prompt", system]
    argv.append(prompt)
    proc = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
        env=_cli_env(),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-800:]
        raise RuntimeError(f"CodeBuddy CLI 退出码 {proc.returncode}: {detail}")
    text = (proc.stdout or "").strip()
    if not text:
        raise RuntimeError("CodeBuddy CLI 返回空内容（请先执行 codebuddy 登录）")
    return text


def _loads_loose(text: str) -> dict[str, Any] | None:
    raw = text.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:].strip()
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _tool_calls(text: str) -> list[dict[str, Any]] | None:
    data = _loads_loose(text)
    if not data:
        return None
    action = data.get("action")
    if not isinstance(action, dict):
        return None
    name = str(action.get("name") or "").strip()
    if not name:
        return None
    args = action.get("args") if isinstance(action.get("args"), dict) else {}
    return [
        {
            "id": "call_" + uuid.uuid4().hex[:12],
            "type": "function",
            "function": {
                "name": name,
                "arguments": json.dumps(args, ensure_ascii=False),
            },
        }
    ]


def _completion(model: str, text: str) -> dict[str, Any]:
    calls = _tool_calls(text)
    message: dict[str, Any] = {
        "role": "assistant",
        "content": None if calls else text,
    }
    if calls:
        message["tool_calls"] = calls
    return {
        "id": "chatcmpl-" + uuid.uuid4().hex[:12],
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "tool_calls" if calls else "stop",
            }
        ],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def _error(message: str, status: int = 500) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": "invalid_request_error"}},
    )


@app.get("/v1/models")
async def models():
    return {
        "object": "list",
        "data": [
            {"id": m, "object": "model", "created": 0, "owned_by": "workbuddy"}
            for m in MODELS
        ],
    }


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    try:
        body = await request.json()
    except Exception:
        return _error("invalid JSON body", 400)
    if API_KEY:
        auth = request.headers.get("authorization", "")
        if auth.replace("Bearer ", "").strip() != API_KEY:
            return _error("invalid api key", 401)

    messages = body.get("messages") or []
    if not isinstance(messages, list):
        return _error("messages must be an array", 400)
    tools = body.get("tools") or []
    stream = bool(body.get("stream"))
    model = _resolve_model(str(body.get("model") or ""))

    system, prompt = _flatten_messages(messages, tools)
    try:
        text = _call_cli(system, prompt, model)
    except subprocess.TimeoutExpired:
        return _error(f"CodeBuddy CLI 调用超过 {TIMEOUT}s", 504)
    except Exception as exc:  # noqa: BLE001
        return _error(str(exc))

    result = _completion(model, text)
    if not stream:
        return JSONResponse(content=result)

    chunk = {
        "id": result["id"],
        "object": "chat.completion.chunk",
        "created": result["created"],
        "model": model,
        "choices": [
            {"index": 0, "delta": result["choices"][0]["message"], "finish_reason": None}
        ],
    }
    end = dict(chunk)
    end["choices"] = [{"index": 0, "delta": {}, "finish_reason": "stop"}]

    def generate():
        yield "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"
        yield "data: " + json.dumps(end, ensure_ascii=False) + "\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


@app.get("/health")
async def health():
    return {"ok": True, "cli": CLI, "default_model": DEFAULT_MODEL}


if __name__ == "__main__":
    import uvicorn

    print(f"WorkBuddy bridge → http://127.0.0.1:{PORT}/v1  (cli={CLI})", file=sys.stderr)
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
