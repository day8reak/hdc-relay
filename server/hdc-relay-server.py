#!/usr/bin/env python3
"""Loopback-only OpenHarmony HDC staging relay daemon for host workstations.

Listens ONLY on 127.0.0.1:<port> (zero inbound network ports). Exposed to a
remote Linux build server exclusively via SSH RemoteForward.

Features:
- Stages large uploads from the build server in a configurable local staging
  directory using chunked byte-offset resumable streaming (NO payload hashing).
- Pushes staged artifacts to the locally attached USB OpenHarmony board via
  local `hdc` and verifies completion via byte counts and exit codes.
- Cleanup policy:
  - Immediate deletion of the job staging directory upon verified completion.
  - Retain failed/interrupted job staging directories for `--retain-seconds`
    (default 600s = 10 minutes) for resumable retries, then auto-delete via a
    background reaper thread.
- Serializes USB board access across concurrent server users via flock + lock.
- Strictly confines all workstation filesystem I/O inside `--stage-dir` and
  authenticates all requests with a bearer token + anti-CSRF Origin check.
"""

from __future__ import annotations

import argparse
import fcntl
import hmac
import http.server
import json
import logging
import os
import posixpath
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18722
DEFAULT_STAGE_DIR = "/tmp/hdc-stage"
DEFAULT_STATE_DIR = os.path.expanduser("~/.config/hdc-relay")
DEFAULT_RETAIN_SECONDS = 600  # 10 minutes
DEFAULT_MIN_FREE_BYTES = 5 * 1024 * 1024 * 1024  # 5 GiB
DEFAULT_REAPER_INTERVAL = 15
DEFAULT_MAX_CHUNK_BYTES = 16 * 1024 * 1024  # 16 MiB safety cap per PUT

JOB_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,80}$")
SERIAL_RE = re.compile(r"^[A-Za-z0-9.:_-]{2,80}$")
SAFE_HDC_SUBCMDS = {"list", "checkserver", "wait", "hilog"}
EXIT_SENTINEL = "__HDC_RELAY_BOARD_EXIT__="

LOG = logging.getLogger("hdc-relay")


def now_ts() -> float:
    return time.time()


def resolve_hdc_bin() -> str:
    env_bin = os.environ.get("HDC_RELAY_HDC_BIN", "").strip()
    if env_bin and os.access(env_bin, os.X_OK):
        return env_bin
    hdc_home = os.environ.get("HDC_HOME", "").strip()
    if hdc_home:
        candidate = os.path.join(hdc_home, "hdc")
        if os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which("hdc")
    if found:
        return found
    raise FileNotFoundError(
        "hdc executable not found in PATH, HDC_HOME, or HDC_RELAY_HDC_BIN"
    )


def ensure_token(state_dir: Path) -> str:
    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    token_path = state_dir / "token"
    if token_path.exists():
        token = token_path.read_text(encoding="utf-8").strip()
        if len(token) >= 32:
            return token
    token = secrets.token_hex(32)
    fd = os.open(str(token_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token + "\n")
    return token


def validate_job_id(job_id: str) -> str:
    if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id) or job_id in (".", ".."):
        raise ValueError("invalid job_id")
    return job_id


def validate_serial(serial: Optional[str]) -> str:
    if not serial:
        return ""
    if not isinstance(serial, str) or not SERIAL_RE.match(serial):
        raise ValueError("invalid serial")
    return serial


def validate_relpath(relpath: str) -> str:
    if not isinstance(relpath, str) or not relpath or "\x00" in relpath or "\\" in relpath:
        raise ValueError("invalid relpath")
    if relpath.startswith("/"):
        raise ValueError("relpath must be relative")
    norm = posixpath.normpath(relpath)
    if norm in (".", "..") or norm.startswith("../") or "/../" in norm:
        raise ValueError("relpath escapes stage root")
    if norm == ".meta.json" or norm.startswith(".meta.json/"):
        raise ValueError("reserved relpath")
    return norm


def validate_board_path(board_path: str) -> str:
    if not isinstance(board_path, str) or not board_path or "\x00" in board_path:
        raise ValueError("invalid board path")
    if not board_path.startswith("/"):
        raise ValueError("board path must be absolute (start with '/')")
    if "\n" in board_path or "\r" in board_path:
        raise ValueError("board path must not contain newlines")
    return board_path


def safe_rmtree(path: Path, stage_root: Path) -> bool:
    """Safely delete a directory strictly inside stage_root (with DrvFs/NTFS retries)."""
    real_root = os.path.realpath(str(stage_root))
    real_target = os.path.realpath(str(path))
    if real_target == real_root or not real_target.startswith(real_root + os.sep):
        raise RuntimeError(f"refusing to delete path outside stage root: {real_target}")
    if not os.path.exists(real_target):
        return False
    last_err: Optional[Exception] = None
    for attempt in range(5):
        try:
            if os.path.isdir(real_target) and not os.path.islink(real_target):
                shutil.rmtree(real_target)
            else:
                os.unlink(real_target)
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            last_err = exc
            time.sleep(0.2 * (attempt + 1))
    if last_err:
        LOG.warning("Failed to remove %s after retries: %s", real_target, last_err)
    return False


class BoardLock:
    """Process-local + inter-process lock for serialized USB HDC access."""

    def __init__(self, lock_file: Path) -> None:
        self._lock_file = lock_file
        self._tlock = threading.Lock()
        self._holder: Optional[Dict[str, Any]] = None

    def holder(self) -> Optional[Dict[str, Any]]:
        return dict(self._holder) if self._holder else None

    def acquire(self, owner: str, action: str):
        return _BoardLockCtx(self, owner, action)


class _BoardLockCtx:
    def __init__(self, parent: BoardLock, owner: str, action: str) -> None:
        self._parent = parent
        self._owner = owner
        self._action = action
        self._fd: Optional[int] = None

    def __enter__(self):
        self._parent._tlock.acquire()
        try:
            self._parent._lock_file.parent.mkdir(parents=True, exist_ok=True)
            self._fd = os.open(str(self._parent._lock_file), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(self._fd, fcntl.LOCK_EX)
            self._parent._holder = {
                "owner": self._owner,
                "action": self._action,
                "since": now_ts(),
            }
            return self
        except Exception:
            if self._fd is not None:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = None
            self._parent._tlock.release()
            raise

    def __exit__(self, exc_type, exc, tb):
        self._parent._holder = None
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        self._parent._tlock.release()


class RelayState:
    def __init__(
        self,
        stage_root: Path,
        state_dir: Path,
        token: str,
        hdc_bin: str,
        hdc_server: str = "",
        retain_seconds: int = DEFAULT_RETAIN_SECONDS,
        min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
        device_desc_default: str = "",
    ) -> None:
        self.stage_root = stage_root
        self.state_dir = state_dir
        self.token = token
        self.hdc_bin = hdc_bin
        self.hdc_server = hdc_server
        self.retain_seconds = retain_seconds
        self.min_free_bytes = min_free_bytes
        self.device_desc_default = device_desc_default.strip()

        self.stage_root.mkdir(parents=True, exist_ok=True)
        self.meta_lock = threading.RLock()
        self.active_ops: Dict[str, int] = {}
        self.board_lock = BoardLock(state_dir / "board.lock")
        self.stop_event = threading.Event()
        self.started_at = now_ts()

    def get_device_desc(self) -> str:
        desc_file = self.state_dir / "device.desc"
        if desc_file.is_file():
            try:
                lines = [
                    ln.strip()
                    for ln in desc_file.read_text(encoding="utf-8", errors="replace").splitlines()
                    if ln.strip() and not ln.strip().startswith("#")
                ]
                if lines:
                    return " | ".join(lines)
            except OSError:
                pass
        return self.device_desc_default

    def job_dir(self, job_id: str) -> Path:
        jid = validate_job_id(job_id)
        d = self.stage_root / jid
        real_root = os.path.realpath(str(self.stage_root))
        real_d = os.path.realpath(str(d))
        if not real_d.startswith(real_root + os.sep):
            raise ValueError("job_dir outside stage_root")
        return d

    def payload_path(self, job_id: str, relpath: str) -> Path:
        jdir = self.job_dir(job_id)
        rp = validate_relpath(relpath)
        payload_root = jdir / "payload"
        target = payload_root / rp
        real_payload = os.path.realpath(str(payload_root))
        real_target = os.path.realpath(str(target))
        if not real_target.startswith(real_payload + os.sep):
            raise ValueError("payload_path outside job payload dir")
        return target

    def meta_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / ".meta.json"

    def read_meta(self, job_id: str) -> Optional[Dict[str, Any]]:
        mp = self.meta_path(job_id)
        if not mp.is_file():
            return None
        try:
            return json.loads(mp.read_text(encoding="utf-8"))
        except Exception as exc:
            LOG.warning("Failed reading meta for %s: %s", job_id, exc)
            return None

    def write_meta(self, job_id: str, meta: Dict[str, Any]) -> None:
        mp = self.meta_path(job_id)
        mp.parent.mkdir(parents=True, exist_ok=True)
        tmp = mp.parent / f".meta.json.tmp.{threading.get_ident()}"
        tmp.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, mp)

    def begin_op(self, job_id: str) -> None:
        with self.meta_lock:
            self.active_ops[job_id] = self.active_ops.get(job_id, 0) + 1

    def end_op(self, job_id: str) -> None:
        with self.meta_lock:
            cnt = self.active_ops.get(job_id, 0) - 1
            if cnt <= 0:
                self.active_ops.pop(job_id, None)
            else:
                self.active_ops[job_id] = cnt

    def is_active(self, job_id: str) -> bool:
        with self.meta_lock:
            return self.active_ops.get(job_id, 0) > 0

    def mark_failed_retained(self, job_id: str, error: str) -> Optional[float]:
        with self.meta_lock:
            meta = self.read_meta(job_id)
            if not meta:
                return None
            ts = now_ts()
            meta["state"] = "failed_retained"
            meta["updated_at"] = ts
            meta["expires_at"] = ts + self.retain_seconds
            meta["last_error"] = error[:500]
            self.write_meta(job_id, meta)
            LOG.info(
                "Retaining failed/interrupted job %s for %ds (until %s): %s",
                job_id,
                self.retain_seconds,
                time.strftime("%H:%M:%S", time.localtime(meta["expires_at"])),
                error,
            )
            return meta["expires_at"]

    def delete_job_now(self, job_id: str, reason: str) -> bool:
        with self.meta_lock:
            jdir = self.job_dir(job_id)
            removed = safe_rmtree(jdir, self.stage_root)
            if removed:
                LOG.info("Deleted staging dir for job %s (%s)", job_id, reason)
            return removed

    def disk_usage(self) -> Dict[str, int]:
        du = shutil.disk_usage(str(self.stage_root))
        return {"total_bytes": du.total, "used_bytes": du.used, "free_bytes": du.free}

    def list_jobs(self) -> List[Dict[str, Any]]:
        result: List[Dict[str, Any]] = []
        now = now_ts()
        if not self.stage_root.is_dir():
            return result
        for entry in sorted(self.stage_root.iterdir()):
            jid = entry.name
            if not JOB_ID_RE.match(jid):
                continue
            meta = self.read_meta(jid)
            staged_bytes = 0
            payload_dir = entry / "payload"
            if payload_dir.is_dir():
                for root, _dirs, files in os.walk(payload_dir):
                    for fn in files:
                        try:
                            staged_bytes += os.path.getsize(os.path.join(root, fn))
                        except OSError:
                            pass
            active = self.is_active(jid)
            expires_at = meta.get("expires_at") if meta else None
            ttl_remaining: Optional[int] = None
            if expires_at is not None:
                ttl_remaining = max(0, int(round(expires_at - now)))
            elif meta and not active:
                updated_at = float(meta.get("updated_at", entry.stat().st_mtime))
                ttl_remaining = max(0, int(round(updated_at + self.retain_seconds - now)))
            result.append(
                {
                    "job_id": jid,
                    "direction": (meta or {}).get("direction", "unknown"),
                    "user": (meta or {}).get("user", "unknown"),
                    "state": (meta or {}).get("state", "orphan"),
                    "active": active,
                    "board_dst": (meta or {}).get("board_dst", ""),
                    "total_bytes": (meta or {}).get("total_bytes", 0),
                    "staged_bytes": staged_bytes,
                    "ttl_remaining_seconds": ttl_remaining,
                    "last_error": (meta or {}).get("last_error", ""),
                }
            )
        return result

    def reap_expired(self, force_all: bool = False, target_job_id: Optional[str] = None) -> List[str]:
        reaped: List[str] = []
        now = now_ts()
        if not self.stage_root.is_dir():
            return reaped
        for entry in list(self.stage_root.iterdir()):
            name = entry.name
            if target_job_id and name != target_job_id:
                continue
            with self.meta_lock:
                if self.is_active(name):
                    continue
                if force_all or (target_job_id and name == target_job_id):
                    if safe_rmtree(entry, self.stage_root):
                        reaped.append(name)
                        LOG.info("Cleaned staging entry %s (manual)", name)
                    continue
                meta = self.read_meta(name) if entry.is_dir() and JOB_ID_RE.match(name) else None
                should_reap = False
                reason = "expired"
                if meta is None:
                    try:
                        age = now - entry.stat().st_mtime
                    except OSError:
                        age = self.retain_seconds + 1
                    if age >= self.retain_seconds:
                        should_reap = True
                        reason = f"orphan age {int(age)}s >= {self.retain_seconds}s"
                else:
                    expires_at = meta.get("expires_at")
                    updated_at = float(meta.get("updated_at", 0.0))
                    if expires_at is not None:
                        if now >= float(expires_at):
                            should_reap = True
                            reason = f"retained TTL ({self.retain_seconds}s) expired"
                    else:
                        if now >= updated_at + self.retain_seconds:
                            should_reap = True
                            reason = f"idle/abandoned for {int(now - updated_at)}s >= {self.retain_seconds}s"
                if should_reap:
                    if safe_rmtree(entry, self.stage_root):
                        reaped.append(name)
                        LOG.info("Reaped staging dir %s (%s)", name, reason)
        return reaped

    def hdc_base_cmd(self, serial: str = "") -> List[str]:
        cmd = [self.hdc_bin]
        if self.hdc_server:
            cmd += ["-s", self.hdc_server]
        if serial:
            cmd += ["-t", serial]
        return cmd

    def run_hdc(self, args: List[str], serial: str = "", timeout: Optional[int] = None) -> subprocess.CompletedProcess:
        cmd = self.hdc_base_cmd(serial=serial) + args
        return subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )

    def parse_targets(self) -> Tuple[List[Dict[str, str]], str]:
        proc = self.run_hdc(["list", "targets", "-v"], timeout=15)
        raw = (proc.stdout or "") + (proc.stderr or "")
        targets: List[Dict[str, str]] = []
        for line in raw.splitlines():
            s = line.strip()
            if not s or s == "[Empty]":
                continue
            parts = s.split()
            if len(parts) >= 3:
                targets.append(
                    {
                        "serial": parts[0],
                        "transport": parts[1],
                        "state": parts[2],
                        "host": parts[3] if len(parts) >= 4 else "",
                    }
                )
        return targets, raw.strip()

    def resolve_target_serial(self, requested_serial: str) -> str:
        targets, raw = self.parse_targets()
        connected = [t["serial"] for t in targets if t["state"].lower() == "connected"]
        if requested_serial:
            for t in targets:
                if t["serial"] == requested_serial:
                    if t["state"].lower() != "connected":
                        raise RuntimeError(
                            f"Target board {requested_serial} is currently {t['state']} (not Connected)."
                        )
                    return requested_serial
            raise RuntimeError(f"Target board {requested_serial} not found. Current targets:\n{raw}")
        if len(connected) == 1:
            return connected[0]
        if len(connected) == 0:
            raise RuntimeError(
                f"No Connected USB HDC board found on workstation. Current targets:\n{raw or '[Empty]'}"
            )
        raise RuntimeError(
            f"Multiple Connected boards found ({', '.join(connected)}); please specify --serial / -t."
        )

    def board_is_dir(self, serial: str, board_path: str) -> bool:
        q = shlex.quote(board_path)
        p = self.run_hdc(["shell", f"if [ -d {q} ]; then echo DIR; else echo NOTDIR; fi"], serial=serial, timeout=15)
        return "DIR" in (p.stdout or "").splitlines()

    def board_mkdir_p(self, serial: str, board_dir: str) -> None:
        q = shlex.quote(board_dir)
        p = self.run_hdc(
            ["shell", f"mkdir -p {q}; printf '\\n{EXIT_SENTINEL}%d\\n' $?"],
            serial=serial,
            timeout=20,
        )
        rc = extract_sentinel_rc(p.stdout or "")
        if rc != 0:
            raise RuntimeError(f"Board mkdir -p {board_dir} failed (rc={rc}): {(p.stdout + p.stderr).strip()}")

    def board_storage(self, serial: str, path: str = "/data/local/tmp") -> Optional[Dict[str, Any]]:
        q = shlex.quote(path)
        cmd = (
            f"stat -f -c '%S %b %a' {q} 2>/dev/null || "
            f"df -k {q} 2>/dev/null | awk 'NR==2 {{print 1024, $2, $4}}'"
        )
        try:
            p = self.run_hdc(["shell", cmd], serial=serial, timeout=3)
        except Exception:
            return None
        for line in reversed((p.stdout or "").splitlines()):
            parts = line.strip().split()
            if len(parts) == 3 and all(x.isdigit() for x in parts):
                bsize, total_b, avail_b = int(parts[0]), int(parts[1]), int(parts[2])
                if bsize > 0 and total_b > 0:
                    return {
                        "path": path,
                        "total_bytes": bsize * total_b,
                        "free_bytes": bsize * avail_b,
                    }
        return None

    def collect_board_storage(self, targets: List[Dict[str, Any]], path: str = "/data/local/tmp") -> Dict[str, Dict[str, Any]]:
        storage_map: Dict[str, Dict[str, Any]] = {}
        for t in targets:
            if str(t.get("state", "")).lower() != "connected":
                continue
            serial = t.get("serial", "")
            if not serial:
                continue
            info = self.board_storage(serial, path=path)
            if info:
                t["storage"] = info
                storage_map[serial] = info
        return storage_map

    def board_file_size(self, serial: str, board_file: str) -> int:
        q = shlex.quote(board_file)
        # Try stat -c %s first, fall back to ls -ln column 5 (no payload reading / no hashing).
        cmd = (
            f"if [ -f {q} ]; then "
            f"stat -c %s {q} 2>/dev/null || ls -ln {q} | awk '{{print $5}}'; "
            f"else echo -1; fi"
        )
        p = self.run_hdc(["shell", cmd], serial=serial, timeout=20)
        for line in reversed((p.stdout or "").splitlines()):
            s = line.strip()
            if s == "-1":
                return -1
            if s.isdigit():
                return int(s)
        return -1


def extract_sentinel_rc(output: str) -> int:
    for line in reversed(output.splitlines()):
        s = line.strip()
        if s.startswith(EXIT_SENTINEL):
            val = s[len(EXIT_SENTINEL) :].strip()
            if val.lstrip("-").isdigit():
                return int(val)
    return -1


class RelayHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_cls, state: RelayState):
        self.state = state
        super().__init__(server_address, handler_cls)


class RelayHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: RelayHTTPServer

    def log_message(self, fmt: str, *args) -> None:
        LOG.info("%s - %s", self.client_address[0], fmt % args)

    def _auth_ok(self) -> bool:
        if self.headers.get("Origin"):
            self._send_json(403, {"error": "Origin header forbidden"})
            return False
        auth = self.headers.get("Authorization", "")
        expected = f"Bearer {self.server.state.token}"
        if not hmac.compare_digest(auth, expected):
            self._send_json(401, {"error": "Unauthorized"})
            return False
        return True

    def _read_json_body(self, max_bytes: int = 1024 * 1024) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length < 0 or length > max_bytes:
            raise ValueError(f"invalid Content-Length: {length}")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _send_json(self, status: int, obj: Dict[str, Any]) -> None:
        body = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _start_ndjson_stream(self, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _write_ndjson_event(self, obj: Dict[str, Any]) -> None:
        payload = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        chunk = f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n"
        self.wfile.write(chunk)
        self.wfile.flush()

    def _end_ndjson_stream(self) -> None:
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def do_GET(self) -> None:
        if not self._auth_ok():
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        st = self.server.state

        try:
            if path == "/health":
                targets, raw = st.parse_targets()
                board_storage = st.collect_board_storage(targets)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "device_desc": st.get_device_desc(),
                        "stage_root": str(st.stage_root),
                        "retain_on_fail_seconds": st.retain_seconds,
                        "min_free_bytes": st.min_free_bytes,
                        "disk": st.disk_usage(),
                        "board_storage": board_storage,
                        "board_lock": st.board_lock.holder(),
                        "targets": targets,
                        "targets_raw": raw,
                        "jobs": st.list_jobs(),
                        "uptime_seconds": int(now_ts() - st.started_at),
                    },
                )
                return

            if path == "/targets":
                targets, raw = st.parse_targets()
                board_storage = st.collect_board_storage(targets)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "device_desc": st.get_device_desc(),
                        "stage_root": str(st.stage_root),
                        "disk": st.disk_usage(),
                        "board_storage": board_storage,
                        "targets": targets,
                        "raw": raw,
                    },
                )
                return

            m = re.match(r"^/jobs/([^/]+)/status$", path)
            if m:
                jid = validate_job_id(urllib.parse.unquote(m.group(1)))
                meta = st.read_meta(jid)
                if not meta:
                    self._send_json(404, {"error": "job not found"})
                    return
                offsets: Dict[str, int] = {}
                for fitem in meta.get("files", []):
                    rp = fitem["relpath"]
                    pp = st.payload_path(jid, rp)
                    offsets[rp] = pp.stat().st_size if pp.is_file() else 0
                self._send_json(200, {"ok": True, "meta": meta, "offsets": offsets})
                return

            m = re.match(r"^/jobs/([^/]+)/download$", path)
            if m:
                jid = validate_job_id(urllib.parse.unquote(m.group(1)))
                offset = int((qs.get("offset") or ["0"])[0])
                if offset < 0:
                    raise ValueError("offset must be >= 0")
                st.begin_op(jid)
                try:
                    meta = st.read_meta(jid)
                    if not meta or meta.get("direction") != "recv":
                        self._send_json(404, {"error": "recv job not found"})
                        return
                    files = meta.get("files") or []
                    if len(files) != 1:
                        self._send_json(500, {"error": "invalid recv job metadata"})
                        return
                    rp = files[0]["relpath"]
                    pp = st.payload_path(jid, rp)
                    if not pp.is_file():
                        self._send_json(404, {"error": "staged file missing"})
                        return
                    total = pp.stat().st_size
                    if offset > total:
                        self._send_json(416, {"error": "offset exceeds file size", "total_bytes": total})
                        return
                    remaining = total - offset
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(remaining))
                    self.send_header("X-Total-Bytes", str(total))
                    self.send_header("X-Start-Offset", str(offset))
                    self.end_headers()
                    with open(pp, "rb") as f:
                        f.seek(offset)
                        while remaining > 0:
                            buf = f.read(min(1024 * 1024, remaining))
                            if not buf:
                                break
                            self.wfile.write(buf)
                            remaining -= len(buf)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    st.mark_failed_retained(jid, "client disconnected during recv download")
                finally:
                    st.end_op(jid)
                return

            self._send_json(404, {"error": f"unknown endpoint: {path}"})
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except Exception as exc:
            LOG.exception("GET %s failed", path)
            self._send_json(500, {"error": str(exc)})

    def do_PUT(self) -> None:
        if not self._auth_ok():
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        st = self.server.state

        m = re.match(r"^/jobs/([^/]+)/chunk$", path)
        if not m:
            self._send_json(404, {"error": f"unknown PUT endpoint: {path}"})
            return

        jid = ""
        try:
            jid = validate_job_id(urllib.parse.unquote(m.group(1)))
            relpath = validate_relpath((qs.get("relpath") or [""])[0])
            offset = int((qs.get("offset") or ["-1"])[0])
            length = int(self.headers.get("Content-Length", "-1"))
            if offset < 0 or length < 0 or length > DEFAULT_MAX_CHUNK_BYTES:
                raise ValueError(f"invalid offset={offset} or length={length}")
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return

        st.begin_op(jid)
        try:
            meta = st.read_meta(jid)
            if not meta or meta.get("direction") != "push":
                self._send_json(404, {"error": "push job not found"})
                return
            expected_map = {f["relpath"]: int(f["size"]) for f in meta.get("files", [])}
            if relpath not in expected_map:
                self._send_json(400, {"error": f"file not declared in job: {relpath}"})
                return
            expected_size = expected_map[relpath]
            if offset + length > expected_size:
                self._send_json(
                    400,
                    {
                        "error": f"chunk exceeds declared file size ({offset}+{length} > {expected_size})",
                    },
                )
                return

            pp = st.payload_path(jid, relpath)
            pp.parent.mkdir(parents=True, exist_ok=True)
            current_size = pp.stat().st_size if pp.is_file() else 0
            if current_size != offset:
                self.close_connection = True
                self._send_json(
                    409,
                    {
                        "error": "offset mismatch",
                        "expected_offset": current_size,
                        "sent_offset": offset,
                    },
                )
                return

            written = 0
            mode = "r+b" if pp.is_file() else "wb"
            with open(pp, mode) as f:
                f.seek(offset)
                remaining = length
                while remaining > 0:
                    data = self.rfile.read(min(1024 * 1024, remaining))
                    if not data:
                        raise ConnectionResetError(
                            f"unexpected EOF after {written}/{length} bytes in chunk"
                        )
                    f.write(data)
                    written += len(data)
                    remaining -= len(data)
                f.flush()

            with st.meta_lock:
                meta2 = st.read_meta(jid)
                if meta2:
                    meta2["updated_at"] = now_ts()
                    meta2["state"] = "uploading"
                    meta2["expires_at"] = None
                    st.write_meta(jid, meta2)

            self._send_json(200, {"ok": True, "relpath": relpath, "new_offset": offset + written})
        except (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout) as exc:
            self.close_connection = True
            st.mark_failed_retained(jid, f"interrupted during chunk upload: {exc}")
        except Exception as exc:
            LOG.exception("PUT chunk failed for %s", jid)
            st.mark_failed_retained(jid, f"chunk write error: {exc}")
            try:
                self._send_json(500, {"error": str(exc)})
            except OSError:
                pass
        finally:
            st.end_op(jid)

    def do_POST(self) -> None:
        if not self._auth_ok():
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        st = self.server.state

        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json(400, {"error": f"invalid JSON body: {exc}"})
            return

        try:
            if path == "/jobs/init":
                self._handle_job_init(body)
                return
            if path == "/jobs/recv-init":
                self._handle_recv_init(body)
                return
            if path == "/jobs/clean":
                self._handle_clean(body)
                return
            if path == "/shell":
                self._handle_shell(body)
                return
            if path == "/hdc":
                self._handle_hdc(body)
                return

            m = re.match(r"^/jobs/([^/]+)/commit$", path)
            if m:
                jid = validate_job_id(urllib.parse.unquote(m.group(1)))
                self._handle_job_commit(jid, body)
                return

            m = re.match(r"^/jobs/([^/]+)/fail$", path)
            if m:
                jid = validate_job_id(urllib.parse.unquote(m.group(1)))
                reason = str(body.get("reason", "client reported failure/interruption"))
                exp = st.mark_failed_retained(jid, reason)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "job_id": jid,
                        "retained_seconds": st.retain_seconds,
                        "expires_at": exp,
                    },
                )
                return

            m = re.match(r"^/jobs/([^/]+)/ack-recv$", path)
            if m:
                jid = validate_job_id(urllib.parse.unquote(m.group(1)))
                removed = st.delete_job_now(jid, "recv verified and acknowledged by client")
                self._send_json(200, {"ok": True, "job_id": jid, "cleaned": removed})
                return

            self._send_json(404, {"error": f"unknown POST endpoint: {path}"})
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except Exception as exc:
            LOG.exception("POST %s failed", path)
            try:
                self._send_json(500, {"error": str(exc)})
            except OSError:
                pass

    def _handle_job_init(self, body: Dict[str, Any]) -> None:
        st = self.server.state
        jid = validate_job_id(body.get("job_id", ""))
        user = str(body.get("user", "unknown"))[:64]
        board_dst = validate_board_path(body.get("board_dst", ""))
        serial = validate_serial(body.get("serial", ""))
        is_dir = bool(body.get("is_dir", False))
        files_in = body.get("files")
        if not isinstance(files_in, list) or not files_in:
            raise ValueError("files must be a non-empty list")

        files: List[Dict[str, Any]] = []
        total_bytes = 0
        seen = set()
        for item in files_in:
            rp = validate_relpath(item.get("relpath", ""))
            sz = int(item.get("size", -1))
            if sz < 0 or rp in seen:
                raise ValueError(f"invalid or duplicate file entry: {item}")
            seen.add(rp)
            files.append({"relpath": rp, "size": sz})
            total_bytes += sz

        st.reap_expired()

        with st.meta_lock:
            existing = st.read_meta(jid)
            resumed = False
            offsets: Dict[str, int] = {f["relpath"]: 0 for f in files}
            if (
                existing
                and existing.get("direction") == "push"
                and existing.get("files") == files
                and existing.get("board_dst") == board_dst
                and existing.get("is_dir") == is_dir
            ):
                valid_resume = True
                for f in files:
                    pp = st.payload_path(jid, f["relpath"])
                    if pp.is_file():
                        cur = pp.stat().st_size
                        if cur <= f["size"]:
                            offsets[f["relpath"]] = cur
                        else:
                            valid_resume = False
                            break
                if valid_resume and any(v > 0 for v in offsets.values()):
                    resumed = True

            if not resumed:
                jdir = st.job_dir(jid)
                if jdir.exists():
                    safe_rmtree(jdir, st.stage_root)
                offsets = {f["relpath"]: 0 for f in files}

            remaining_bytes = sum(max(0, f["size"] - offsets[f["relpath"]]) for f in files)
            du = st.disk_usage()
            if du["free_bytes"] < remaining_bytes + st.min_free_bytes:
                self._send_json(
                    507,
                    {
                        "error": (
                            f"Insufficient space on {st.stage_root}: free={du['free_bytes']} bytes, "
                            f"need={remaining_bytes} + headroom={st.min_free_bytes} bytes"
                        ),
                        "disk": du,
                    },
                )
                return

            (st.job_dir(jid) / "payload").mkdir(parents=True, exist_ok=True)
            ts = now_ts()
            meta = {
                "job_id": jid,
                "direction": "push",
                "user": user,
                "board_dst": board_dst,
                "serial": serial,
                "is_dir": is_dir,
                "files": files,
                "total_bytes": total_bytes,
                "state": "uploading",
                "created_at": existing["created_at"] if (resumed and existing) else ts,
                "updated_at": ts,
                "expires_at": None,
                "last_error": "",
            }
            st.write_meta(jid, meta)

        self._send_json(
            200,
            {
                "ok": True,
                "job_id": jid,
                "resumed": resumed,
                "offsets": offsets,
                "stage_root": str(st.stage_root),
                "disk": st.disk_usage(),
                "retain_on_fail_seconds": st.retain_seconds,
            },
        )

    def _handle_job_commit(self, jid: str, body: Dict[str, Any]) -> None:
        st = self.server.state
        override_serial = validate_serial(body.get("serial", ""))

        st.begin_op(jid)
        self._start_ndjson_stream(200)
        try:
            meta = st.read_meta(jid)
            if not meta or meta.get("direction") != "push":
                self._write_ndjson_event({"event": "done", "ok": False, "error": "push job not found"})
                self._end_ndjson_stream()
                return

            files = meta["files"]
            board_dst = meta["board_dst"]
            is_dir = bool(meta.get("is_dir", False))
            serial_req = override_serial or meta.get("serial", "")
            user = meta.get("user", "unknown")

            for f in files:
                pp = st.payload_path(jid, f["relpath"])
                if not pp.is_file():
                    raise RuntimeError(f"staged file missing: {f['relpath']}")
                staged_sz = pp.stat().st_size
                if staged_sz != int(f["size"]):
                    raise RuntimeError(
                        f"staged byte-count mismatch for {f['relpath']}: staged={staged_sz}, expected={f['size']}"
                    )

            self._write_ndjson_event(
                {
                    "event": "log",
                    "msg": (
                        f"[relay] staged at {st.stage_root} verified "
                        f"({len(files)} file(s), {meta['total_bytes']} bytes, no hash). Acquiring USB HDC lock..."
                    ),
                }
            )

            with st.meta_lock:
                meta["state"] = "committing"
                meta["updated_at"] = now_ts()
                meta["expires_at"] = None
                st.write_meta(jid, meta)

            with st.board_lock.acquire(owner=user, action=f"push:{jid[:10]}"):
                serial = st.resolve_target_serial(serial_req)
                self._write_ndjson_event(
                    {"event": "log", "msg": f"[relay] USB board locked: serial={serial}"}
                )

                dst_is_dir = is_dir or board_dst.endswith("/") or st.board_is_dir(serial, board_dst)
                if len(files) > 1 and not dst_is_dir:
                    dst_is_dir = True

                created_dirs = set()
                total_verified = 0

                for idx, f in enumerate(files, 1):
                    rp = f["relpath"]
                    expected_sz = int(f["size"])
                    staged_file = st.payload_path(jid, rp)

                    if dst_is_dir:
                        target_board_file = posixpath.join(board_dst.rstrip("/") or "/", rp)
                    else:
                        target_board_file = board_dst

                    parent_dir = posixpath.dirname(target_board_file)
                    if parent_dir and parent_dir not in created_dirs:
                        st.board_mkdir_p(serial, parent_dir)
                        created_dirs.add(parent_dir)

                    self._write_ndjson_event(
                        {
                            "event": "log",
                            "msg": (
                                f"[relay] [{idx}/{len(files)}] USB hdc file send "
                                f"({expected_sz} bytes) -> {target_board_file}"
                            ),
                        }
                    )

                    t0 = now_ts()
                    proc = st.run_hdc(
                        ["file", "send", str(staged_file), target_board_file],
                        serial=serial,
                        timeout=None,
                    )
                    dt = max(0.001, now_ts() - t0)
                    out_txt = ((proc.stdout or "") + (proc.stderr or "")).strip()
                    if out_txt:
                        self._write_ndjson_event({"event": "log", "msg": f"[hdc] {out_txt}"})
                    if proc.returncode != 0 or "[Fail]" in out_txt:
                        raise RuntimeError(
                            f"hdc file send failed for {rp} (rc={proc.returncode}): {out_txt}"
                        )

                    board_sz = st.board_file_size(serial, target_board_file)
                    if board_sz != expected_sz:
                        raise RuntimeError(
                            f"board byte-count mismatch for {target_board_file}: "
                            f"board={board_sz}, expected={expected_sz}"
                        )
                    mbps = (expected_sz / (1024 * 1024)) / dt
                    total_verified += board_sz
                    self._write_ndjson_event(
                        {
                            "event": "log",
                            "msg": (
                                f"[relay] [{idx}/{len(files)}] verified board bytes={board_sz} "
                                f"({mbps:.1f} MiB/s, no hash)"
                            ),
                        }
                    )

            cleaned = st.delete_job_now(jid, "push to board succeeded and byte-count verified")
            self._write_ndjson_event(
                {
                    "event": "log",
                    "msg": f"[relay] immediately cleaned {st.stage_root}/{jid} (cleaned={cleaned})",
                }
            )
            self._write_ndjson_event(
                {
                    "event": "done",
                    "ok": True,
                    "serial": serial,
                    "files": len(files),
                    "total_bytes": total_verified,
                    "cleaned": cleaned,
                }
            )
            self._end_ndjson_stream()
        except Exception as exc:
            err_msg = str(exc)
            st.mark_failed_retained(jid, f"commit failed: {err_msg}")
            try:
                self._write_ndjson_event(
                    {
                        "event": "done",
                        "ok": False,
                        "error": err_msg,
                        "retained_seconds": st.retain_seconds,
                    }
                )
                self._end_ndjson_stream()
            except OSError:
                pass
        finally:
            st.end_op(jid)

    def _handle_recv_init(self, body: Dict[str, Any]) -> None:
        st = self.server.state
        board_src = validate_board_path(body.get("board_src", ""))
        serial_req = validate_serial(body.get("serial", ""))
        user = str(body.get("user", "unknown"))[:64]
        base = posixpath.basename(board_src.rstrip("/"))
        if not base or base in (".", ".."):
            raise ValueError("board_src must reference a file")
        relpath = validate_relpath(base)

        st.reap_expired()
        jid = f"recv-{int(now_ts())}-{secrets.token_hex(6)}"
        st.begin_op(jid)
        try:
            with st.board_lock.acquire(owner=user, action=f"recv:{jid[:12]}"):
                serial = st.resolve_target_serial(serial_req)
                board_sz = st.board_file_size(serial, board_src)
                if board_sz < 0:
                    self._send_json(404, {"error": f"board file not found: {board_src}"})
                    return
                du = st.disk_usage()
                if du["free_bytes"] < board_sz + st.min_free_bytes:
                    self._send_json(
                        507,
                        {
                            "error": (
                                f"Insufficient space on {st.stage_root}: free={du['free_bytes']}, "
                                f"need={board_sz} + headroom={st.min_free_bytes}"
                            )
                        },
                    )
                    return

                staged_file = st.payload_path(jid, relpath)
                staged_file.parent.mkdir(parents=True, exist_ok=True)
                ts = now_ts()
                st.write_meta(
                    jid,
                    {
                        "job_id": jid,
                        "direction": "recv",
                        "user": user,
                        "board_dst": board_src,
                        "serial": serial,
                        "files": [{"relpath": relpath, "size": board_sz}],
                        "total_bytes": board_sz,
                        "state": "receiving",
                        "created_at": ts,
                        "updated_at": ts,
                        "expires_at": None,
                        "last_error": "",
                    },
                )
                proc = st.run_hdc(["file", "recv", board_src, str(staged_file)], serial=serial, timeout=None)
                out_txt = ((proc.stdout or "") + (proc.stderr or "")).strip()
                if proc.returncode != 0 or "[Fail]" in out_txt or not staged_file.is_file():
                    raise RuntimeError(f"hdc file recv failed (rc={proc.returncode}): {out_txt}")
                staged_sz = staged_file.stat().st_size
                if staged_sz != board_sz:
                    raise RuntimeError(
                        f"recv byte-count mismatch: staged={staged_sz}, board={board_sz}"
                    )

            with st.meta_lock:
                meta = st.read_meta(jid)
                if meta:
                    ts = now_ts()
                    meta["state"] = "ready_recv"
                    meta["updated_at"] = ts
                    meta["expires_at"] = ts + st.retain_seconds
                    st.write_meta(jid, meta)

            self._send_json(
                200,
                {
                    "ok": True,
                    "job_id": jid,
                    "serial": serial,
                    "filename": relpath,
                    "total_bytes": board_sz,
                    "stage_root": str(st.stage_root),
                    "retain_on_fail_seconds": st.retain_seconds,
                },
            )
        except Exception as exc:
            st.delete_job_now(jid, f"recv-init failed: {exc}")
            self._send_json(500, {"error": str(exc)})
        finally:
            st.end_op(jid)

    def _handle_shell(self, body: Dict[str, Any]) -> None:
        st = self.server.state
        command = body.get("command", "")
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command must be a non-empty string")
        serial_req = validate_serial(body.get("serial", ""))
        user = str(body.get("user", "unknown"))[:64]
        use_lock = bool(body.get("lock", True))

        self._start_ndjson_stream(200)
        proc: Optional[subprocess.Popen] = None

        def run_inner():
            nonlocal proc
            serial = st.resolve_target_serial(serial_req)
            wrapped = f"( {command} ); __rc=$?; printf '\\n{EXIT_SENTINEL}%d\\n' $__rc"
            cmd = st.hdc_base_cmd(serial=serial) + ["shell", wrapped]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                errors="replace",
            )
            board_rc: Optional[int] = None
            assert proc.stdout is not None
            for line in proc.stdout:
                stripped = line.rstrip("\r\n")
                if stripped.startswith(EXIT_SENTINEL):
                    val = stripped[len(EXIT_SENTINEL) :].strip()
                    if val.lstrip("-").isdigit():
                        board_rc = int(val)
                        continue
                self._write_ndjson_event({"event": "out", "data": line})
            hdc_rc = proc.wait()
            final_rc = board_rc if board_rc is not None else (hdc_rc if hdc_rc != 0 else 0)
            self._write_ndjson_event({"event": "exit", "code": final_rc, "serial": serial})

        try:
            if use_lock:
                with st.board_lock.acquire(owner=user, action="shell"):
                    run_inner()
            else:
                run_inner()
            self._end_ndjson_stream()
        except (BrokenPipeError, ConnectionResetError):
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except Exception as exc:
            try:
                self._write_ndjson_event({"event": "error", "error": str(exc)})
                self._write_ndjson_event({"event": "exit", "code": 1})
                self._end_ndjson_stream()
            except OSError:
                pass

    def _handle_hdc(self, body: Dict[str, Any]) -> None:
        st = self.server.state
        args = body.get("args")
        if not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args):
            raise ValueError("args must be a non-empty list of strings")
        if args[0] not in SAFE_HDC_SUBCMDS:
            raise ValueError(
                f"hdc subcommand '{args[0]}' not allowed via /hdc (allowed: {sorted(SAFE_HDC_SUBCMDS)}; "
                f"use push/recv/shell commands instead)"
            )
        serial = validate_serial(body.get("serial", ""))
        proc = st.run_hdc(args, serial=serial, timeout=30)
        self._send_json(
            200,
            {
                "ok": proc.returncode == 0,
                "returncode": proc.returncode,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
            },
        )

    def _handle_clean(self, body: Dict[str, Any]) -> None:
        st = self.server.state
        force_all = bool(body.get("all", False))
        target_job_id = body.get("job_id")
        if target_job_id is not None:
            target_job_id = validate_job_id(str(target_job_id))
        reaped = st.reap_expired(force_all=force_all, target_job_id=target_job_id)
        self._send_json(
            200,
            {
                "ok": True,
                "cleaned_jobs": reaped,
                "remaining_jobs": st.list_jobs(),
                "disk": st.disk_usage(),
            },
        )


def reaper_loop(state: RelayState, interval: int) -> None:
    while not state.stop_event.wait(interval):
        try:
            state.reap_expired()
        except Exception:
            LOG.exception("Reaper loop error")


def main() -> int:
    parser = argparse.ArgumentParser(description="Loopback-only OpenHarmony HDC staging relay daemon")
    parser.add_argument("--host", default=os.environ.get("HDC_RELAY_HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int, default=int(os.environ.get("HDC_RELAY_PORT", DEFAULT_PORT)))
    parser.add_argument("--stage-dir", default=os.environ.get("HDC_RELAY_STAGE_DIR", DEFAULT_STAGE_DIR))
    parser.add_argument("--state-dir", default=os.environ.get("HDC_RELAY_STATE_DIR", DEFAULT_STATE_DIR))
    parser.add_argument(
        "--hdc-server",
        default=os.environ.get("HDC_RELAY_HDC_SERVER", ""),
        help="Optional local hdc server address (e.g. 127.0.0.1:8710); omit to use hdc default",
    )
    parser.add_argument(
        "--retain-seconds",
        type=int,
        default=int(os.environ.get("HDC_RELAY_RETAIN_SECONDS", DEFAULT_RETAIN_SECONDS)),
    )
    parser.add_argument(
        "--min-free-bytes",
        type=int,
        default=int(os.environ.get("HDC_RELAY_MIN_FREE_BYTES", DEFAULT_MIN_FREE_BYTES)),
    )
    parser.add_argument(
        "--reaper-interval",
        type=int,
        default=int(os.environ.get("HDC_RELAY_REAPER_INTERVAL", DEFAULT_REAPER_INTERVAL)),
    )
    parser.add_argument(
        "--device-desc",
        default=os.environ.get("HDC_RELAY_DEVICE_DESC", ""),
        help="Default sharer-maintained device description (overridden live by <state-dir>/device.desc)",
    )
    parser.add_argument("--daemon", action="store_true", help="Detach into a background daemon (setsid double-fork)")
    parser.add_argument("--log-file", default="", help="Log file path (used in --daemon mode or when specified)")
    args = parser.parse_args()

    if args.host not in ("127.0.0.1", "::1", "localhost"):
        print(f"ERROR: Refusing to bind non-loopback host '{args.host}' (zero-inbound-port policy)", file=sys.stderr)
        return 2

    state_dir = Path(args.state_dir)
    stage_dir = Path(args.stage_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)

    log_file = args.log_file or (str(state_dir / "relay.log") if args.daemon else "")

    if args.daemon:
        pid = os.fork()
        if pid > 0:
            return 0
        os.setsid()
        pid2 = os.fork()
        if pid2 > 0:
            os._exit(0)
        os.chdir("/")
        devnull_fd = os.open(os.devnull, os.O_RDWR)
        log_fd = os.open(log_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.dup2(devnull_fd, 0)
        os.dup2(log_fd, 1)
        os.dup2(log_fd, 2)
        if devnull_fd > 2:
            os.close(devnull_fd)
        if log_fd > 2:
            os.close(log_fd)

    handlers: List[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if log_file and not args.daemon:
        handlers = [logging.FileHandler(log_file, encoding="utf-8")]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=handlers,
    )

    hdc_bin = resolve_hdc_bin()
    token = ensure_token(state_dir)
    state = RelayState(
        stage_root=stage_dir,
        state_dir=state_dir,
        token=token,
        hdc_bin=hdc_bin,
        hdc_server=args.hdc_server,
        retain_seconds=args.retain_seconds,
        min_free_bytes=args.min_free_bytes,
        device_desc_default=args.device_desc,
    )

    state.reap_expired()

    pid_path = state_dir / "relay.pid"
    pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")

    server = RelayHTTPServer((args.host, args.port), RelayHandler, state)
    reaper = threading.Thread(
        target=reaper_loop, args=(state, args.reaper_interval), daemon=True, name="stage-reaper"
    )
    reaper.start()

    def _handle_sig(signum, _frame):
        LOG.info("Received signal %d; shutting down relay server...", signum)
        state.stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    LOG.info(
        "HDC relay server listening on http://%s:%d | stage=%s | retain_on_fail=%ds | hdc=%s",
        args.host,
        args.port,
        state.stage_root,
        state.retain_seconds,
        hdc_bin,
    )
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        state.stop_event.set()
        server.server_close()
        try:
            if pid_path.is_file() and pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_path.unlink()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
