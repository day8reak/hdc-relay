#!/usr/bin/env python3
"""Multi-host CLI on a shared Linux build server to push large artifacts and
run board tests via a host workstation's loopback staging relay.

Each participating host workstation exposes its own fixed localhost port pair
on the build server via SSH RemoteForward:
  - <hdc_port>   (e.g. 18710, 18730): raw HDC for small files & interactive shell
  - <relay_port> (e.g. 18722, 18732): chunked staging relay for large files

Key properties:
- Never hardcodes a single default host: pass `-p <port>` or `HDC_RELAY_PORT`.
- Run `board-relay hosts` to list all registered hosts & live ONLINE status.
- NO payload hashing (metadata-only resume key + byte-count verification).
- Resumes interrupted uploads automatically within the host's retention window
  (default 10 minutes), and deletes staged files immediately on verified success.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import http.client
import json
import os
import posixpath
import socket
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_HOST = os.environ.get("HDC_RELAY_HOST", "127.0.0.1")
DEFAULT_PORT_ENV = os.environ.get("HDC_RELAY_PORT", "").strip()
DEFAULT_RELAY_DIR = os.environ.get("HDC_RELAY_DIR", "/var/tmp/hdc-relay")
DEFAULT_TOKEN_FILE = os.environ.get("HDC_RELAY_TOKEN_FILE", "").strip()
CHUNK_SIZE = int(os.environ.get("HDC_RELAY_CHUNK_BYTES", str(4 * 1024 * 1024)))  # 4 MiB
CHUNK_RETRIES = 3


def tcp_port_open(host: str, port: int, timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def load_registered_hosts(relay_dir: str = DEFAULT_RELAY_DIR) -> List[Dict[str, Any]]:
    hosts_dir = Path(relay_dir) / "hosts.d"
    entries: List[Dict[str, Any]] = []
    if not hosts_dir.is_dir():
        return entries
    for p in sorted(hosts_dir.glob("*.tsv")):
        try:
            for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) < 4:
                    parts = line.split(None, 4)
                if len(parts) < 4:
                    continue
                entries.append(
                    {
                        "name": parts[0],
                        "owner": parts[1],
                        "hdc_port": parts[2],
                        "relay_port": parts[3],
                        "notes": parts[4] if len(parts) >= 5 else "",
                        "file": p.name,
                    }
                )
        except OSError:
            continue
    return entries


def probe_relay_health(host: str, port: int, relay_dir: str = DEFAULT_RELAY_DIR, timeout: float = 2.0) -> Optional[Dict[str, Any]]:
    token_path = Path(relay_dir) / "tokens" / f"{port}.token"
    if not token_path.is_file():
        return None
    try:
        tok = token_path.read_text(encoding="utf-8").strip()
        if not tok:
            return None
    except OSError:
        return None
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", "/health", headers={"Authorization": f"Bearer {tok}"})
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        if resp.status != 200:
            return None
        data = json.loads(raw)
        return data if isinstance(data, dict) and data.get("ok") else None
    except Exception:
        return None
    finally:
        conn.close()


def print_hosts_table(host: str = DEFAULT_HOST, relay_dir: str = DEFAULT_RELAY_DIR, stream=None) -> None:
    from concurrent.futures import ThreadPoolExecutor

    out = stream or sys.stdout
    entries = load_registered_hosts(relay_dir)
    if not entries:
        print(f"No hosts registered in {relay_dir}/hosts.d/", file=out)
        return

    def _probe_entry(e: Dict[str, Any]) -> Dict[str, Any]:
        hp = e["hdc_port"]
        rp = e["relay_port"]
        hp_open = hp.isdigit() and tcp_port_open(host, int(hp))
        rp_open = rp.isdigit() and tcp_port_open(host, int(rp))
        health = probe_relay_health(host, int(rp), relay_dir) if rp_open else None
        return {"entry": e, "hp_open": hp_open, "rp_open": rp_open, "health": health}

    with ThreadPoolExecutor(max_workers=min(8, max(1, len(entries)))) as ex:
        probed = list(ex.map(_probe_entry, entries))

    print(
        f"{'HOST':<14} {'OWNER':<12} {'HDC_PORT(<=50M)':<18} {'RELAY_PORT(>50M)':<19} {'STAGE_FREE':<22} {'BOARD_FREE'}",
        file=out,
    )
    print("-" * 110, file=out)
    for item in probed:
        e = item["entry"]
        hp = e["hdc_port"]
        rp = e["relay_port"]
        health = item["health"]
        hp_col = f"{hp} ({'ONLINE' if item['hp_open'] else 'OFFLINE'})" if hp.isdigit() else "-"
        rp_col = f"{rp} ({'ONLINE' if item['rp_open'] else 'OFFLINE'})" if rp.isdigit() else "-"
        stage_col = "-"
        board_col = "-"
        if health and isinstance(health.get("disk"), dict):
            du = health["disk"]
            stage_col = f"{fmt_bytes(int(du.get('free_bytes', 0)))} / {fmt_bytes(int(du.get('total_bytes', 0)))}"
        elif item["rp_open"]:
            stage_col = "(unreachable/no-token)"

        bs_map = (health.get("board_storage") or {}) if health else {}
        if isinstance(bs_map, dict) and bs_map:
            first_bs = next(iter(bs_map.values()))
            if isinstance(first_bs, dict):
                board_col = (
                    f"{fmt_bytes(int(first_bs.get('free_bytes', 0)))} / "
                    f"{fmt_bytes(int(first_bs.get('total_bytes', 0)))}"
                )
                if len(bs_map) > 1:
                    board_col += f" (+{len(bs_map) - 1})"

        print(f"{e['name']:<14} {e['owner']:<12} {hp_col:<18} {rp_col:<19} {stage_col:<22} {board_col}", file=out)

        if health:
            stage_root = health.get("stage_root", "")
            targets = health.get("targets") or []
            connected_items = [t for t in targets if str(t.get("state", "")).lower() == "connected"]
            lock = health.get("board_lock")
            lock_txt = f"busy({lock.get('owner', '?')})" if isinstance(lock, dict) else "idle"
            du = health.get("disk") or {}
            free_txt = fmt_bytes(int(du.get("free_bytes", 0))) if du else "?"
            total_txt = fmt_bytes(int(du.get("total_bytes", 0))) if du else "?"
            print(
                f"  本机中转: {stage_root} (剩余 {free_txt} / 共 {total_txt}) | 锁: {lock_txt}",
                file=out,
            )
            if connected_items:
                parts = []
                for t in connected_items:
                    ser = t.get("serial", "")
                    st_info = t.get("storage") or bs_map.get(ser)
                    if isinstance(st_info, dict):
                        bf = fmt_bytes(int(st_info.get("free_bytes", 0)))
                        bt = fmt_bytes(int(st_info.get("total_bytes", 0)))
                        bp = st_info.get("path", "/data/local/tmp")
                        parts.append(f"{ser} ({bp} 剩余 {bf} / 共 {bt})")
                    else:
                        parts.append(ser)
                print(f"  在线设备: {'; '.join(parts)}", file=out)
            else:
                print("  在线设备: 0 Connected", file=out)

        live_desc = (health.get("device_desc") or "").strip() if health else ""
        desc = live_desc or (e.get("notes") or "").strip()
        print(f"  设备描述: {desc if desc else '(未填写)'}", file=out)


def resolve_port_or_exit(args: argparse.Namespace) -> int:
    raw = str(args.port).strip() if args.port is not None else DEFAULT_PORT_ENV
    if not raw:
        print(
            "ERROR: Please specify which host's relay port to use via -p <port> or export HDC_RELAY_PORT=<port>.",
            file=sys.stderr,
        )
        print("", file=sys.stderr)
        print_hosts_table(args.host, DEFAULT_RELAY_DIR, stream=sys.stderr)
        print("", file=sys.stderr)
        print("Example:", file=sys.stderr)
        print("  board-relay -p 18722 status", file=sys.stderr)
        print("  export HDC_RELAY_PORT=18722 && board-relay status", file=sys.stderr)
        raise SystemExit(2)
    if not raw.isdigit():
        raise SystemExit(f"ERROR: Invalid port '{raw}' (must be an integer, e.g. 18722)")
    port = int(raw)
    if port == 8710:
        raise SystemExit("ERROR: Port 8710 is reserved; use a dedicated host relay port (e.g. 18722).")
    if not (1024 <= port <= 65535):
        raise SystemExit(f"ERROR: Port {port} out of allowed range 1024..65535")
    return port


def resolve_token_file(args: argparse.Namespace, port: int) -> str:
    if args.token_file:
        return args.token_file
    if DEFAULT_TOKEN_FILE:
        return DEFAULT_TOKEN_FILE
    return str(Path(DEFAULT_RELAY_DIR) / "tokens" / f"{port}.token")


def load_token(token_file: str, port: int) -> str:
    env_tok = os.environ.get("HDC_RELAY_TOKEN", "").strip()
    if env_tok:
        return env_tok
    p = Path(token_file)
    if not p.is_file():
        raise SystemExit(
            f"ERROR: Relay token file not found for port {port}: {token_file}\n"
            f"Run `board-relay hosts` to see available host ports, or ask the host owner to start their tunnel."
        )
    tok = p.read_text(encoding="utf-8").strip()
    if not tok:
        raise SystemExit(f"ERROR: Empty relay token file: {token_file}")
    return tok


def fmt_bytes(n: int) -> str:
    v = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if v < 1024.0 or unit == "TiB":
            return f"{v:.1f} {unit}" if unit != "B" else f"{int(v)} B"
        v /= 1024.0
    return f"{n} B"


def api_request_json(
    host: str,
    port: int,
    token: str,
    method: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
    timeout: int = 60,
) -> Tuple[int, Dict[str, Any]]:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        headers = {"Authorization": f"Bearer {token}"}
        payload: Optional[bytes] = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            data = {"raw": raw}
        return resp.status, data
    except OSError as exc:
        raise SystemExit(
            f"ERROR: Cannot connect to workstation HDC relay at {host}:{port} ({exc}).\n"
            f"Run `board-relay hosts` to check ONLINE ports or ask the host owner to start their tunnel."
        ) from exc
    finally:
        conn.close()


def stream_ndjson_post(
    host: str,
    port: int,
    token: str,
    path: str,
    body: Dict[str, Any],
    timeout: Optional[int] = None,
):
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        }
        conn.request("POST", path, body=payload, headers=headers)
        resp = conn.getresponse()
        if resp.status != 200:
            err_raw = resp.read().decode("utf-8", errors="replace")
            raise SystemExit(f"ERROR: HTTP {resp.status} from {path}: {err_raw.strip()}")
        while True:
            line = resp.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            yield json.loads(text)
    except OSError as exc:
        raise SystemExit(
            f"ERROR: Connection error talking to relay {host}:{port} ({exc})."
        ) from exc
    finally:
        conn.close()


def collect_local_files(src: str) -> Tuple[List[Tuple[str, Path, int, int]], bool]:
    """Collect (relpath, local_path, size, mtime_ns) without reading file payloads."""
    trailing_slash = src.endswith("/") and len(src) > 1
    p = Path(src).expanduser().resolve()
    if not p.exists():
        raise SystemExit(f"ERROR: Source path does not exist: {src}")
    if p.is_file():
        st = p.stat()
        return [(p.name, p, st.st_size, st.st_mtime_ns)], False
    if p.is_dir():
        items: List[Tuple[str, Path, int, int]] = []
        base_prefix = "" if trailing_slash else p.name
        for root, dirs, files in os.walk(p):
            dirs.sort()
            files.sort()
            for fn in files:
                raw_fp = Path(root) / fn
                resolved_fp = raw_fp.resolve() if raw_fp.is_symlink() else raw_fp
                if not resolved_fp.is_file():
                    continue
                rel = raw_fp.relative_to(p).as_posix()
                relpath = posixpath.join(base_prefix, rel) if base_prefix else rel
                st = resolved_fp.stat()
                items.append((relpath, raw_fp, st.st_size, st.st_mtime_ns))
        if not items:
            raise SystemExit(f"ERROR: Source directory contains no files: {src}")
        return items, True
    raise SystemExit(f"ERROR: Unsupported source type: {src}")


def compute_metadata_job_id(
    user: str,
    board_dst: str,
    serial: str,
    is_dir: bool,
    items: List[Tuple[str, Path, int, int]],
) -> str:
    """Deterministic resume key from file metadata ONLY (zero payload hashing)."""
    meta_sig = {
        "v": 1,
        "user": user,
        "board_dst": board_dst,
        "serial": serial,
        "is_dir": is_dir,
        "files": [
            {"relpath": rp, "size": sz, "mtime_ns": mt}
            for rp, _lp, sz, mt in items
        ],
    }
    digest = hashlib.sha256(
        json.dumps(meta_sig, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:24]
    safe_user = "".join(c if c.isalnum() else "_" for c in user)[:16] or "user"
    return f"push-{safe_user}-{digest}"


def cmd_status(args: argparse.Namespace, token: str) -> int:
    status, data = api_request_json(args.host, args.port, token, "GET", "/health", timeout=20)
    if status != 200 or not data.get("ok"):
        print(f"ERROR: HTTP {status}: {data}", file=sys.stderr)
        return 1
    disk = data["disk"]
    retain_s = int(data["retain_on_fail_seconds"])
    print(f"Relay: OK (http://{args.host}:{args.port}, uptime={data['uptime_seconds']}s)")
    if data.get("device_desc"):
        print(f"设备描述: {data['device_desc']}")
    print(
        f"本机中转: {data['stage_root']} | 剩余 {fmt_bytes(disk['free_bytes'])} / "
        f"共 {fmt_bytes(disk['total_bytes'])} | 失败保留 {retain_s}s"
    )
    lock = data.get("board_lock")
    print(f"Board lock: {lock if lock else 'idle'}")
    bs_map = data.get("board_storage") or {}
    print("USB HDC targets:")
    raw = data.get("targets_raw") or "[Empty]"
    for line in raw.splitlines():
        ser = line.strip().split()[0] if line.strip() else ""
        st_info = bs_map.get(ser) if isinstance(bs_map, dict) else None
        if isinstance(st_info, dict):
            bf = fmt_bytes(int(st_info.get("free_bytes", 0)))
            bt = fmt_bytes(int(st_info.get("total_bytes", 0)))
            bp = st_info.get("path", "/data/local/tmp")
            print(f"  {line}   [{bp} 剩余 {bf} / 共 {bt}]")
        else:
            print(f"  {line}")
    jobs = data.get("jobs") or []
    print(f"Staged jobs ({len(jobs)}):")
    if not jobs:
        print(f"  (none - {data['stage_root']} is clean)")
    else:
        for j in jobs:
            ttl = (
                "active"
                if j["active"]
                else (f"{j['ttl_remaining_seconds']}s left" if j["ttl_remaining_seconds"] is not None else "n/a")
            )
            print(
                f"  {j['job_id']} | user={j['user']} | state={j['state']} | "
                f"{fmt_bytes(j['staged_bytes'])}/{fmt_bytes(j['total_bytes'])} | {ttl}"
            )
            if j.get("last_error"):
                print(f"    last_error: {j['last_error']}")
    return 0


def cmd_targets(args: argparse.Namespace, token: str) -> int:
    status, data = api_request_json(args.host, args.port, token, "GET", "/targets", timeout=20)
    if status != 200:
        print(f"ERROR: HTTP {status}: {data}", file=sys.stderr)
        return 1
    if data.get("device_desc"):
        print(f"设备描述: {data['device_desc']}")
    if isinstance(data.get("disk"), dict):
        du = data["disk"]
        stage_root = data.get("stage_root", "")
        print(
            f"本机中转: {stage_root} (剩余 {fmt_bytes(int(du.get('free_bytes', 0)))} / "
            f"共 {fmt_bytes(int(du.get('total_bytes', 0)))})"
        )
    bs_map = data.get("board_storage") or {}
    if isinstance(bs_map, dict):
        for ser, st_info in bs_map.items():
            if isinstance(st_info, dict):
                bf = fmt_bytes(int(st_info.get("free_bytes", 0)))
                bt = fmt_bytes(int(st_info.get("total_bytes", 0)))
                bp = st_info.get("path", "/data/local/tmp")
                print(f"设备存储: {ser} -> {bp} 剩余 {bf} / 共 {bt}")
    print(data.get("raw") or "[Empty]")
    return 0


def cmd_push(args: argparse.Namespace, token: str) -> int:
    user = getpass.getuser()
    serial = args.serial or ""
    board_dst = args.board_dst
    if not board_dst.startswith("/"):
        raise SystemExit("ERROR: board_dst must be an absolute path on the board (e.g. /data/local/tmp/work/)")

    items, is_dir = collect_local_files(args.src)
    total_bytes = sum(sz for _rp, _lp, sz, _mt in items)
    job_id = compute_metadata_job_id(user, board_dst, serial, is_dir, items)

    init_body = {
        "job_id": job_id,
        "user": user,
        "board_dst": board_dst,
        "serial": serial,
        "is_dir": is_dir,
        "files": [{"relpath": rp, "size": sz} for rp, _lp, sz, _mt in items],
    }
    status, init_resp = api_request_json(args.host, args.port, token, "POST", "/jobs/init", init_body, timeout=30)
    if status != 200 or not init_resp.get("ok"):
        print(f"ERROR: init failed (HTTP {status}): {init_resp.get('error', init_resp)}", file=sys.stderr)
        return 1

    stage_root = init_resp.get("stage_root", "stage_dir")
    retain_s = int(init_resp.get("retain_on_fail_seconds", 600))
    offsets: Dict[str, int] = {k: int(v) for k, v in init_resp["offsets"].items()}
    resumed = bool(init_resp.get("resumed"))
    already_sent = sum(offsets.values())
    if resumed and already_sent > 0:
        print(
            f"[board-relay] RESUMING job {job_id}: {fmt_bytes(already_sent)} / {fmt_bytes(total_bytes)} "
            f"already staged at {stage_root}",
            file=sys.stderr,
        )
    else:
        print(
            f"[board-relay] Starting job {job_id}: {len(items)} file(s), {fmt_bytes(total_bytes)} "
            f"-> {stage_root} -> board:{board_dst} (no payload hash)",
            file=sys.stderr,
        )

    conn: Optional[http.client.HTTPConnection] = None
    sent_session = 0
    t_start = time.time()

    def ensure_conn() -> http.client.HTTPConnection:
        nonlocal conn
        if conn is None:
            conn = http.client.HTTPConnection(args.host, args.port, timeout=120)
        return conn

    def reset_conn() -> None:
        nonlocal conn
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            conn = None

    try:
        for idx, (relpath, local_path, file_size, _mt) in enumerate(items, 1):
            offset = offsets.get(relpath, 0)
            if offset == file_size and file_size > 0:
                print(
                    f"[board-relay] [{idx}/{len(items)}] {relpath}: 100% already staged ({fmt_bytes(file_size)})",
                    file=sys.stderr,
                )
                continue

            with open(local_path, "rb") as f:
                if file_size == 0:
                    q = urllib.parse.urlencode({"relpath": relpath, "offset": 0})
                    c = ensure_conn()
                    c.request(
                        "PUT",
                        f"/jobs/{job_id}/chunk?{q}",
                        body=b"",
                        headers={"Authorization": f"Bearer {token}", "Content-Length": "0"},
                    )
                    resp = c.getresponse()
                    _ = resp.read()
                    if resp.status != 200:
                        raise RuntimeError(f"0-byte chunk failed: HTTP {resp.status}")
                    continue

                f.seek(offset)
                while offset < file_size:
                    buf = f.read(min(CHUNK_SIZE, file_size - offset))
                    if not buf:
                        raise RuntimeError(f"unexpected EOF reading {local_path} at offset {offset}")
                    chunk_ok = False
                    last_err: Optional[Exception] = None
                    for attempt in range(1, CHUNK_RETRIES + 1):
                        try:
                            q = urllib.parse.urlencode({"relpath": relpath, "offset": offset})
                            c = ensure_conn()
                            c.request(
                                "PUT",
                                f"/jobs/{job_id}/chunk?{q}",
                                body=buf,
                                headers={
                                    "Authorization": f"Bearer {token}",
                                    "Content-Type": "application/octet-stream",
                                    "Content-Length": str(len(buf)),
                                },
                            )
                            resp = c.getresponse()
                            raw = resp.read().decode("utf-8", errors="replace")
                            if resp.status == 200:
                                data = json.loads(raw)
                                offset = int(data["new_offset"])
                                sent_session += len(buf)
                                chunk_ok = True
                                break
                            if resp.status == 409:
                                data = json.loads(raw)
                                actual = int(data["expected_offset"])
                                reset_conn()
                                f.seek(actual)
                                offset = actual
                                chunk_ok = True
                                break
                            raise RuntimeError(f"HTTP {resp.status}: {raw.strip()}")
                        except Exception as exc:
                            last_err = exc
                            reset_conn()
                            if attempt < CHUNK_RETRIES:
                                print(
                                    f"\n[board-relay] chunk retry {attempt}/{CHUNK_RETRIES} at offset {offset}: {exc}",
                                    file=sys.stderr,
                                )
                                time.sleep(2 * attempt)
                    if not chunk_ok:
                        raise RuntimeError(f"upload failed at offset {offset}: {last_err}")

                    done_total = already_sent + sent_session
                    pct = (done_total / total_bytes * 100.0) if total_bytes else 100.0
                    elapsed = max(0.001, time.time() - t_start)
                    speed = sent_session / elapsed
                    sys.stderr.write(
                        f"\r[board-relay] staging [{idx}/{len(items)}] {relpath}: "
                        f"{fmt_bytes(done_total)}/{fmt_bytes(total_bytes)} ({pct:.1f}%) "
                        f"@ {fmt_bytes(int(speed))}/s   "
                    )
                    sys.stderr.flush()
            if total_bytes > 0:
                sys.stderr.write("\n")
                sys.stderr.flush()
    except KeyboardInterrupt:
        reset_conn()
        print(
            f"\n[board-relay] Interrupted by user. Retaining partial staging at {stage_root} "
            f"for {retain_s}s (re-run same command to resume).",
            file=sys.stderr,
        )
        try:
            api_request_json(
                args.host,
                args.port,
                token,
                "POST",
                f"/jobs/{job_id}/fail",
                {"reason": "client interrupted (Ctrl-C)"},
                timeout=10,
            )
        except BaseException:
            pass
        return 130
    except Exception as exc:
        reset_conn()
        print(f"\nERROR: staging upload failed: {exc}", file=sys.stderr)
        print(
            f"[board-relay] Partial staging retained at {stage_root} for {retain_s}s; re-run same command to resume.",
            file=sys.stderr,
        )
        try:
            api_request_json(
                args.host,
                args.port,
                token,
                "POST",
                f"/jobs/{job_id}/fail",
                {"reason": str(exc)},
                timeout=10,
            )
        except BaseException:
            pass
        return 1
    finally:
        reset_conn()

    commit_ok = False
    for ev in stream_ndjson_post(
        args.host,
        args.port,
        token,
        f"/jobs/{job_id}/commit",
        {"serial": serial},
        timeout=None,
    ):
        etype = ev.get("event")
        if etype == "log":
            print(ev.get("msg", ""), file=sys.stderr)
        elif etype == "done":
            if ev.get("ok"):
                commit_ok = True
                print(
                    f"[board-relay] DONE: serial={ev.get('serial')} files={ev.get('files')} "
                    f"verified_bytes={ev.get('total_bytes')} stage_cleaned={ev.get('cleaned')}",
                    file=sys.stderr,
                )
            else:
                print(
                    f"ERROR: board push failed: {ev.get('error')} "
                    f"(staging retained for {ev.get('retained_seconds', retain_s)}s for retry)",
                    file=sys.stderr,
                )
                return 1
    return 0 if commit_ok else 1


def cmd_recv(args: argparse.Namespace, token: str) -> int:
    user = getpass.getuser()
    serial = args.serial or ""
    status, resp = api_request_json(
        args.host,
        args.port,
        token,
        "POST",
        "/jobs/recv-init",
        {"board_src": args.board_src, "serial": serial, "user": user},
        timeout=None,
    )
    if status != 200 or not resp.get("ok"):
        print(f"ERROR: recv-init failed (HTTP {status}): {resp.get('error', resp)}", file=sys.stderr)
        return 1

    job_id = resp["job_id"]
    filename = resp["filename"]
    total_bytes = int(resp["total_bytes"])
    retain_s = int(resp.get("retain_on_fail_seconds", 600))
    dst_path = Path(args.local_dst).expanduser()
    if dst_path.is_dir() or args.local_dst.endswith("/"):
        dst_path.mkdir(parents=True, exist_ok=True)
        out_file = dst_path / filename
    else:
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        out_file = dst_path

    print(
        f"[board-relay] Recv job {job_id}: board:{args.board_src} ({fmt_bytes(total_bytes)}) -> {out_file}",
        file=sys.stderr,
    )
    conn = http.client.HTTPConnection(args.host, args.port, timeout=120)
    try:
        conn.request("GET", f"/jobs/{job_id}/download?offset=0", headers={"Authorization": f"Bearer {token}"})
        hresp = conn.getresponse()
        if hresp.status != 200:
            raise RuntimeError(f"download failed: HTTP {hresp.status}: {hresp.read().decode('utf-8', 'replace')}")
        received = 0
        t0 = time.time()
        with open(out_file, "wb") as f:
            while True:
                buf = hresp.read(1024 * 1024)
                if not buf:
                    break
                f.write(buf)
                received += len(buf)
                elapsed = max(0.001, time.time() - t0)
                pct = (received / total_bytes * 100.0) if total_bytes else 100.0
                sys.stderr.write(
                    f"\r[board-relay] downloading: {fmt_bytes(received)}/{fmt_bytes(total_bytes)} "
                    f"({pct:.1f}%) @ {fmt_bytes(int(received / elapsed))}/s   "
                )
                sys.stderr.flush()
        sys.stderr.write("\n")
        if received != total_bytes:
            raise RuntimeError(f"byte-count mismatch: received={received}, expected={total_bytes}")
    except BaseException as exc:
        print(
            f"\nERROR: recv download failed ({exc}); workstation staging will auto-clean after {retain_s}s.",
            file=sys.stderr,
        )
        return 1
    finally:
        conn.close()

    ack_st, ack_data = api_request_json(
        args.host, args.port, token, "POST", f"/jobs/{job_id}/ack-recv", {}, timeout=20
    )
    print(
        f"[board-relay] DONE: saved {out_file} ({total_bytes} bytes, no hash) "
        f"stage_cleaned={ack_data.get('cleaned') if ack_st == 200 else False}",
        file=sys.stderr,
    )
    return 0


def cmd_shell(args: argparse.Namespace, token: str) -> int:
    command = " ".join(args.command).strip()
    if not command:
        raise SystemExit("ERROR: missing shell command")
    exit_code = 1
    try:
        for ev in stream_ndjson_post(
            args.host,
            args.port,
            token,
            "/shell",
            {
                "command": command,
                "serial": args.serial or "",
                "user": getpass.getuser(),
                "lock": not args.no_lock,
            },
            timeout=None,
        ):
            etype = ev.get("event")
            if etype == "out":
                sys.stdout.write(ev.get("data", ""))
                sys.stdout.flush()
            elif etype == "error":
                print(f"ERROR: {ev.get('error')}", file=sys.stderr)
            elif etype == "exit":
                exit_code = int(ev.get("code", 1))
    except KeyboardInterrupt:
        return 130
    return exit_code


def cmd_clean(args: argparse.Namespace, token: str) -> int:
    body: Dict[str, Any] = {"all": bool(args.all)}
    if args.job_id:
        body["job_id"] = args.job_id
    status, data = api_request_json(args.host, args.port, token, "POST", "/jobs/clean", body, timeout=30)
    if status != 200 or not data.get("ok"):
        print(f"ERROR: HTTP {status}: {data}", file=sys.stderr)
        return 1
    cleaned = data.get("cleaned_jobs") or []
    print(f"Cleaned {len(cleaned)} job(s): {', '.join(cleaned) if cleaned else '(none)'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="board-relay",
        description=(
            "Push large compiled artifacts to a shared workstation USB HDC board via its "
            "per-host relay port (specify -p <port> or export HDC_RELAY_PORT=<port>; "
            "run `board-relay hosts` to list available hosts)."
        ),
    )
    p.add_argument("--host", default=DEFAULT_HOST, help=f"Relay host (default: {DEFAULT_HOST})")
    p.add_argument(
        "-p",
        "--port",
        default=None,
        help="Target host's relay port (required unless HDC_RELAY_PORT is set; e.g. 18722). Run `board-relay hosts` to list.",
    )
    p.add_argument(
        "--token-file",
        default="",
        help=f"Token file (default: {DEFAULT_RELAY_DIR}/tokens/<port>.token)",
    )

    sub = p.add_subparsers(dest="subcmd", required=True)

    sub.add_parser("hosts", help="List registered host machines, their HDC/relay ports, and live ONLINE/OFFLINE status")
    sub.add_parser("status", help="Show relay health, staging free space, USB targets, and staged jobs")
    sub.add_parser("targets", help="List USB HDC targets connected to the workstation")

    sp_push = sub.add_parser("push", help="Stage file/dir on host -> USB hdc file send -> auto-clean")
    sp_push.add_argument("-t", "--serial", default="", help="Target board serial (optional if only 1 Connected)")
    sp_push.add_argument("src", help="Local file or directory on the build server")
    sp_push.add_argument("board_dst", help="Absolute destination path on the OpenHarmony board")

    sp_recv = sub.add_parser("recv", help="Pull file from board via host staging -> local path -> auto-clean")
    sp_recv.add_argument("-t", "--serial", default="", help="Target board serial")
    sp_recv.add_argument("board_src", help="Absolute file path on the OpenHarmony board")
    sp_recv.add_argument("local_dst", help="Local destination file or directory on the build server")

    sp_shell = sub.add_parser("shell", help="Run a command on the USB HDC board and return its real exit code")
    sp_shell.add_argument("-t", "--serial", default="", help="Target board serial")
    sp_shell.add_argument("--no-lock", action="store_true", help="Do not wait for exclusive board lock")
    sp_shell.add_argument("command", nargs=argparse.REMAINDER, help="Shell command to run on the board")

    sp_clean = sub.add_parser("clean", help="Clean expired (or specified/all idle) staging dirs on host")
    sp_clean.add_argument("--all", action="store_true", help="Remove all idle staging directories immediately")
    sp_clean.add_argument("--job-id", default="", help="Remove a specific idle job_id immediately")

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.subcmd == "hosts":
        print_hosts_table(args.host, DEFAULT_RELAY_DIR)
        return 0

    args.port = resolve_port_or_exit(args)
    token_file = resolve_token_file(args, args.port)
    token = load_token(token_file, args.port)

    if args.subcmd == "status":
        return cmd_status(args, token)
    if args.subcmd == "targets":
        return cmd_targets(args, token)
    if args.subcmd == "push":
        return cmd_push(args, token)
    if args.subcmd == "recv":
        return cmd_recv(args, token)
    if args.subcmd == "shell":
        if args.command and args.command[0] == "--":
            args.command = args.command[1:]
        return cmd_shell(args, token)
    if args.subcmd == "clean":
        return cmd_clean(args, token)
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
