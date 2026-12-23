# config/mcp_servers/ollama_qwen_mcp.py
"""Lightweight stdio JSON-RPC 2.0 MCP Server for local Ollama (Qwen3.8-27B-Heretic).

Contracts:
- Zero external dependencies beyond Python stdlib + httpx.
- stdout carries ONLY valid newline-delimited JSON-RPC 2.0 frames.
- All diagnostics, warnings, and tracebacks go strictly to stderr.
- Never sends `num_ctx` by default (preserves Modelfile 98304 KV cache / zero reload).
- Maps `reasoning_effort="high"` / `"xhigh"` -> `"think": true` (template default xhigh),
  avoiding both Ollama 0.40.25 HTTP 400 on `"xhigh"` and Jinja HTTP 500 on `"high"`.
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from typing import Any

import httpx

SERVER_NAME = "ollama-qwen"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2024-11-05"

DEFAULT_HOST = "http://127.0.0.1:11434"
DEFAULT_MODEL = "nsfw-lab-27b:latest"
DEFAULT_EFFORT = "none"
DEFAULT_KEEP_ALIVE = "10m"
DEFAULT_TIMEOUT_SEC = 180.0

EFFORT_TO_THINK: dict[str, bool | str] = {
    "none": False,
    "low": "low",
    "medium": "medium",
    "high": True,
    "xhigh": True,
}

DIGEST_SYSTEM_PROMPT = (
    "你是一名高密度个人技术与商务秘书。请将输入内容压缩为一屏 ≤ 300 字的中文执行简报，"
    "严禁寒暄与废话，严格使用以下三段式结构：\n"
    "【今日决断 Top 3】\n"
    "每条 1 句话，格式：[项目/领域] 动作 + 截止/阻塞点 + 推荐选项（若不足 3 条按实际数量列出）。\n"
    "【增量雷达】\n"
    "仅列发生变化的项（需回复邮件、仓库滞后/冲突、里程碑逾期），无变化项一律省略或标注“无增量”。\n"
    "【已代劳/已过滤】\n"
    "一行统计已过滤的低优信息数量与无需立即处理的事项。"
)


def log_err(msg: str) -> None:
    sys.stderr.write(f"[{SERVER_NAME}] {msg}\n")
    sys.stderr.flush()


def get_config() -> dict[str, Any]:
    host = os.environ.get("OLLAMA_HOST", DEFAULT_HOST).rstrip("/")
    model = os.environ.get("OLLAMA_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    default_effort = (
        os.environ.get("OLLAMA_DEFAULT_REASONING_EFFORT", DEFAULT_EFFORT)
        .strip()
        .lower()
        or DEFAULT_EFFORT
    )
    if default_effort not in EFFORT_TO_THINK:
        log_err(
            f"Invalid OLLAMA_DEFAULT_REASONING_EFFORT={default_effort!r}; falling back to {DEFAULT_EFFORT!r}"
        )
        default_effort = DEFAULT_EFFORT
    keep_alive: str | int = os.environ.get("OLLAMA_KEEP_ALIVE", DEFAULT_KEEP_ALIVE).strip() or DEFAULT_KEEP_ALIVE
    if keep_alive.lstrip("-").isdigit():
        keep_alive = int(keep_alive)
    try:
        timeout_sec = float(os.environ.get("OLLAMA_TIMEOUT_SEC", str(DEFAULT_TIMEOUT_SEC)))
    except ValueError:
        timeout_sec = DEFAULT_TIMEOUT_SEC
    return {
        "host": host,
        "model": model,
        "default_effort": default_effort,
        "keep_alive": keep_alive,
        "timeout_sec": timeout_sec,
    }


def resolve_think(
    requested_effort: str | None,
    default_effort: str,
) -> tuple[str, bool | str]:
    raw = (requested_effort if requested_effort is not None else default_effort).strip().lower()
    if raw not in EFFORT_TO_THINK:
        valid = ", ".join(EFFORT_TO_THINK.keys())
        raise ValueError(f"Unsupported reasoning_effort={raw!r}. Valid values: {valid}")
    return raw, EFFORT_TO_THINK[raw]


def _ns_to_sec(ns: Any) -> float | None:
    if isinstance(ns, (int, float)) and ns >= 0:
        return round(ns / 1_000_000_000, 3)
    return None


def _call_ollama_chat(
    *,
    cfg: dict[str, Any],
    model: str,
    messages: list[dict[str, str]],
    think: bool | str,
    effort_label: str,
    keep_alive: str | int,
    temperature: float | None = None,
    num_predict: int | None = None,
    include_thinking: bool = False,
    num_ctx: int | None = None,
    force_override_num_ctx: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
        "think": think,
        "keep_alive": keep_alive,
    }

    options: dict[str, Any] = {}
    if temperature is not None:
        options["temperature"] = temperature
    if num_predict is not None:
        options["num_predict"] = num_predict
    # Zero-reload contract: NEVER pass num_ctx unless explicitly forced.
    if num_ctx is not None:
        if not force_override_num_ctx:
            raise ValueError(
                "Passing `num_ctx` is blocked by default to preserve Modelfile KV cache (98304) and zero reload. "
                "Set `force_override_num_ctx=true` only if you intentionally want a model reload."
            )
        options["num_ctx"] = num_ctx
    if options:
        payload["options"] = options

    url = f"{cfg['host']}/api/chat"
    with httpx.Client(timeout=cfg["timeout_sec"]) as client:
        resp = client.post(url, json=payload)
        if resp.status_code >= 400:
            raise RuntimeError(
                f"Ollama HTTP {resp.status_code} from {url}: {resp.text[:500]}"
            )
        data = resp.json()

    message = data.get("message") or {}
    content = message.get("content", "")
    thinking = message.get("thinking", "") or ""
    eval_count = data.get("eval_count")
    eval_duration = data.get("eval_duration")
    tok_per_s = None
    if isinstance(eval_count, int) and isinstance(eval_duration, int) and eval_duration > 0:
        tok_per_s = round(eval_count / (eval_duration / 1_000_000_000), 2)

    result: dict[str, Any] = {
        "ok": True,
        "model": data.get("model", model),
        "reasoning_effort_requested": effort_label,
        "think_mapped": think,
        "num_ctx_sent": options.get("num_ctx"),
        "content": content,
        "thinking_chars": len(thinking),
        "done_reason": data.get("done_reason"),
        "total_duration_s": _ns_to_sec(data.get("total_duration")),
        "load_duration_s": _ns_to_sec(data.get("load_duration")),
        "prompt_eval_count": data.get("prompt_eval_count"),
        "eval_count": eval_count,
        "tokens_per_s": tok_per_s,
    }
    if include_thinking:
        result["thinking"] = thinking
    return result


def handle_ollama_chat(args: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    messages_arg = args.get("messages")
    prompt = args.get("prompt")
    system = args.get("system")

    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": str(system)})
    if isinstance(messages_arg, list) and messages_arg:
        for m in messages_arg:
            if not isinstance(m, dict) or "role" not in m or "content" not in m:
                raise ValueError("Each item in `messages` must have `role` and `content`.")
            messages.append({"role": str(m["role"]), "content": str(m["content"])})
    elif prompt is not None:
        messages.append({"role": "user", "content": str(prompt)})
    else:
        raise ValueError("Provide either `prompt` or non-empty `messages`.")

    model = str(args.get("model") or cfg["model"]).strip()
    effort_label, think = resolve_think(args.get("reasoning_effort"), cfg["default_effort"])
    keep_alive = args.get("keep_alive", cfg["keep_alive"])
    temperature = args.get("temperature")
    num_predict = args.get("num_predict")
    include_thinking = bool(args.get("include_thinking", False))
    num_ctx = args.get("num_ctx")
    force_override_num_ctx = bool(args.get("force_override_num_ctx", False))

    return _call_ollama_chat(
        cfg=cfg,
        model=model,
        messages=messages,
        think=think,
        effort_label=effort_label,
        keep_alive=keep_alive,
        temperature=float(temperature) if temperature is not None else None,
        num_predict=int(num_predict) if num_predict is not None else None,
        include_thinking=include_thinking,
        num_ctx=int(num_ctx) if num_ctx is not None else None,
        force_override_num_ctx=force_override_num_ctx,
    )


def handle_ollama_digest_to_brief(args: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    raw_text = args.get("raw_text")
    if not raw_text or not str(raw_text).strip():
        raise ValueError("`raw_text` must be a non-empty string.")
    context_label = str(args.get("context_label") or "日常增量").strip()
    model = str(args.get("model") or cfg["model"]).strip()
    # Digest defaults to "low" unless explicitly overridden.
    requested_effort = args.get("reasoning_effort")
    effort_label, think = resolve_think(
        requested_effort if requested_effort is not None else "low",
        cfg["default_effort"],
    )
    keep_alive = args.get("keep_alive", cfg["keep_alive"])
    include_thinking = bool(args.get("include_thinking", False))

    messages = [
        {"role": "system", "content": DIGEST_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": f"场景标签：{context_label}\n\n原始素材如下：\n{raw_text}",
        },
    ]
    return _call_ollama_chat(
        cfg=cfg,
        model=model,
        messages=messages,
        think=think,
        effort_label=effort_label,
        keep_alive=keep_alive,
        include_thinking=include_thinking,
    )


def handle_ollama_health(args: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    target_model = str(args.get("model") or cfg["model"]).strip()
    host = cfg["host"]
    with httpx.Client(timeout=min(cfg["timeout_sec"], 15.0)) as client:
        tags_resp = client.get(f"{host}/api/tags")
        tags_resp.raise_for_status()
        tags_data = tags_resp.json()

        ps_resp = client.get(f"{host}/api/ps")
        ps_resp.raise_for_status()
        ps_data = ps_resp.json()

        show_summary: dict[str, Any] | None = None
        show_error: str | None = None
        try:
            show_resp = client.post(f"{host}/api/show", json={"name": target_model})
            if show_resp.status_code == 200:
                sd = show_resp.json()
                show_summary = {
                    "capabilities": sd.get("capabilities", []),
                    "parameters": sd.get("parameters", ""),
                    "details": sd.get("details", {}),
                }
            else:
                show_error = f"HTTP {show_resp.status_code}: {show_resp.text[:200]}"
        except Exception as exc:  # noqa: BLE001
            show_error = str(exc)

    installed_models = [
        {
            "name": m.get("name"),
            "size_gb": round(m.get("size", 0) / (1024**3), 2) if m.get("size") else None,
            "modified_at": m.get("modified_at"),
        }
        for m in (tags_data.get("models") or [])
    ]
    loaded_models = []
    for m in (ps_data.get("models") or []):
        size = m.get("size") or 0
        size_vram = m.get("size_vram") or 0
        gpu_pct = round((size_vram / size) * 100, 1) if size > 0 else None
        loaded_models.append(
            {
                "name": m.get("name"),
                "size_gb": round(size / (1024**3), 2) if size else None,
                "vram_gb": round(size_vram / (1024**3), 2) if size_vram else None,
                "gpu_pct": gpu_pct,
                "context_length": m.get("context_length"),
                "expires_at": m.get("expires_at"),
            }
        )

    return {
        "ok": True,
        "host": host,
        "target_model": target_model,
        "default_reasoning_effort": cfg["default_effort"],
        "default_keep_alive": cfg["keep_alive"],
        "installed_models": installed_models,
        "loaded_models": loaded_models,
        "target_model_show": show_summary,
        "target_model_show_error": show_error,
        "num_ctx_policy": "omitted_by_default_zero_reload",
    }


TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "ollama_chat",
        "description": (
            "Send a single-turn or multi-turn chat request to local Ollama (default Qwen3.8-27B-Heretic). "
            "Does NOT send `num_ctx` by default to keep KV cache (98304) resident with zero reload. "
            "Maps reasoning_effort='high'/'xhigh' to think=true (template default xhigh) to avoid HTTP 400/500."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "User prompt text (used when `messages` is omitted).",
                },
                "messages": {
                    "type": "array",
                    "description": "Optional multi-turn messages array of {role, content}.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "role": {"type": "string"},
                            "content": {"type": "string"},
                        },
                        "required": ["role", "content"],
                    },
                },
                "system": {
                    "type": "string",
                    "description": "Optional system instruction.",
                },
                "model": {
                    "type": "string",
                    "description": "Optional Ollama model name (defaults to OLLAMA_MODEL env).",
                },
                "reasoning_effort": {
                    "type": "string",
                    "enum": ["none", "low", "medium", "high", "xhigh"],
                    "description": "Thinking effort. Defaults to OLLAMA_DEFAULT_REASONING_EFFORT (usually 'none'). 'high'/'xhigh' map internally to think=true (template default xhigh).",
                },
                "temperature": {
                    "type": "number",
                    "description": "Optional sampling temperature.",
                },
                "num_predict": {
                    "type": "integer",
                    "description": "Optional max total tokens (thinking + answer). Omit to avoid truncating before final answer.",
                },
                "keep_alive": {
                    "type": ["string", "integer"],
                    "description": "Optional Ollama keep_alive (e.g. '10m', '30m', or 0 to unload).",
                },
                "include_thinking": {
                    "type": "boolean",
                    "default": False,
                    "description": "Whether to include raw thinking trace in the tool output. Defaults to false.",
                },
                "num_ctx": {
                    "type": "integer",
                    "description": "Blocked unless force_override_num_ctx=true to preserve zero reload.",
                },
                "force_override_num_ctx": {
                    "type": "boolean",
                    "default": False,
                    "description": "Explicitly confirm KV cache rebuild and model reload when passing num_ctx.",
                },
            },
        },
    },
    {
        "name": "ollama_digest_to_brief",
        "description": (
            "Compress raw notes, emails, or repo changes into a high-density <=300-char Chinese brief "
            "with three sections: 【今日决断 Top 3】, 【增量雷达】, 【已代劳/已过滤】."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "raw_text": {
                    "type": "string",
                    "description": "Raw input text to compress locally.",
                },
                "context_label": {
                    "type": "string",
                    "default": "日常增量",
                    "description": "Short label for the batch (e.g. '晨报', '晚报', '急件哨兵').",
                },
                "reasoning_effort": {
                    "type": "string",
                    "enum": ["none", "low", "medium", "high", "xhigh"],
                    "default": "low",
                    "description": "Thinking effort (defaults to 'low'; 'high'/'xhigh' map to think=true).",
                },
                "model": {
                    "type": "string",
                    "description": "Optional Ollama model override.",
                },
                "keep_alive": {
                    "type": ["string", "integer"],
                    "description": "Optional Ollama keep_alive override.",
                },
                "include_thinking": {
                    "type": "boolean",
                    "default": False,
                },
            },
            "required": ["raw_text"],
        },
    },
    {
        "name": "ollama_health",
        "description": "Read-only health probe for local Ollama (/api/tags, /api/show, /api/ps) and GPU offload ratio.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "model": {
                    "type": "string",
                    "description": "Optional target model name to inspect via /api/show.",
                }
            },
        },
    },
]


def _make_text_result(payload: dict[str, Any], is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False, indent=2),
            }
        ],
        "isError": is_error,
    }


def _send_response(obj: dict[str, Any]) -> None:
    line = json.dumps(obj, ensure_ascii=False)
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def _error_response(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def dispatch_tool_call(params: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    tool_name = params.get("name")
    args = params.get("arguments") or {}
    if not isinstance(args, dict):
        return _make_text_result(
            {"ok": False, "error": "Tool arguments must be a JSON object."},
            is_error=True,
        )

    try:
        if tool_name == "ollama_chat":
            return _make_text_result(handle_ollama_chat(args, cfg))
        if tool_name == "ollama_digest_to_brief":
            return _make_text_result(handle_ollama_digest_to_brief(args, cfg))
        if tool_name == "ollama_health":
            return _make_text_result(handle_ollama_health(args, cfg))
        return _make_text_result(
            {"ok": False, "error": f"Unknown tool: {tool_name}"},
            is_error=True,
        )
    except httpx.ConnectError as exc:
        return _make_text_result(
            {
                "ok": False,
                "error": f"Cannot connect to Ollama at {cfg['host']}. Ensure `ollama serve` is running.",
                "detail": str(exc),
            },
            is_error=True,
        )
    except httpx.TimeoutException as exc:
        return _make_text_result(
            {
                "ok": False,
                "error": f"Ollama request timed out after {cfg['timeout_sec']}s.",
                "detail": str(exc),
            },
            is_error=True,
        )
    except Exception as exc:  # noqa: BLE001
        log_err(f"Tool error in {tool_name}: {traceback.format_exc()}")
        return _make_text_result(
            {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            },
            is_error=True,
        )


def handle_message(msg: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method")
    req_id = msg.get("id")
    is_notification = "id" not in msg

    if method == "initialize":
        client_version = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": TOOLS_SCHEMA},
        }
    if method == "tools/call":
        params = msg.get("params") or {}
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": dispatch_tool_call(params, cfg),
        }

    if is_notification:
        return None
    return _error_response(req_id, -32601, f"Method not found: {method}")


def main() -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    cfg = get_config()
    log_err(
        f"Started {SERVER_NAME} v{SERVER_VERSION} host={cfg['host']} model={cfg['model']} default_effort={cfg['default_effort']}"
    )

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            log_err(f"Invalid JSON input: {exc}")
            _send_response(_error_response(None, -32700, f"Parse error: {exc}"))
            continue
        if not isinstance(msg, dict):
            _send_response(_error_response(None, -32600, "Invalid Request: expected JSON object"))
            continue

        resp = handle_message(msg, cfg)
        if resp is not None:
            _send_response(resp)

    log_err("stdin closed, exiting cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
