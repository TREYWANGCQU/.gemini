# config/scripts/collect_digest_inputs.py
"""Deterministic local-first collector & Ollama compressor for 24h secretary digests.

Security & Guardrail Contracts:
- Sensitive raw inputs are processed strictly locally via Ollama /api/chat.
- Only the compressed, sanitized `briefText` is emitted to stdout for Sidecar Mailgun dispatch.
- Enforces: No Delta -> No LLM / No Email; VRAM preflight; cross-process file lock;
  24h SHA-256 fingerprint dedup; 4h sentinel cooldown; hardcoded recipient whitelist.
- Never sends `num_ctx` to Ollama (preserves Modelfile 98304 KV cache / zero reload).
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

import httpx

OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "nsfw-lab-27b:latest").strip()
OLLAMA_TIMEOUT_SEC = float(os.environ.get("OLLAMA_TIMEOUT_SEC", "180"))
OLLAMA_KEEP_ALIVE = os.environ.get("OLLAMA_KEEP_ALIVE", "10m")

ALLOWED_DOMAIN = "reaticle.com"
ALLOWED_SENDER = "y.wang@reaticle.com"
ALLOWED_RECIPIENT = "reaticle@icloud.com"

DEFAULT_STATE_FILE = Path(
    r"C:\Users\Reaticle\.gemini\config\sidecars\local-secretary-digest\state.json"
)
ANTIGRAVITY_SUMMARIES_DB = Path(
    r"C:\Users\Reaticle\.gemini\antigravity\conversation_summaries.db"
)
ANTIGRAVITY_BRAIN_DIR = Path(r"C:\Users\Reaticle\.gemini\antigravity\brain")
ANTIGRAVITY_PROJECTS_DIR = Path(r"C:\Users\Reaticle\.gemini\config\projects")
SELF_SIDECAR_SKIP_KEYWORDS = ("本地 24h 个人秘书", "本地小模型 24h 个人秘书", "2027 行动账本保鲜与脱轨守门员")
LOCK_STALE_SEC = 600

MODE_CONFIG: dict[str, dict[str, Any]] = {
    "morning": {
        "label": "晨报",
        "lookback_hours": 24,
        "think": "low",
        "cooldown_hours": 20,
    },
    "evening": {
        "label": "晚报",
        "lookback_hours": 14,
        "think": "low",
        "cooldown_hours": 12,
    },
    "sentinel": {
        "label": "急件哨兵",
        "lookback_hours": 2,
        "think": "low",
        "cooldown_hours": 4,
    },
    "weekly": {
        "label": "周报",
        "lookback_hours": 168,
        "think": True,  # template default xhigh; avoids HTTP 400 ("xhigh") & HTTP 500 ("high")
        "cooldown_hours": 144,
    },
}

DIGEST_SYSTEM_PROMPT = (
    "你是一名高密度个人技术与商务秘书。请将以下按工作域自动分类的本地采集素材压缩为一屏 ≤ 350 字的中文执行简报。"
    "严禁寒暄、严禁泄露原始敏感细节或完整本地路径，严格使用以下三段式结构：\n"
    "【今日决断 Top 3】\n"
    "每条 1 句话，格式：[工作域] 动作 + 截止/阻塞点 + 推荐选项（若不足 3 条按实际数量列出）。\n"
    "【增量雷达】\n"
    "按工作域（如 重庆征信 / 学术科研 / 工程研发 / AI 与工具 / 社会事务 / 个人事务）精炼归纳实际推进与变化，无变化域一律省略。\n"
    "【已代劳/已过滤】\n"
    "一行统计本次自动归类的会话数、Git 提交数、产物数及已过滤的噪声项。"
)


def log_err(msg: str) -> None:
    sys.stderr.write(f"[secretary-collector] {msg}\n")
    sys.stderr.flush()


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def now_shanghai_str() -> str:
    tz = dt.timezone(dt.timedelta(hours=8))
    return dt.datetime.now(tz).strftime("%Y-%m-%d %H:%M")


def load_state(state_file: Path) -> dict[str, Any]:
    if not state_file.exists():
        return {"sentFingerprints": {}, "lastSentByMode": {}}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"sentFingerprints": {}, "lastSentByMode": {}}
        data.setdefault("sentFingerprints", {})
        data.setdefault("lastSentByMode", {})
        return data
    except Exception as exc:  # noqa: BLE001
        log_err(f"Failed to read state file {state_file}: {exc}")
        return {"sentFingerprints": {}, "lastSentByMode": {}}


def save_state(state_file: Path, state: dict[str, Any]) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_file.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(state_file)


class FileLock:
    """Simple cross-process lock using atomic file creation with stale recovery."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self.acquired = False

    def __enter__(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, f"{os.getpid()}:{time.time()}".encode("utf-8"))
                os.close(fd)
                self.acquired = True
                return True
            except FileExistsError:
                try:
                    age = time.time() - self.lock_path.stat().st_mtime
                    if age > LOCK_STALE_SEC:
                        log_err(f"Removing stale lock {self.lock_path} (age={age:.0f}s)")
                        self.lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                return False
        return False

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.acquired:
            try:
                self.lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def query_nvidia_smi() -> dict[str, int | None]:
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.total,memory.used,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {"total_mib": None, "used_mib": None, "free_mib": None}
        first_line = proc.stdout.strip().splitlines()[0]
        parts = [int(p.strip()) for p in first_line.split(",")[:3]]
        return {"total_mib": parts[0], "used_mib": parts[1], "free_mib": parts[2]}
    except Exception as exc:  # noqa: BLE001
        log_err(f"nvidia-smi check failed: {exc}")
        return {"total_mib": None, "used_mib": None, "free_mib": None}


def is_model_loaded(host: str, model: str) -> bool | None:
    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.get(f"{host}/api/ps")
            if resp.status_code != 200:
                return None
            models = resp.json().get("models") or []
            return any(m.get("name") == model for m in models)
    except Exception:  # noqa: BLE001
        return None


def _uri_to_path(uri: str) -> Path | None:
    if not uri:
        return None
    decoded = urllib.parse.unquote(uri)
    if decoded.lower().startswith("file:///"):
        raw = decoded[8:]
        # Windows drive letters: d:/...
        if len(raw) >= 2 and raw[1] == ":":
            return Path(raw.replace("/", "\\"))
        return Path(raw)
    return None


def load_ide_projects(projects_dir: Path) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    if not projects_dir.exists():
        return result
    for p in projects_dir.glob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            pid = str(data.get("id") or p.stem)
            name = str(data.get("name") or "")
            resources = (data.get("projectResources") or {}).get("resources") or []
            folder_uri = ""
            if resources and isinstance(resources[0], dict):
                folder_uri = str(resources[0].get("folderUri") or "")
            folder_path = _uri_to_path(folder_uri)
            result[pid] = {
                "name": name,
                "folder": str(folder_path) if folder_path else urllib.parse.unquote(folder_uri),
            }
        except Exception as exc:  # noqa: BLE001
            log_err(f"Failed to parse project file {p.name}: {exc}")
    return result


def classify_domain(title: str, project_name: str, folder_str: str) -> str:
    combined = f"{title} {project_name} {folder_str}".lower()
    if any(k in combined for k in ("cqcig", "征信", "城投", "投资系统", "大华", "验收", "商务", "合同")):
        return "重庆征信"
    if any(k in combined for k in ("cqu", "重庆大学", "论文", "paper", "科研", "博士", "实验", "manuscript")):
        return "学术科研"
    if any(k in combined for k in ("九三学社", "参政", "议政", "社务")):
        return "社会事务"
    if any(k in combined for k in ("life2027", "relationship", "slowly", "日记", "复盘")):
        return "个人事务"
    if "github" in combined:
        return "工程研发"
    if any(k in combined for k in ("d:\\ai", "d:/ai", ".gemini", "mcp", "ollama", "sidecar", "antigravity")):
        return "AI 与工具"
    return "个人事务"


def collect_antigravity_ide_deltas(
    lookback_hours: int,
    *,
    db_path: Path = ANTIGRAVITY_SUMMARIES_DB,
    brain_dir: Path = ANTIGRAVITY_BRAIN_DIR,
    projects_dir: Path = ANTIGRAVITY_PROJECTS_DIR,
) -> tuple[list[str], dict[str, int], list[Path]]:
    """Read recent top-level Antigravity IDE conversations and classify them by domain.

    Returns (formatted_items_for_local_llm, category_counts, discovered_workspace_dirs).
    """
    if not db_path.exists():
        log_err(f"Antigravity summaries DB not found: {db_path}")
        return [], {}, []

    projects = load_ide_projects(projects_dir)
    cutoff = now_utc() - dt.timedelta(hours=lookback_hours)
    grouped: dict[str, list[str]] = {}
    category_counts: dict[str, int] = {}
    workspace_dirs: list[Path] = []
    seen_dirs: set[str] = set()
    artifact_count = 0

    try:
        uri = f"file:{db_path.as_posix()}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=5.0)
        cur = con.cursor()
        rows = cur.execute(
            """
            SELECT conversation_id, title, preview, step_count, last_modified_time,
                   workspace_uris, project_id, status
            FROM conversation_summaries
            WHERE parent_conversation_id = '' AND killed = 0
            ORDER BY last_modified_time DESC
            LIMIT 100
            """
        ).fetchall()
        con.close()
    except Exception as exc:  # noqa: BLE001
        log_err(f"Failed to query {db_path}: {exc}")
        return [], {}, []

    for conv_id, title, preview, step_count, last_mod_raw, ws_uris_raw, project_id, status in rows:
        ts = _parse_iso(str(last_mod_raw).replace(" ", "T") if last_mod_raw else None)
        if not ts or ts < cutoff:
            continue

        title_s = str(title or "").strip()
        preview_s = str(preview or "").strip().replace("\n", " ")[:120]
        if any(kw in title_s or kw in preview_s for kw in SELF_SIDECAR_SKIP_KEYWORDS):
            continue

        proj_info = projects.get(str(project_id or ""), {})
        proj_name = proj_info.get("name", "")
        folder_str = proj_info.get("folder", "")

        try:
            ws_list = json.loads(ws_uris_raw) if ws_uris_raw else []
        except json.JSONDecodeError:
            ws_list = []
        for ws_uri in ws_list:
            p = _uri_to_path(str(ws_uri))
            if p and p.exists():
                key = str(p).lower()
                if key not in seen_dirs:
                    seen_dirs.add(key)
                    workspace_dirs.append(p)
                if not folder_str:
                    folder_str = str(p)

        domain = classify_domain(title_s, proj_name, folder_str)
        category_counts[domain] = category_counts.get(domain, 0) + 1

        # Collect top-level markdown artifact filenames modified within window (no raw text dump)
        artifacts: list[str] = []
        conv_brain = brain_dir / str(conv_id)
        if conv_brain.exists():
            for md in conv_brain.glob("*.md"):
                try:
                    mtime = dt.datetime.fromtimestamp(md.stat().st_mtime, tz=dt.timezone.utc)
                    if mtime >= cutoff:
                        artifacts.append(md.name)
                        artifact_count += 1
                except OSError:
                    continue

        short_ts = ts.astimezone(dt.timezone(dt.timedelta(hours=8))).strftime("%m-%d %H:%M")
        state_tag = "进行中" if "RUNNING" in str(status) else "已完成/空闲"
        line = f"- [{short_ts}|{state_tag}|{step_count}步]"
        if proj_name:
            line += f" 项目:{proj_name}"
        line += f" | 标题:{title_s or preview_s}"
        if artifacts:
            line += f" | 产出:{', '.join(artifacts[:4])}"
        grouped.setdefault(domain, []).append(line)

    if artifact_count:
        category_counts["_artifacts"] = artifact_count

    items: list[str] = []
    for domain in sorted(grouped.keys()):
        items.append(f"[IDE工作域:{domain} ({len(grouped[domain])} 条)]\n" + "\n".join(grouped[domain]))
    return items, category_counts, workspace_dirs


def collect_git_deltas(watch_dirs: list[Path], lookback_hours: int) -> list[str]:
    since_arg = f"--since={lookback_hours} hours ago"
    items: list[str] = []
    for d in watch_dirs:
        if not (d / ".git").exists():
            continue
        try:
            proc = subprocess.run(
                ["git", "-C", str(d), "log", since_arg, "--oneline", "-n", "20"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
            out = (proc.stdout or "").strip()
            if out:
                items.append(f"[Git:{d.name}]\n{out}")
        except Exception as exc:  # noqa: BLE001
            log_err(f"Git scan failed for {d}: {exc}")
    return items


def collect_input_file(input_file: Path | None) -> list[str]:
    if input_file is None or not input_file.exists():
        return []
    text = input_file.read_text(encoding="utf-8", errors="replace").strip()
    if not text:
        return []
    if input_file.suffix.lower() == ".json":
        try:
            data = json.loads(text)
            if isinstance(data, list):
                return [json.dumps(x, ensure_ascii=False) for x in data if x]
            if isinstance(data, dict):
                raw_items = data.get("items")
                if isinstance(raw_items, list):
                    return [json.dumps(x, ensure_ascii=False) for x in raw_items if x]
                return [json.dumps(data, ensure_ascii=False)] if data else []
        except json.JSONDecodeError:
            pass
    return [text]


def compress_locally_with_ollama(
    *,
    raw_items: list[str],
    label: str,
    think: bool | str,
    keep_alive: str | int,
) -> dict[str, Any]:
    joined = "\n\n".join(raw_items)
    payload: dict[str, Any] = {
        "model": OLLAMA_MODEL,
        "messages": [
            {"role": "system", "content": DIGEST_SYSTEM_PROMPT},
            {"role": "user", "content": f"场景：{label}\n时间：{now_shanghai_str()}\n\n素材：\n{joined}"},
        ],
        "stream": False,
        "think": think,
        "keep_alive": keep_alive,
    }
    # Zero-reload contract: NEVER pass `num_ctx`.
    with httpx.Client(timeout=OLLAMA_TIMEOUT_SEC) as client:
        resp = client.post(f"{OLLAMA_HOST}/api/chat", json=payload)
        if resp.status_code >= 400:
            raise RuntimeError(f"Ollama HTTP {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
    content = ((data.get("message") or {}).get("content") or "").strip()
    return {
        "briefText": content,
        "total_duration_s": round((data.get("total_duration") or 0) / 1_000_000_000, 3),
        "eval_count": data.get("eval_count"),
        "think_used": think,
    }


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    sys.stdout.flush()


def _parse_iso(ts: str | None) -> dt.datetime | None:
    if not ts:
        return None
    try:
        parsed = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed
    except ValueError:
        return None


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Local-first 24h secretary collector & gate.")
    parser.add_argument("--mode", choices=sorted(MODE_CONFIG.keys()), default="morning")
    parser.add_argument("--input-file", type=Path, default=None)
    parser.add_argument("--watch-dir", type=Path, action="append", default=[])
    parser.add_argument(
        "--no-ide",
        action="store_true",
        help="Disable automatic collection & classification of Antigravity IDE conversations.",
    )
    parser.add_argument("--state-file", type=Path, default=DEFAULT_STATE_FILE)
    parser.add_argument("--min-free-vram-cold-mib", type=int, default=20480)
    parser.add_argument("--min-free-vram-warm-mib", type=int, default=1024)
    parser.add_argument("--cooldown-hours", type=float, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-llm", action="store_true")
    parser.add_argument("--mark-sent", action="store_true", help="Record a fingerprint as sent after Mailgun success.")
    parser.add_argument("--fingerprint", type=str, default=None)
    args = parser.parse_args()

    mode_cfg = MODE_CONFIG[args.mode]
    cooldown_hours = (
        args.cooldown_hours if args.cooldown_hours is not None else float(mode_cfg["cooldown_hours"])
    )

    if args.mark_sent:
        if not args.fingerprint:
            _emit({"ok": False, "error": "--fingerprint is required with --mark-sent"})
            return 2
        state = load_state(args.state_file)
        ts = now_utc().isoformat()
        state["sentFingerprints"][args.fingerprint] = ts
        state["lastSentByMode"][args.mode] = ts
        # Prune fingerprints older than 30 days
        cutoff = now_utc() - dt.timedelta(days=30)
        state["sentFingerprints"] = {
            k: v
            for k, v in state["sentFingerprints"].items()
            if (_parse_iso(v) or cutoff) >= cutoff
        }
        save_state(args.state_file, state)
        _emit({"ok": True, "marked": args.fingerprint, "mode": args.mode, "at": ts})
        return 0

    base_out: dict[str, Any] = {
        "shouldSendEmail": False,
        "skipReason": None,
        "mode": args.mode,
        "label": mode_cfg["label"],
        "domain": ALLOWED_DOMAIN,
        "sender": ALLOWED_SENDER,
        "recipient": ALLOWED_RECIPIENT,
        "deltaCount": 0,
        "fingerprint": None,
        "subject": None,
        "briefText": None,
        "vram": None,
    }

    lock_path = args.state_file.with_suffix(".lock")
    with FileLock(lock_path) as acquired:
        if not acquired:
            base_out["skipReason"] = "lock_busy"
            _emit(base_out)
            return 0

        raw_items: list[str] = []
        raw_items.extend(collect_input_file(args.input_file))

        discovered_dirs: list[Path] = []
        category_stats: dict[str, int] = {}
        if not args.no_ide:
            ide_items, category_stats, discovered_dirs = collect_antigravity_ide_deltas(
                int(mode_cfg["lookback_hours"])
            )
            raw_items.extend(ide_items)

        all_watch_dirs: list[Path] = []
        seen_w: set[str] = set()
        for d in [*args.watch_dir, *discovered_dirs]:
            k = str(d).lower()
            if k not in seen_w:
                seen_w.add(k)
                all_watch_dirs.append(d)
        raw_items.extend(collect_git_deltas(all_watch_dirs, int(mode_cfg["lookback_hours"])))

        # Gate 1: No Delta -> No LLM, No Email
        if not raw_items:
            base_out["skipReason"] = "no_delta"
            _emit(base_out)
            return 0

        digest_src = f"{args.mode}\n" + "\n---\n".join(raw_items)
        fingerprint = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:16]
        base_out["deltaCount"] = len(raw_items)
        base_out["categoryStats"] = category_stats
        base_out["fingerprint"] = fingerprint

        state = load_state(args.state_file)
        # Gate 2: Duplicate fingerprint within 24h
        prev_fp_ts = _parse_iso(state["sentFingerprints"].get(fingerprint))
        if prev_fp_ts and (now_utc() - prev_fp_ts) < dt.timedelta(hours=24):
            base_out["skipReason"] = "duplicate_fingerprint"
            _emit(base_out)
            return 0

        # Gate 3: Mode cooldown
        prev_mode_ts = _parse_iso(state["lastSentByMode"].get(args.mode))
        if prev_mode_ts and (now_utc() - prev_mode_ts) < dt.timedelta(hours=cooldown_hours):
            base_out["skipReason"] = "cooldown_active"
            _emit(base_out)
            return 0

        # Gate 4: VRAM & Ollama readiness preflight
        vram = query_nvidia_smi()
        loaded = is_model_loaded(OLLAMA_HOST, OLLAMA_MODEL)
        vram["model_already_loaded"] = loaded
        base_out["vram"] = vram

        if loaded is None and not args.skip_llm:
            base_out["skipReason"] = "ollama_unreachable"
            _emit(base_out)
            return 0

        free_mib = vram.get("free_mib")
        if free_mib is not None:
            min_required = args.min_free_vram_warm_mib if loaded else args.min_free_vram_cold_mib
            if free_mib < min_required:
                base_out["skipReason"] = f"insufficient_vram({free_mib}MiB<{min_required}MiB)"
                _emit(base_out)
                return 0

        if args.skip_llm:
            base_out["shouldSendEmail"] = True
            base_out["skipReason"] = None
            base_out["subject"] = f"[秘书{mode_cfg['label']}] {now_shanghai_str()} ({len(raw_items)} 项增量)"
            base_out["briefText"] = "(skip-llm dry-run)"
            _emit(base_out)
            return 0

        try:
            llm_res = compress_locally_with_ollama(
                raw_items=raw_items,
                label=mode_cfg["label"],
                think=mode_cfg["think"],
                keep_alive=OLLAMA_KEEP_ALIVE,
            )
        except Exception as exc:  # noqa: BLE001
            log_err(f"Ollama compression failed: {exc}")
            base_out["skipReason"] = f"ollama_error:{type(exc).__name__}"
            _emit(base_out)
            return 0

        base_out["shouldSendEmail"] = bool(llm_res["briefText"])
        base_out["subject"] = f"[秘书{mode_cfg['label']}] {now_shanghai_str()} ({len(raw_items)} 项增量)"
        base_out["briefText"] = llm_res["briefText"]
        base_out["llmStats"] = {
            "total_duration_s": llm_res["total_duration_s"],
            "eval_count": llm_res["eval_count"],
            "think_used": llm_res["think_used"],
        }
        _emit(base_out)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
