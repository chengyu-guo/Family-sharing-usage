#!/usr/bin/env python3
"""
Antigravity 家庭组用量上报器 — 纯 Python 标准库零依赖命令行版
特性：
  - 零第三方 pip 依赖（仅用 Python 3.10+ 标准库）
  - 只读打开 SQLite（mode=ro + WAL 指纹 + 锁冲突只读临时拷贝兜底）
  - 硬隐私保护：SQL 绝不读取 step_payload，上报仅含 token 数字、模型名、时间戳
  - 额度只走官方命令行 `agy -p "/usage" --output-format json`（不碰本地 language_server / 内部 RPC）
  - 一个家庭池只由服务端指定的一台机器采样额度，有家庭活动时才采，最短间隔 5 分钟
  - 持久化离线续传队列（~/.agy-helper/offline_queue.json），服务端宕机/未开时自动缓存，恢复后批量补传
用法：
  python agy_reporter.py --pair AGY-xxxx
  python agy_reporter.py --dry-run
  python agy_reporter.py --once
  python agy_reporter.py --loop 300
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import platform
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ----------------------------- Built-in Model Enums -----------------------------

_BASE_MODEL_ENUMS: dict[int, str] = {
    # Observed in real gen_metadata (agy 1.5.15, 2026-12). Dynamic map always wins.
    1016: "Gemini 3.1 Pro (High)",
    1020: "Gemini 3.5 Flash (Medium)",
    1132: "Gemini 3.5 Flash (High)",
    1318: "Gemini 3.8 Flash (High)",
    1525: "Gemini 4 Hydrogen (High)",
    1528: "Gemini 4 Hydrogen (XHigh)",
    1530: "Gemini 4 Hydrogen (High)",
    1531: "Gemini 4 Hydrogen (XHigh)",
    1532: "Gemini 4 Neon (High)",
    1535: "Gemini 4 Neon (XHigh)",
    1404: "Claude Sonnet 5.5 (Medium)",  # seen as Orchestrator executor, 2026-12-05
}

KNOWN_MODEL_ENUMS: dict[int, str] = dict(_BASE_MODEL_ENUMS)


def resolve_model_name(enum_num: int, dynamic_map: dict[int, str]) -> str:
    if enum_num in dynamic_map:
        return dynamic_map[enum_num]
    if enum_num in KNOWN_MODEL_ENUMS:
        return KNOWN_MODEL_ENUMS[enum_num]
    return f"enum-{enum_num}" if enum_num > 0 else "unknown"


def classify_pool_group(model_name: str) -> str:
    m = (model_name or "").lower()
    if any(k in m for k in ("claude", "opus", "sonnet", "haiku", "gpt", "o1-", "o3-", "o4-", "anthropic", "openai")):
        return "claude_gpt"
    if any(k in m for k in ("gemini", "flash", "neon", "carbon", "hydrogen", "argon")):
        return "gemini"
    return "other"


# ----------------------------- Pure-Stdlib Protobuf Wire Decoder -----------------------------

def decode_proto_fields(data: bytes) -> list[tuple[int, int, Any]]:
    """Decode protobuf wire fields as (field_number, wire_type, value). Never raises on corrupt input."""
    fields: list[tuple[int, int, Any]] = []
    i = 0
    n = len(data)
    while i < n:
        tag, next_i = _read_varint(data, i)
        if next_i < 0:
            break
        i = next_i
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num <= 0:
            break
        if wire_type == 0:  # varint
            val, next_i = _read_varint(data, i)
            if next_i < 0:
                break
            i = next_i
            fields.append((field_num, 0, val))
        elif wire_type == 1:  # 64-bit
            if i + 8 > n:
                break
            fields.append((field_num, 1, data[i : i + 8]))
            i += 8
        elif wire_type == 2:  # length-delimited
            length, next_i = _read_varint(data, i)
            if next_i < 0:
                break
            i = next_i
            if i + length > n:
                break
            fields.append((field_num, 2, data[i : i + length]))
            i += length
        elif wire_type == 5:  # 32-bit
            if i + 4 > n:
                break
            fields.append((field_num, 5, data[i : i + 4]))
            i += 4
        else:
            break
    return fields


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    n = len(data)
    while pos < n and shift < 64:
        b = data[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
    return 0, -1


def parse_proto_timestamp(data: bytes) -> int:
    for fnum, wtype, val in decode_proto_fields(data):
        if fnum == 1 and wtype == 0:
            if 1577836800 <= val <= 4102444800:
                return int(val)
    return 0


# ----------------------------- Read-Only SQLite Scanner -----------------------------

def default_scan_sources() -> list[tuple[str, Path]]:
    home = Path.home()
    return [
        ("cli", home / ".gemini" / "antigravity" / "conversations"),
        ("ide", home / ".gemini" / "antigravity-ide" / "conversations"),
        ("cli-alt", home / ".gemini" / "antigravity-cli" / "conversations"),
    ]


# Bump when the uploaded session shape changes so every session is re-sent once (the server replaces a
# session's rows). 2 = per-model time buckets. Keep in step with client-go reporter.payloadFormat.
PAYLOAD_FORMAT = 2


def compute_file_fingerprint(db_path: Path) -> str:
    db_stat = db_path.stat()
    wal_path = Path(str(db_path) + "-wal")
    if wal_path.exists():
        wal_stat = wal_path.stat()
        return f"{db_stat.st_mtime_ns}:{db_stat.st_size}:{wal_stat.st_mtime_ns}:{wal_stat.st_size}"
    return f"{db_stat.st_mtime_ns}:{db_stat.st_size}:0:0"


def _open_readonly_sqlite(db_path: Path) -> tuple[sqlite3.Connection, Path | None]:
    """Open strictly read-only. Falls back to temp copy (.db + -wal + -shm) if live WAL locked."""
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        conn.execute("PRAGMA query_only = ON;")
        conn.execute("PRAGMA busy_timeout = 1000;")
        conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        return conn, None
    except sqlite3.Error:
        tmp_dir = Path(tempfile.mkdtemp(prefix="agy-ro-"))
        dst_db = tmp_dir / db_path.name
        shutil.copy2(db_path, dst_db)
        for suffix in ("-wal", "-shm"):
            src_extra = Path(str(db_path) + suffix)
            if src_extra.exists():
                shutil.copy2(src_extra, Path(str(dst_db) + suffix))
        tmp_uri = f"{dst_db.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(tmp_uri, uri=True, timeout=1.0)
        conn.execute("PRAGMA query_only = ON;")
        return conn, tmp_dir


def _load_gen_metadata(conn: sqlite3.Connection) -> dict[int, str]:
    mapping: dict[int, str] = {}
    try:
        rows = conn.execute("SELECT data FROM gen_metadata").fetchall()
    except sqlite3.Error:
        return mapping
    for (raw,) in rows:
        if not raw:
            continue
        blob = bytes(raw)
        for fnum, wtype, val in decode_proto_fields(blob):
            if fnum != 1 or wtype != 2:
                continue
            # Verified on agy 1.5.15 data (2026-12): field 3 = model enum (varint),
            # field 21 = display name. field 20 "model_enum" is a placeholder string.
            model_name = ""
            enum_val = 0
            for sfnum, swtype, sval in decode_proto_fields(val):
                if sfnum == 3 and swtype == 0:
                    enum_val = int(sval)
                elif sfnum == 21 and swtype == 2:
                    model_name = sval.decode("utf-8", errors="ignore").strip()
            if model_name and enum_val > 0:
                mapping[enum_val] = model_name
    return mapping


def parse_conversation_db(db_path: Path, source: str, session_id: str) -> dict[str, Any] | None:
    tmp_dir: Path | None = None
    conn: sqlite3.Connection | None = None
    try:
        conn, tmp_dir = _open_readonly_sqlite(db_path)
        fallback_mtime = int(db_path.stat().st_mtime)
        dynamic_models = _load_gen_metadata(conn)

        # HARD PRIVACY CONSTRAINT: Never SELECT step_payload!
        rows = conn.execute("SELECT idx, metadata FROM steps ORDER BY idx ASC").fetchall()
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    steps: list[dict[str, int]] = []
    for idx, raw_meta in rows:
        if not raw_meta:
            continue
        blob = bytes(raw_meta)
        model_enum = 0
        prompt = output = cached = thought = cand = 0
        has_usage = False
        ts_unix = 0
        for fnum, wtype, val in decode_proto_fields(blob):
            if fnum == 9 and wtype == 2:
                for uf, uw, uv in decode_proto_fields(val):
                    if uw != 0:
                        continue
                    if uf == 1:
                        model_enum = int(uv)
                    elif uf == 2:
                        prompt = int(uv)
                        has_usage = True
                    elif uf == 3:
                        output = int(uv)
                        has_usage = True
                    elif uf == 5:
                        cached = int(uv)
                        has_usage = True
                    elif uf == 9:
                        thought = int(uv)
                        has_usage = True
                    elif uf == 10:
                        cand = int(uv)
                if output == 0 and cand > 0:
                    output = cand
                    has_usage = True
            elif fnum in (1, 6, 7, 8, 32) and wtype == 2 and ts_unix == 0:
                ts_unix = parse_proto_timestamp(val)
        if has_usage and (prompt + output + cached + thought) > 0:
            steps.append(
                {
                    "idx": int(idx),
                    "model_enum": model_enum,
                    "prompt": prompt,
                    "output": output,
                    "cached": cached,
                    "thought": thought,
                    "ts": ts_unix,
                }
            )

    if not steps:
        return None

    # Fill missing timestamps from neighbor steps, then mtime
    last_ts = 0
    for s in steps:
        if s["ts"] > 0:
            last_ts = s["ts"]
        elif last_ts > 0:
            s["ts"] = last_ts
    next_ts = 0
    for s in reversed(steps):
        if s["ts"] > 0:
            next_ts = s["ts"]
        elif next_ts > 0:
            s["ts"] = next_ts
        else:
            s["ts"] = fallback_mtime

    models: dict[str, dict[str, int]] = {}
    daily_map: dict[tuple[str, str], dict[str, Any]] = {}
    bucket_map: dict[tuple[str, str], dict[str, Any]] = {}  # (bucket_ts, model)
    tot_p = tot_o = tot_c = tot_th = 0
    first_u = last_u = 0

    for s in steps:
        mname = resolve_model_name(s["model_enum"], dynamic_models)
        mu = models.setdefault(mname, {"prompt": 0, "output": 0, "cached": 0, "thought": 0, "steps": 0})
        mu["prompt"] += s["prompt"]
        mu["output"] += s["output"]
        mu["cached"] += s["cached"]
        mu["thought"] += s["thought"]
        mu["steps"] += 1

        tot_p += s["prompt"]
        tot_o += s["output"]
        tot_c += s["cached"]
        tot_th += s["thought"]

        ts_u = s["ts"]
        if first_u == 0 or ts_u < first_u:
            first_u = ts_u
        if ts_u > last_u:
            last_u = ts_u

        dt_local = datetime.fromtimestamp(ts_u).astimezone()
        date_str = dt_local.strftime("%Y-%m-%d")
        dkey = (date_str, mname)
        ditem = daily_map.setdefault(
            dkey, {"date": date_str, "model": mname, "prompt": 0, "output": 0, "cached": 0, "thought": 0, "steps": 0}
        )
        ditem["prompt"] += s["prompt"]
        ditem["output"] += s["output"]
        ditem["cached"] += s["cached"]
        ditem["thought"] += s["thought"]
        ditem["steps"] += 1

        dt_utc = datetime.fromtimestamp(ts_u, tz=timezone.utc)
        floored = dt_utc.replace(minute=(dt_utc.minute // 5) * 5, second=0, microsecond=0)
        b_ts = floored.isoformat().replace("+00:00", "Z")
        pool = classify_pool_group(mname)
        bkey = (b_ts, mname)  # per model: the server calibrates each model's real cost
        bitem = bucket_map.setdefault(
            bkey,
            {"bucket_ts": b_ts, "pool_group": pool, "model": mname, "prompt": 0, "output": 0, "cached": 0, "thought": 0, "steps": 0},
        )
        bitem["prompt"] += s["prompt"]
        bitem["output"] += s["output"]
        bitem["cached"] += s["cached"]
        bitem["thought"] += s["thought"]
        bitem["steps"] += 1

    return {
        "session_id": session_id,
        "source": source,
        "models": models,
        "daily": sorted(daily_map.values(), key=lambda x: (x["date"], x["model"])),
        "time_buckets": sorted(bucket_map.values(), key=lambda x: (x["bucket_ts"], x["pool_group"], x["model"])),
        "prompt_tokens": tot_p,
        "output_tokens": tot_o,
        "cached_tokens": tot_c,
        "thought_tokens": tot_th,
        "step_count": len(steps),
        "first_ts": datetime.fromtimestamp(first_u, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
        "last_ts": datetime.fromtimestamp(last_u, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def scan_conversations(
    sources: list[tuple[str, Path]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    sources = sources or default_scan_sources()
    sessions: list[dict[str, Any]] = []
    fingerprints: dict[str, str] = {}
    seen: set[str] = set()
    for src_name, directory in sources:
        if not directory.is_dir():
            continue
        for db_path in sorted(directory.glob("*.db")):
            sid = db_path.stem
            key = f"{src_name}:{sid}"
            if key in seen:
                continue
            seen.add(key)
            fp = compute_file_fingerprint(db_path)
            sess = parse_conversation_db(db_path, src_name, sid)
            if sess is not None:
                sessions.append(sess)
                fingerprints[key] = fp
    return sessions, fingerprints


# ----------------------------- Quota Sampler: official `agy /usage` CLI -----------------------------
#
# Quota comes ONLY from the official headless CLI (`agy -p "/usage" --output-format json`).
# Verified on agy 1.5.15: zero turns, zero tokens, identical values on repeat (costs no quota).
# We never read the local language server / internal RPC (Google warned that can flag accounts).

QUOTA_MIN_INTERVAL_SEC = 300  # hard floor between two /usage calls, whatever the server says
QUOTA_TIMEOUT_SEC = 90
_EPOCH_RESET = "1970-01-01T00:00:00Z"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def resolve_agy_path(cfg: dict[str, Any]) -> str | None:
    explicit = str(cfg.get("agy_path") or "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    found = shutil.which("agy")
    if found:
        return found
    cands: list[Path] = []
    if os.getenv("LOCALAPPDATA"):
        cands.append(Path(os.environ["LOCALAPPDATA"]) / "agy" / "bin" / "agy.exe")
    cands.append(Path.home() / ".local" / "bin" / "agy")
    for c in cands:
        if c.is_file():
            return str(c)
    return None


def parse_proxy_server(value: str) -> str | None:
    """Turn a Windows ProxyServer value into a proxy URL ('h:p', 'http=h:p;https=h:p', 'http://h:p')."""
    v = (value or "").strip()
    if not v:
        return None
    if "=" in v:
        entries: dict[str, str] = {}
        for part in v.split(";"):
            if "=" in part:
                k, _, val = part.partition("=")
                entries[k.strip().lower()] = val.strip()
        v = entries.get("https") or entries.get("http") or ""
        if not v:
            return None
    return v if "://" in v else f"http://{v}"


def _windows_system_proxy() -> str | None:
    if platform.system() != "Windows":
        return None
    try:
        import winreg  # type: ignore[import-not-found]

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if not int(enabled):
                return None
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
            return parse_proxy_server(str(server))
    except Exception:
        return None


def build_agy_env(cfg: dict[str, Any]) -> dict[str, str]:
    """agy ignores the Windows system proxy, so hand it one explicitly unless the env already has one."""
    env = dict(os.environ)
    if env.get("HTTPS_PROXY") or env.get("https_proxy"):
        return env
    proxy = str(cfg.get("agy_proxy") or "").strip() or os.getenv("AGY_PROXY", "").strip() or _windows_system_proxy()
    if proxy:
        proxy = proxy if "://" in proxy else f"http://{proxy}"
        env["HTTPS_PROXY"] = proxy
        env["HTTP_PROXY"] = proxy
    return env


def parse_usage_output(text: str) -> dict[str, Any]:
    """Parse `agy -p /usage --output-format json` stdout into the report's quota object. Raises ValueError."""
    start = (text or "").find("{")
    if start < 0:
        raise ValueError(f"agy /usage 没有输出 JSON: {(text or '').strip()[:160]}")
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError as exc:
        raise ValueError(f"agy /usage 输出无法解析: {exc}") from exc
    if str(obj.get("status", "")).upper() != "SUCCESS":
        hint = str(obj.get("response") or obj.get("error") or "")[:160]
        raise ValueError(f"agy /usage 失败 status={obj.get('status')}: {hint}")
    data = (obj.get("command") or {}).get("data") or {}
    groups: list[dict[str, Any]] = []
    for g in data.get("groups") or []:
        buckets = []
        for b in g.get("buckets") or []:
            win = "weekly" if "week" in str(b.get("window", "")).lower() else "5h"
            try:
                rem = float(b.get("remaining_fraction", 0.0))
            except (TypeError, ValueError):
                continue
            reset = str(b.get("reset_time") or "")
            buckets.append(
                {
                    "window": win,
                    "remaining_fraction": max(0.0, min(1.0, rem)),
                    "reset_time": "" if reset == _EPOCH_RESET else reset,
                    "disabled": False,
                }
            )
        if buckets:
            groups.append({"name": str(g.get("name") or "default"), "buckets": buckets})
    if not groups:
        raise ValueError(f"agy /usage 未返回额度分组: {str(obj.get('response') or '')[:160]}")
    return {
        "source": "agy_cli_usage",
        "sampled_at": _utc_now_iso(),
        "account_email": "",
        "tier": "",
        "credits": None,
        "groups": groups,
    }


def should_sample_quota(mode: str, server_wants: bool, now: float, last_attempt: float, min_interval: int) -> bool:
    """Pure gate: auto follows the server's directive; the 300s floor always applies."""
    if mode == "never":
        return False
    if now - last_attempt < max(QUOTA_MIN_INTERVAL_SEC, int(min_interval or 0)):
        return False
    return mode == "always" or bool(server_wants)


class AgyUsageSampler:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.agy_path = resolve_agy_path(cfg)
        self.last_attempt = 0.0
        self.last_error = ""

    @property
    def capable(self) -> bool:
        return self.agy_path is not None

    def sample(self) -> dict[str, Any] | None:
        self.last_attempt = time.time()
        if not self.agy_path:
            self.last_error = "未找到 agy 命令行"
            return None
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                [self.agy_path, "-p", "/usage", "--output-format", "json"],
                capture_output=True,
                timeout=QUOTA_TIMEOUT_SEC,
                env=build_agy_env(self.cfg),
                stdin=subprocess.DEVNULL,
                creationflags=flags,
            )
            out = proc.stdout.decode("utf-8", errors="ignore")
            quota = parse_usage_output(out)
        except subprocess.TimeoutExpired:
            self.last_error = f"agy /usage 超时（{QUOTA_TIMEOUT_SEC}s，可能需要在桌面登录 agy 或配置代理）"
            return None
        except Exception as exc:
            self.last_error = str(exc)[:200]
            return None
        self.last_error = ""
        return quota


# ----------------------------- Config, State & Offline Queue -----------------------------

DATA_DIR = Path.home() / ".agy-helper"
MAX_OFFLINE_QUEUE = 2000


def parse_invite_code(code: str) -> dict[str, Any]:
    s = code.strip()
    if not s.startswith("AGY-"):
        raise ValueError("接入码必须以 AGY- 开头")
    b64 = s[4:]
    pad = "=" * ((4 - len(b64) % 4) % 4)
    raw = base64.urlsafe_b64decode(b64 + pad)
    obj = json.loads(raw.decode("utf-8"))
    if not obj.get("u") or not obj.get("t"):
        raise ValueError("接入码缺少服务器地址或 Token")
    return {
        "server_url": str(obj["u"]).rstrip("/"),
        "member_token": str(obj["t"]).strip(),
        "member_name": str(obj.get("n", "")).strip(),
        "car_name": str(obj.get("c", "")).strip(),
        "heartbeat_interval_sec": max(30, int(obj.get("i", 300))),
    }


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_config(explicit_path: str | None = None) -> tuple[dict[str, Any], Path]:
    if explicit_path:
        cfg_path = Path(explicit_path)
    else:
        local = Path(__file__).resolve().parent / "config.json"
        cfg_path = local if local.exists() else (DATA_DIR / "config.json")

    cfg: dict[str, Any] = {"heartbeat_interval_sec": 300}
    if cfg_path.exists():
        try:
            cfg.update(json.loads(cfg_path.read_text(encoding="utf-8")))
        except Exception:
            pass
    if os.getenv("AGY_SERVER_URL"):
        cfg["server_url"] = os.environ["AGY_SERVER_URL"].strip().rstrip("/")
    if os.getenv("AGY_MEMBER_TOKEN"):
        cfg["member_token"] = os.environ["AGY_MEMBER_TOKEN"].strip()
    if os.getenv("AGY_MEMBER_NAME"):
        cfg["member_name"] = os.environ["AGY_MEMBER_NAME"].strip()
    if not cfg.get("machine_id"):
        cfg["machine_id"] = "mch_" + secrets.token_hex(12)
        if cfg_path.exists():
            _atomic_write_json(cfg_path, cfg)
    return cfg, cfg_path


class OfflineState:
    def __init__(self, data_dir: Path = DATA_DIR) -> None:
        self.data_dir = data_dir
        self.state_path = data_dir / "state.json"
        self.queue_path = data_dir / "offline_queue.json"
        self.fingerprints: dict[str, dict[str, Any]] = {}
        self.queue: list[dict[str, Any]] = []
        if self.state_path.exists():
            try:
                self.fingerprints = json.loads(self.state_path.read_text(encoding="utf-8"))
            except Exception:
                self.fingerprints = {}
        if self.queue_path.exists():
            try:
                self.queue = json.loads(self.queue_path.read_text(encoding="utf-8"))
            except Exception:
                self.queue = []

    def is_dirty(self, sess: dict[str, Any], file_fp: str) -> bool:
        key = f"{sess['source']}:{sess['session_id']}"
        prev = self.fingerprints.get(key)
        if not prev:
            return True
        tot = sess["prompt_tokens"] + sess["output_tokens"] + sess["cached_tokens"] + sess["thought_tokens"]
        return (
            prev.get("format") != PAYLOAD_FORMAT
            or prev.get("total_tokens") != tot
            or prev.get("step_count") != sess["step_count"]
            or prev.get("last_ts") != sess.get("last_ts")
            or prev.get("file_fingerprint") != file_fp
        )

    def mark_committed(self, sessions: list[dict[str, Any]], file_fps: dict[str, str]) -> None:
        for s in sessions:
            key = f"{s['source']}:{s['session_id']}"
            tot = s["prompt_tokens"] + s["output_tokens"] + s["cached_tokens"] + s["thought_tokens"]
            self.fingerprints[key] = {
                "file_fingerprint": file_fps.get(key, ""),
                "step_count": s["step_count"],
                "total_tokens": tot,
                "last_ts": s.get("last_ts", ""),
                "format": PAYLOAD_FORMAT,
            }
        _atomic_write_json(self.state_path, self.fingerprints)

    def enqueue(self, payload: dict[str, Any]) -> None:
        item = dict(payload)
        item["sessions"] = []
        item["replayed"] = True
        self.queue.append(item)
        if len(self.queue) > MAX_OFFLINE_QUEUE:
            self.queue = self.queue[-MAX_OFFLINE_QUEUE:]
        _atomic_write_json(self.queue_path, self.queue)

    def pop_front(self, count: int) -> None:
        self.queue = self.queue[count:]
        _atomic_write_json(self.queue_path, self.queue)


def _post_json(url: str, token: str, body: dict[str, Any]) -> tuple[int, str]:
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=raw,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="ignore")


def sync_once(
    cfg: dict[str, Any],
    state: OfflineState,
    sampler: AgyUsageSampler,
    sources: list[tuple[str, Path]] | None = None,
    quota_mode: str = "auto",
) -> bool:
    """One tick: flush offline queue, upload dirty sessions, then sample quota only if the server asks.

    The server picks ONE sampler per family pool and sets `sample_quota` when family activity happened;
    sampling never runs more often than QUOTA_MIN_INTERVAL_SEC.
    """
    server_url = str(cfg.get("server_url", "")).rstrip("/")
    token = str(cfg.get("member_token", "")).strip()
    if not server_url or not token:
        raise RuntimeError("尚未配置 server_url / member_token，请先 --pair AGY-...")

    sessions, file_fps = scan_conversations(sources)
    total_tokens = sum(
        s["prompt_tokens"] + s["output_tokens"] + s["cached_tokens"] + s["thought_tokens"] for s in sessions
    )
    local_summary = {"session_count": len(sessions), "total_tokens": total_tokens}
    host = socket.gethostname()

    def make_payload(chunk: list[dict[str, Any]], hb: bool, quota: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "report_id": "rpt_" + secrets.token_hex(12),
            "member_name": cfg.get("member_name", ""),
            "machine": host,
            "machine_id": cfg.get("machine_id", host),
            "reported_at": _utc_now_iso(),
            "heartbeat": hb,
            "sessions": chunk,
            "quota": quota,
            "quota_capable": sampler.capable,
            "quota_error": sampler.last_error,
            "local_summary": local_summary,
        }

    def parse_resp(text: str) -> dict[str, Any]:
        try:
            obj = json.loads(text)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    # 1. Flush offline queue chronologically first via POST /report/batch (queued items never carry quota)
    while state.queue:
        batch = state.queue[:80]
        try:
            status_code, text = _post_json(f"{server_url}/report/batch", token, {"items": batch})
        except Exception as exc:
            print(f"[离线续传] 服务端未连通，缓存当前快照待续传 (队列={len(state.queue)+1}): {exc}", file=sys.stderr)
            state.enqueue(make_payload([], True))
            return False
        if status_code == 401:
            print(f"[鉴权失败] Token 无效或已轮换: {text}", file=sys.stderr)
            return False
        if not (200 <= status_code < 300):
            print(f"[离线续传] 服务端返回 HTTP {status_code}，稍后重试", file=sys.stderr)
            state.enqueue(make_payload([], True))
            return False
        state.pop_front(len(batch))

    # 2. Upload dirty sessions in batches of 40 (or pure heartbeat if none dirty)
    dirty = [s for s in sessions if state.is_dirty(s, file_fps.get(f"{s['source']}:{s['session_id']}", ""))]
    chunks = [dirty[i : i + 40] for i in range(0, len(dirty), 40)] if dirty else [[]]
    directive: dict[str, Any] = {}

    for idx, chunk in enumerate(chunks):
        payload = make_payload(chunk, hb=(idx == 0))
        try:
            status_code, text = _post_json(f"{server_url}/report", token, payload)
        except Exception as exc:
            if idx == 0:
                state.enqueue(payload)
            print(f"[离线缓存] 服务端不可达，已加入离线续传队列 (待续传={len(state.queue)}): {exc}", file=sys.stderr)
            return False
        if status_code == 401:
            print(f"[鉴权失败] Token 无效: {text}", file=sys.stderr)
            return False
        if not (200 <= status_code < 300):
            if idx == 0:
                state.enqueue(payload)
            print(f"[上报失败] HTTP {status_code}: {text}", file=sys.stderr)
            return False
        if chunk:
            state.mark_committed(chunk, file_fps)
        directive = parse_resp(text) or directive

    if directive.get("heartbeat_interval_sec"):
        cfg["heartbeat_interval_sec"] = max(30, int(directive["heartbeat_interval_sec"]))

    # 3. Quota: only when the server designates us AND family activity happened (or mode=always), ≥5 min apart
    if should_sample_quota(
        quota_mode,
        bool(directive.get("sample_quota")),
        time.time(),
        sampler.last_attempt,
        int(directive.get("quota_min_interval_sec") or QUOTA_MIN_INTERVAL_SEC),
    ):
        quota = sampler.sample()
        if quota is None:
            print(f"[额度采样失败] {sampler.last_error}", file=sys.stderr)
            return True
        try:
            status_code, text = _post_json(f"{server_url}/report", token, make_payload([], False, quota))
        except Exception as exc:
            print(f"[额度上报失败] 服务端不可达: {exc}", file=sys.stderr)
            return True
        if not (200 <= status_code < 300):
            print(f"[额度上报失败] HTTP {status_code}: {text}", file=sys.stderr)

    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Antigravity 家庭组用量上报器（零依赖版）")
    parser.add_argument("--config", help="配置文件路径")
    parser.add_argument("--pair", help="粘贴管理员给的接入码 (AGY-...) 完成一键绑定")
    parser.add_argument("--dry-run", action="store_true", help="仅本地解析并输出将上报的 JSON（不联网，额度采样一次）")
    parser.add_argument("--once", action="store_true", help="单次上报/续传后退出")
    parser.add_argument("--loop", type=int, nargs="?", const=300, help="常驻轮询秒数（默认取服务端设置，通常 300）")
    parser.add_argument(
        "--quota",
        choices=("auto", "always", "never"),
        help="额度采样：auto=听服务端安排（默认，一个家庭池只有一台机器采样）；always=每 5 分钟采样；never=不采样",
    )
    args = parser.parse_args()

    cfg, cfg_path = load_config(args.config)

    if args.pair:
        parsed = parse_invite_code(args.pair)
        parsed["machine_id"] = cfg.get("machine_id") or ("mch_" + secrets.token_hex(12))
        _atomic_write_json(cfg_path, parsed)
        cfg = parsed
        print(f"绑定成功！家庭组={cfg.get('car_name')}，成员={cfg.get('member_name')}，已保存到 {cfg_path}")
        if not (args.dry_run or args.once or args.loop):
            return

    quota_mode = args.quota or str(cfg.get("quota_sampling") or "auto")
    if quota_mode not in ("auto", "always", "never"):
        quota_mode = "auto"
    sampler = AgyUsageSampler(cfg)

    if args.dry_run:
        sessions, _ = scan_conversations()
        quota = sampler.sample() if quota_mode != "never" else None
        total_tokens = sum(
            s["prompt_tokens"] + s["output_tokens"] + s["cached_tokens"] + s["thought_tokens"] for s in sessions
        )
        payload = {
            "report_id": "dry_run",
            "member_name": cfg.get("member_name", ""),
            "machine": socket.gethostname(),
            "machine_id": cfg.get("machine_id", ""),
            "reported_at": _utc_now_iso(),
            "heartbeat": True,
            "sessions": sessions,
            "quota": quota,
            "quota_capable": sampler.capable,
            "quota_error": sampler.last_error,
            "local_summary": {"session_count": len(sessions), "total_tokens": total_tokens},
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        quota_note = "有" if quota else (f"无（{sampler.last_error}）" if sampler.last_error else "无")
        print(f"\n[Dry-Run] 会话数={len(sessions)} | 总 tokens={total_tokens:,} | 额度快照={quota_note}", file=sys.stderr)
        return

    state = OfflineState()

    if args.once:
        ok = sync_once(cfg, state, sampler, quota_mode=quota_mode)
        sys.exit(0 if ok else 1)

    print(f"Antigravity 用量上报器已启动（额度采样={quota_mode}，最短间隔 {QUOTA_MIN_INTERVAL_SEC}s，支持断网离线续传）")
    while True:
        try:
            ok = sync_once(cfg, state, sampler, quota_mode=quota_mode)
            if ok:
                print(f"[{datetime.now().strftime('%H:%M:%S')}] 同步成功（待续传=0）")
        except KeyboardInterrupt:
            print("\n已停止。")
            break
        except Exception as exc:
            print(f"[异常] {exc}", file=sys.stderr)
        interval = args.loop or int(cfg.get("heartbeat_interval_sec", 300))
        # Speed up retry to 60s whenever offline queue is non-empty
        sleep_sec = 60 if (state.queue and interval > 60) else max(10, interval)
        try:
            time.sleep(sleep_sec)
        except KeyboardInterrupt:
            print("\n已停止。")
            break


if __name__ == "__main__":
    main()
