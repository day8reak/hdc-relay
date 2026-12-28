#!/usr/bin/env bash
# Offline end-to-end test suite for hdc-relay using an isolated mock `hdc`.
# Verifies:
# 1. Security controls (401 no-token, 403 Origin CSRF, 400 path traversal, 400 forbidden hdc subcmd)
# 2. Multi-host port requirement (refuses silent default host; lists hosts.d entries)
# 3. Directory push -> byte verification -> IMMEDIATE staging directory cleanup
# 4. Chunked resumable upload after simulated interruption
# 5. Failure/interruption TTL retention followed by automatic background reaper cleanup
# 6. Board shell streaming + exact non-zero exit code propagation
# 7. Recv file from board -> byte verification -> IMMEDIATE staging directory cleanup
# 8. hdc-wrapper port enforcement, reserved 8710 rejection, and kill/start blocking

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
SERVER_PY="${REPO_ROOT}/server/hdc-relay-server.py"
CLIENT_PY="${REPO_ROOT}/client/board-relay.py"
HDC_WRAP="${REPO_ROOT}/client/hdc-wrapper.sh"

TMPBASE="$(mktemp -d "/tmp/hdc-relay-test-XXXXXX")"
STAGE_DIR="$TMPBASE/stage"
STATE_DIR="$TMPBASE/state"
RELAY_DIR="$TMPBASE/remote-relay"
BOARD_FS="$TMPBASE/board_fs"
MOCK_HDC="$TMPBASE/mock_hdc"
PORT=18791

cleanup() {
  if [ -r "$STATE_DIR/relay.pid" ]; then
    kill -TERM "$(cat "$STATE_DIR/relay.pid")" 2>/dev/null || true
    sleep 0.3
  fi
  rm -rf "$TMPBASE"
}
trap cleanup EXIT

mkdir -p "$STAGE_DIR" "$STATE_DIR" "$RELAY_DIR/hosts.d" "$RELAY_DIR/tokens" "$RELAY_DIR/hdc-bin" "$BOARD_FS/data/local/tmp"

cat > "$MOCK_HDC" <<EOF
#!/usr/bin/env bash
set -euo pipefail
BOARD_FS="$BOARD_FS"
while [ \$# -gt 0 ]; do
  case "\$1" in
    -s|-t) shift 2 ;;
    *) break ;;
  esac
done
case "\${1:-}" in
  -v|version) echo 'Ver: 3.2.0e' ;;
  list) printf 'MOCKBOARD001\t\tUSB\tConnected\tlocalhost\n' ;;
  checkserver) echo 'Client version:Ver: 3.2.0e, server version:Ver: 3.2.0e' ;;
  file)
    sub="\${2:-}"; src="\${3:-}"; dst="\${4:-}"
    if [ "\$sub" = "send" ]; then
      mkdir -p "\$(dirname "\${BOARD_FS}\${dst}")"
      cp -f "\$src" "\${BOARD_FS}\${dst}"
      echo "FileTransfer finish"
    elif [ "\$sub" = "recv" ]; then
      cp -f "\${BOARD_FS}\${src}" "\$dst"
      echo "FileTransfer finish"
    else
      exit 1
    fi
    ;;
  shell)
    shift
    cmd="\$*"
    cmd="\${cmd//\/data\/local\/tmp/\${BOARD_FS}\/data\/local\/tmp}"
    bash -c "\$cmd"
    ;;
  *) exit 1 ;;
esac
EOF
chmod +x "$MOCK_HDC"
cp "$MOCK_HDC" "$RELAY_DIR/hdc-bin/hdc"
cp "$CLIENT_PY" "$RELAY_DIR/board-relay"
cp "$HDC_WRAP" "$RELAY_DIR/hdc"
chmod +x "$RELAY_DIR/hdc-bin/hdc" "$RELAY_DIR/board-relay" "$RELAY_DIR/hdc"

echo "=== 0. Starting isolated relay daemon on 127.0.0.1:${PORT} (retain=3s, reaper=1s) ==="
HDC_RELAY_HDC_BIN="$MOCK_HDC" python3 "$SERVER_PY" \
  --daemon --host 127.0.0.1 --port "$PORT" \
  --stage-dir "$STAGE_DIR" --state-dir "$STATE_DIR" \
  --retain-seconds 3 --reaper-interval 1 --min-free-bytes 1048576 \
  --device-desc "Owner: Tester | Device: MockBoard | RAM: 32G | OS: OpenHarmony-mock" \
  --log-file "$STATE_DIR/relay.log"

for _ in $(seq 1 30); do
  if [ -r "$STATE_DIR/token" ] && python3 -c "import socket; s=socket.create_connection(('127.0.0.1', ${PORT}), 0.5); s.close()" 2>/dev/null; then
    break
  fi
  sleep 0.1
done

cp "$STATE_DIR/token" "$RELAY_DIR/tokens/${PORT}.token"
printf '# host_alias\towner\thdc_port\trelay_port\tdevice_desc\ntesthost\ttester\t18790\t%s\tOwner: Tester | Device: MockBoard | RAM: 32G | OS: OpenHarmony-mock\n' "$PORT" \
  > "$RELAY_DIR/hosts.d/testhost.tsv"

echo "=== 1. Security controls (401, 403 Origin, 400 path traversal, 400 forbidden hdc) ==="
python3 - <<PY
import http.client, json
from pathlib import Path
tok = Path("$STATE_DIR/token").read_text().strip()
def req(method, path, headers=None, body=None):
    c = http.client.HTTPConnection("127.0.0.1", $PORT, timeout=10)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse(); txt = r.read().decode(); c.close()
    return r.status, txt
assert req("GET", "/health")[0] == 401
assert req("GET", "/health", {"Authorization": f"Bearer {tok}", "Origin": "http://evil.example"})[0] == 403
assert req("POST", "/jobs/init", {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
           json.dumps({"job_id": "trav-test-1234", "board_dst": "/data/local/tmp/", "files": [{"relpath": "../../etc/passwd", "size": 10}]}))[0] == 400
assert req("POST", "/hdc", {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
           json.dumps({"args": ["file", "send", "/etc/passwd", "/data/local/tmp/x"]}))[0] == 400
print("PASS: security controls")
PY

echo "=== 2. Multi-host port enforcement & live device description + host/board storage ==="
hosts_out="$(HDC_RELAY_DIR="$RELAY_DIR" "$RELAY_DIR/board-relay" hosts)"
echo "$hosts_out"
echo "$hosts_out" | grep -q "Owner: Tester | Device: MockBoard"
echo "$hosts_out" | grep -q "STAGE_FREE"
echo "$hosts_out" | grep -q "BOARD_FREE"
echo "$hosts_out" | grep -q "本机中转: $STAGE_DIR"
echo "$hosts_out" | grep -q "/data/local/tmp 剩余"
HDC_RELAY_DIR="$RELAY_DIR" "$RELAY_DIR/board-relay" -p "$PORT" status | grep -q "/data/local/tmp 剩余"
targets_out="$(HDC_RELAY_DIR="$RELAY_DIR" "$RELAY_DIR/board-relay" -p "$PORT" targets)"
echo "$targets_out" | grep -q "Owner: Tester | Device: MockBoard"
echo "$targets_out" | grep -q "本机中转: $STAGE_DIR"
echo "$targets_out" | grep -q "设备存储: MOCKBOARD001 -> /data/local/tmp 剩余"
# Live update via <state-dir>/device.desc without restarting daemon
echo "Owner: Tester | Device: MockBoard-v2 | RAM: 64G | OS: OpenHarmony-mock2" > "$STATE_DIR/device.desc"
HDC_RELAY_DIR="$RELAY_DIR" "$RELAY_DIR/board-relay" -p "$PORT" targets | grep -q "MockBoard-v2"
set +e
env -u HDC_RELAY_PORT HDC_RELAY_DIR="$RELAY_DIR" "$RELAY_DIR/board-relay" status >/dev/null 2>&1; rc_br=$?
env -u OHOS_HDC_SERVER_PORT HDC_RELAY_DIR="$RELAY_DIR" "$RELAY_DIR/hdc" list targets -v >/dev/null 2>&1; rc_hdc=$?
env -u OHOS_HDC_SERVER_PORT HDC_RELAY_DIR="$RELAY_DIR" "$RELAY_DIR/hdc" -p 8710 list targets -v >/dev/null 2>&1; rc_8710=$?
env -u OHOS_HDC_SERVER_PORT HDC_RELAY_DIR="$RELAY_DIR" "$RELAY_DIR/hdc" -p 18790 kill >/dev/null 2>&1; rc_kill=$?
set -e
test "$rc_br" -eq 2 && test "$rc_hdc" -eq 2 && test "$rc_8710" -eq 2 && test "$rc_kill" -eq 2
env -u OHOS_HDC_SERVER_PORT HDC_RELAY_DIR="$RELAY_DIR" "$RELAY_DIR/hdc" -p 18790 list targets -v | grep -q MOCKBOARD001
echo "PASS: multi-host port & wrapper guards"

echo "=== 3. Directory push (5 MiB + manifest) + immediate cleanup ==="
mkdir -p "$TMPBASE/omc_pkg/sub"
dd if=/dev/urandom of="$TMPBASE/omc_pkg/model.omc" bs=1M count=5 status=none
echo '{"ok":true}' > "$TMPBASE/omc_pkg/sub/manifest.json"
HDC_RELAY_DIR="$RELAY_DIR" "$RELAY_DIR/board-relay" -p "$PORT" push "$TMPBASE/omc_pkg" /data/local/tmp/run1/
test -z "$(ls -A "$STAGE_DIR")"
cmp -s "$TMPBASE/omc_pkg/model.omc" "$BOARD_FS/data/local/tmp/run1/omc_pkg/model.omc"
cmp -s "$TMPBASE/omc_pkg/sub/manifest.json" "$BOARD_FS/data/local/tmp/run1/omc_pkg/sub/manifest.json"
echo "PASS: directory push & immediate cleanup"

echo "=== 4. Shell streaming & real exit code ==="
set +e
out="$(HDC_RELAY_DIR="$RELAY_DIR" "$RELAY_DIR/board-relay" -p "$PORT" shell "echo from_mock_board; exit 42")"
rc=$?
set -e
test "$rc" -eq 42
echo "$out" | grep -q "from_mock_board"
echo "PASS: shell exit code propagation (rc=42)"

echo "=== 5. Recv + immediate cleanup ==="
HDC_RELAY_DIR="$RELAY_DIR" "$RELAY_DIR/board-relay" -p "$PORT" recv /data/local/tmp/run1/omc_pkg/model.omc "$TMPBASE/pulled.omc"
cmp -s "$TMPBASE/omc_pkg/model.omc" "$TMPBASE/pulled.omc"
test -z "$(ls -A "$STAGE_DIR")"
echo "PASS: recv & immediate cleanup"

echo "=== 6. Interrupted upload -> retain -> resume -> immediate cleanup ==="
dd if=/dev/urandom of="$TMPBASE/resume9m.bin" bs=1M count=9 status=none
python3 - <<PY
import getpass, http.client, importlib.machinery, importlib.util, urllib.parse
loader = importlib.machinery.SourceFileLoader("br", "$RELAY_DIR/board-relay")
spec = importlib.util.spec_from_loader(loader.name, loader)
br = importlib.util.module_from_spec(spec)
loader.exec_module(br)
tok = br.load_token("$RELAY_DIR/tokens/${PORT}.token", $PORT)
items, is_dir = br.collect_local_files("$TMPBASE/resume9m.bin")
jid = br.compute_metadata_job_id(getpass.getuser(), "/data/local/tmp/run2/", "", is_dir, items)
st, resp = br.api_request_json("127.0.0.1", $PORT, tok, "POST", "/jobs/init", {
    "job_id": jid, "user": getpass.getuser(), "board_dst": "/data/local/tmp/run2/",
    "serial": "", "is_dir": is_dir, "files": [{"relpath": items[0][0], "size": items[0][2]}]
})
assert st == 200 and not resp["resumed"]
with open("$TMPBASE/resume9m.bin", "rb") as f:
    chunk = f.read(4 * 1024 * 1024)
c = http.client.HTTPConnection("127.0.0.1", $PORT, timeout=30)
q = urllib.parse.urlencode({"relpath": items[0][0], "offset": 0})
c.request("PUT", f"/jobs/{jid}/chunk?{q}", body=chunk, headers={"Authorization": f"Bearer {tok}", "Content-Length": str(len(chunk))})
assert c.getresponse().status == 200; c.close()
assert br.api_request_json("127.0.0.1", $PORT, tok, "POST", f"/jobs/{jid}/fail", {"reason": "drop"})[0] == 200
PY
resume_log="$(HDC_RELAY_DIR="$RELAY_DIR" "$RELAY_DIR/board-relay" -p "$PORT" push "$TMPBASE/resume9m.bin" /data/local/tmp/run2/ 2>&1)"
echo "$resume_log" | grep -q "RESUMING job"
cmp -s "$TMPBASE/resume9m.bin" "$BOARD_FS/data/local/tmp/run2/resume9m.bin"
test -z "$(ls -A "$STAGE_DIR")"
echo "PASS: resumable push & immediate cleanup"

echo "=== 7. Failure TTL retention (3s) -> background reaper auto-delete ==="
python3 - <<PY
import http.client, json, os, time
from pathlib import Path
tok = Path("$STATE_DIR/token").read_text().strip()
def post(path, body):
    c = http.client.HTTPConnection("127.0.0.1", $PORT, timeout=10)
    c.request("POST", path, body=json.dumps(body).encode(), headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
    r = c.getresponse(); txt = r.read().decode(); c.close()
    return r.status, json.loads(txt)
assert post("/jobs/init", {"job_id": "ttl-reap-123456", "user": "tester", "board_dst": "/data/local/tmp/", "files": [{"relpath": "x.bin", "size": 100}]})[0] == 200
assert post("/jobs/ttl-reap-123456/fail", {"reason": "test ttl"})[0] == 200
assert os.path.isdir("$STAGE_DIR/ttl-reap-123456")
time.sleep(1.0)
assert os.path.isdir("$STAGE_DIR/ttl-reap-123456")
time.sleep(3.8)
assert not os.path.exists("$STAGE_DIR/ttl-reap-123456")
print("PASS: failed job retained during TTL then auto-reaped")
PY

echo "=== ALL E2E TESTS PASSED ==="
