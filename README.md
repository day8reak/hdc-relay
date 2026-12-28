# hdc-relay

**零入站端口、多宿主机按端口隔离的 OpenHarmony HDC 大文件中转与板卡共享方案**（纯 Python 3 标准库 + Bash，无需 `sudo`，无需在宿主机部署 `sshd`）。

---

## 一、背景与痛点

在嵌入式 / 端侧 NPU（如 OpenHarmony 设备、OMC 模型编译与上板验证）的团队开发场景中，通常会遇到以下典型架构：

- **远端 Linux 编译服务器**：高核数、大内存，适合快速编译几百 MiB ~ 数 GiB 的模型/权重/二进制，但**没有直连物理开发板**；
- **个人开发机（Windows/WSL2、Linux 或 macOS）**：物理 USB 插着 OpenHarmony 开发板，但算力有限；
- **跨网络 / 严格 ACL 限制**：个人电脑处于家庭/公司 NAT 后，或接入团队共享 Tailscale Tailnet 时 **ACL 只放行 TCP 22**（不放行自定义端口如 `8710`/`18710`），无法直接从服务器连回宿主机；
- **大文件直传 `hdc` 的瓶颈**：即使通过 SSH 反向隧道把本机 `hdc` 映射到服务器，跨公网 / Tailscale peer-relay（30~80 ms RTT）直接跑 `hdc file send` 传几百 MiB ~ 数 GiB 文件非常慢、容易中断且**不支持断点续传**；
- **多人多机协作冲突**：服务器上同组多个 Linux 账号都需要上板跑测，且可能有多台个人电脑同时共享各自的开发板，不能互相覆盖默认端口（尤其是服务器原有 `8710`），也不能同时抢占同一块 USB 板子导致会话崩溃。

`hdc-relay` 针对上述全部痛点提供了一套轻量、免 root、可快速复现的标准化共享方案。

---

## 二、核心架构与设计亮点

```text
+----------------------------------------------------------------------+
|                   Remote Linux Build Server                          |
|  (Multiple team accounts: alice, bob, charlie ...)                   |
|                                                                      |
|  /var/tmp/hdc-relay/                                                 |
|    ├── board-relay        # 大文件分片中转 CLI (按 -p <port> 选宿主机)  |
|    ├── hdc                # 小文件直连安全封装 (按 -p <port> 选宿主机)  |
|    ├── hosts.d/ (1777)    # 各宿主机自助登记固定端口表 (*.tsv)          |
|    └── tokens/  (1777)    # 按端口隔离的鉴权 Token (<port>.token)      |
|                                                                      |
|    Host A: 127.0.0.1:18710 (HDC)  &  127.0.0.1:18722 (Relay)         |
|    Host B: 127.0.0.1:18730 (HDC)  &  127.0.0.1:18732 (Relay)         |
+---------------------------^---------------------------^--------------+
                            | SSH RemoteForward         | SSH RemoteForward
                            | (Zero inbound ports!)     | (Zero inbound ports!)
+---------------------------+--------------+  +---------+--------------+
| Host Workstation A (WSL2 / Linux / macOS)|  | Host Workstation B ... |
|  - Loopback hdc-relay-server (18722)     |  |  - Loopback server     |
|  - Staging dir (e.g. /mnt/e/hdc-stage)   |  |  - Staging dir         |
|    * Verified push/recv -> delete NOW    |  |  - Local USB HDC board |
|    * Failure/drop -> retain 10m & resume |  +------------------------+
|  - Local USB `hdc` (127.0.0.1:8710)      |
|  - Exclusive board lock (flock)          |
|                 | USB                    |
|        [ OpenHarmony Dev Board ]         |
+------------------------------------------+
```

### 核心特性

1. **零入站端口（防火墙/Tailnet ACL 友好）**：
   - 中转守护进程严格只绑定宿主机回环 `127.0.0.1:<RELAY_PORT>`；
   - 由宿主机主动向编译服务器建立 SSH `RemoteForward`，**宿主机无需开放任何入站端口，无需管理员权限改防火墙，也无需改 Tailnet ACL**；
   - 宿主机执行 `stop` 关闭隧道后，服务器端对应端口立即消失，开关完全掌握在机主手里。
2. **双通道按大小分工**：
   - **小文件（≤ 50 MiB）& 交互式调试**：走 `/var/tmp/hdc-relay/hdc -p <HDC_PORT>` 直连宿主机 HDC server，零中转延迟，支持交互式 `hdc shell`、`hilog` 等。
   - **大文件（> 50 MiB）& 自动化跑测**：走 `/var/tmp/hdc-relay/board-relay -p <RELAY_PORT>`，以 4 MiB 长连接分片流式落盘到宿主机中转目录，再由宿主机经**本地 USB `hdc`** 高速写入开发板。
3. **可靠的临时空间清理 + 断点续传（无 payload 哈希）**：
   - **成功立刻删除**：推送到板端并核对文件字节数一致后，立刻 `rmtree` 删除本次任务的宿主机中转目录；
   - **失败/中断短时保留（默认 10 分钟 / `600s`）**：网络抖动、Ctrl-C 或板子临时离线时保留已落盘分片 10 分钟，10 分钟内重跑同一条命令按字节偏移**自动断点续传**；超时后后台清理线程自动回收；
   - **零 payload 哈希**：仅使用轻量元数据（路径/大小/mtime）生成续传键，传输完成核对字节数与命令退出码，避免对数 GB 模型计算 md5/sha256；
   - **磁盘保护**：接收前自动检查中转盘剩余空间（默认保留 5 GiB 安全余量）。
4. **多宿主机按端口隔离 & 同组多账号自助协作**：
   - 工具**绝不默认写死某一台宿主机**，所有命令均按 `-p <port>`（或环境变量）区分宿主机；
   - `board-relay hosts` / `hdc hosts` 实时探测并列出全部已登记宿主机及其端口 `ONLINE`/`OFFLINE` 状态；
   - 服务器共享目录的 `hosts.d/` 与 `tokens/` 带粘滞位（`1777`），任意同学均可自助接入自己的电脑并登记独立端口（无需 `sudo`，彼此文件不可篡改）；
   - 每个宿主机内置 `flock` 独占锁，多人同时使用同一块板子时自动排队；`board-relay shell` 实时流式回显并透传板端命令的**真实退出码**。
5. **沙箱安全边界**：
   - 宿主机中转服务不提供宿主机 shell，所有磁盘 I/O 严格限制在 `--stage-dir` 之内（拒绝 `..` 路径穿越）；
   - 所有接口校验 Bearer Token 且拒绝含 `Origin` 头的请求（防本地浏览器 CSRF / DNS Rebinding）；
   - 服务器侧共享 `hdc` 封装禁止连接保留端口 `8710`，并拦截 `hdc kill` / `hdc start` 防止误杀宿主机本地 USB HDC 服务。

---

## 三、快速复现：把你的开发板共享到服务器（5 分钟上手）

> 适用环境：宿主机为 **Windows + WSL2**、**原生 Linux** 或 **macOS**（需要 `bash`、`python3 >= 3.8`、`ssh` 和本机 `hdc`）；服务器为任意 **Linux**（需要 `python3 >= 3.8` 和 `sshd`）。

### 第 1 步：确认本机 `hdc` 已连上开发板

```bash
hdc list targets -v
# 应看到类似：
# <BOARD_SERIAL>    USB    Connected    localhost
```

> **Windows + WSL2 用户提示**：请先参考 [docs/WSL2_USBIPD_GUIDE.md](docs/WSL2_USBIPD_GUIDE.md) 用 `usbipd` 将 USB 设备挂载到 WSL2，并将中转目录设在 Windows 独立数据盘（例如 `/mnt/e/hdc-stage`），避免临时大文件把 WSL2 的 `ext4.vhdx` 虚拟盘撑大。

### 第 2 步：在服务器上挑一对未占用的固定端口

登录到你的编译服务器，检查哪些 `187xx` 端口已被占用（**切勿使用 `8710`**）：

```bash
# 查看已登记的宿主机端口（如服务器已有其他同事接入）
/var/tmp/hdc-relay/board-relay hosts 2>/dev/null || true
# 检查当前监听的 187xx 端口
ss -tln | grep 187 || true
```

建议端口约定（每台宿主机固定一对）：
- 宿主机 1：`HDC=18710`，`RELAY=18722`
- 宿主机 2：`HDC=18730`，`RELAY=18732`
- 宿主机 3：`HDC=18740`，`RELAY=18742`

### 第 3 步：配置免密 SSH 到编译服务器

参考 [examples/ssh_config.example](examples/ssh_config.example) 在本机 `~/.ssh/config` 中配置到编译服务器的免密登录，确保 `ssh -o BatchMode=yes <server-alias> hostname` 能直接成功。

### 第 4 步：拉取仓库并初始化本机配置

```bash
git clone https://github.com/day8reak/hdc-relay.git
cd hdc-relay

# 生成 starter 配置 ~/.config/hdc-relay/host.env
./host/hdc-relay-host.sh init
```

编辑 `~/.config/hdc-relay/host.env`（完整字段说明见 [examples/host.env.example](examples/host.env.example)）：

```bash
RELAY_SSH_HOST="build-server"          # 你 ~/.ssh/config 中的服务器别名
RELAY_HOST_ALIAS="my-workstation"      # 显示在 `board-relay hosts` 中的宿主机名
RELAY_HOST_OWNER="alice"               # 机主名（便于同事联系）
RELAY_DEVICE_DESC="共享者：Alice | 设备：DevBoard-X | 内存：32G | 系统：OpenHarmony-x.y.z"  # 设备描述（由共享者维护）
RELAY_LOCAL_HDC_PORT="8710"            # 本机 hdc 监听端口
RELAY_HDC_PORT="18730"                 # 你选定的服务器直连 HDC 端口（勿用 8710）
RELAY_PORT="18732"                     # 你选定的服务器大文件中转端口
RELAY_STAGE_DIR="/mnt/e/hdc-stage"     # 宿主机中转目录（Linux/macOS 可用 /tmp/hdc-stage）
RELAY_RETAIN_SECONDS="600"             # 失败/中断保留时长（600s = 10 分钟）
```

*(可选：如果服务器上有与你本机版本一致的 Linux `hdc` 目录，可填写 `RELAY_REMOTE_HDC_SRC="$HOME/tools/hdc"`，脚本会自动将其发布到共享 `/var/tmp/hdc-relay/hdc-bin/` 供所有服务器账号使用。)*

### 第 5 步：一键启动并验证

```bash
./host/hdc-relay-host.sh start     # 启动本地守护进程 + SSH 反向隧道 + 自动登记到服务器
./host/hdc-relay-host.sh status    # 查看隧道、端口表、中转目录与在线板子
./host/hdc-relay-host.sh set-desc "共享者：Alice | 设备：DevBoard-X | 内存：32G | 系统：OpenHarmony-x.y.z"  # 随时更新并同步设备描述（无需重启守护进程）
./host/hdc-relay-host.sh stop      # 停止共享（立即关闭服务器端口与本地守护进程）
```

---

## 四、服务器侧多用户使用方法

服务器上的所有 Linux 账号（无需任何配置）都可以直接查看服务器文档 [docs/SERVER_USAGE.md](docs/SERVER_USAGE.md)（自动同步到服务器 `/var/tmp/hdc-relay/README.md`）：

```bash
# 1. 查看所有已共享宿主机及实时 ONLINE/OFFLINE 端口
/var/tmp/hdc-relay/board-relay hosts

# 2. 小文件（≤50 MiB）& 交互式 shell：按宿主机 HDC 端口直连
/var/tmp/hdc-relay/hdc -p 18730 list targets -v
/var/tmp/hdc-relay/hdc -p 18730 file send ./run_test.sh /data/local/tmp/$USER/work/

# 3. 大文件（>50 MiB）& 独占锁跑测：按宿主机 Relay 端口中转
/var/tmp/hdc-relay/board-relay -p 18732 status
/var/tmp/hdc-relay/board-relay -p 18732 push ~/out/model.omc /data/local/tmp/$USER/work/
/var/tmp/hdc-relay/board-relay -p 18732 shell "cd /data/local/tmp/$USER/work && ./run_test.sh"
/var/tmp/hdc-relay/board-relay -p 18732 recv /data/local/tmp/$USER/work/output.bin ./output.bin
```

如果当前终端只想固定连某一台宿主机，也可临时导出环境变量省掉 `-p`：

```bash
export OHOS_HDC_SERVER_PORT=18730
export HDC_RELAY_PORT=18732
```

---

## 五、本地离线自测

无需真实开发板或远端服务器，可直接运行离线 Mock HDC 端到端测试，验证：目录推送、成功立刻清理、断点续传、失败 TTL 自动回收、Shell 真实退出码透传、回拉清理、安全校验（401/403/400）以及多端口强制校验：

```bash
./tests/test_relay_e2e.sh
```

---

## 六、目录结构

```text
.
├── server/
│   └── hdc-relay-server.py     # 宿主机回环中转守护进程（纯 Python 3 stdlib）
├── client/
│   ├── board-relay.py          # 服务器侧多机大文件中转 CLI
│   └── hdc-wrapper.sh          # 服务器侧多机小文件 HDC 安全封装
├── host/
│   └── hdc-relay-host.sh       # 宿主机一键管理脚本 (init/start/status/stop/sync/clean/log)
├── examples/
│   ├── host.env.example        # 宿主机配置模板
│   └── ssh_config.example      # ~/.ssh/config 模板
├── docs/
│   ├── SERVER_USAGE.md         # 同步到服务器 /var/tmp/hdc-relay/README.md 的使用指南
│   └── WSL2_USBIPD_GUIDE.md    # Windows/WSL2 USB 透传与中转盘配置指南
└── tests/
    └── test_relay_e2e.sh       # 本地离线 Mock HDC 端到端测试套件
```

## License

MIT
