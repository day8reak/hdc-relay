# 编译服务器多机共享开发板 HDC 使用指南（按端口区分宿主机）

本目录（`/var/tmp/hdc-relay/`）供编译服务器上同组所有 Linux 用户使用。

**设计原则：一机固定一对端口，不默认写死某一台宿主机。**
任意一台本地接了 USB OpenHarmony 开发板的电脑都可以向本服务器映射自己专属的端口，用户在服务器上通过 **`-p <端口>`**（或环境变量）明确指定要连哪台宿主机的开发板。

---

## 一、先看有哪些宿主机在线 & 端口规划

随时执行以下命令，查看所有已登记宿主机及其端口实时在线状态（`ONLINE` / `OFFLINE`）：

```bash
/var/tmp/hdc-relay/board-relay hosts
# 或等价：
/var/tmp/hdc-relay/hdc hosts
```

### 端口分配规则（禁止使用默认 `8710`）

- **`8710`**：保留（防止与服务器已有 HDC 服务冲突，**请勿使用**）。
- **每台共享宿主机固定一对 `187xx` 端口**：
  - `HDC_PORT`（如 `18710` / `18730` / `18740`）：小文件（≤ 50 MiB）直连与交互式 `hdc shell`
  - `RELAY_PORT`（如 `18722` / `18732` / `18742`）：大文件（> 50 MiB）经宿主机本地磁盘中转（支持断点续传、成功后立刻清缓存、带板端独占锁）

### 两种通道怎么选

| 场景 | 推荐工具 | 核心优势 |
|---|---|---|
| **小文件（≤ 50 MiB）& 交互式调试**<br>脚本、配置文件、交互式 `hdc shell`、`hilog` | `/var/tmp/hdc-relay/hdc -p <HDC_PORT>` | 零中转延迟、原生 `hdc` 体验、支持交互式终端 |
| **大文件（> 50 MiB）& 自动化跑测**<br>`.omc` 模型、权重、大目录、回归测试 | `/var/tmp/hdc-relay/board-relay -p <RELAY_PORT>` | 4 MiB 分片更稳、**中断保留 10 分钟自动断点续传**、成功立刻删中转缓存、无哈希校验、带板端独占锁、返回真实退出码 |

---

## 二、首次配置（可选，少打路径）

建议在**你自己的账号下**建一次软链（避免覆盖自己已有的 `hdc`）：

```bash
mkdir -p ~/.local/bin
ln -sf /var/tmp/hdc-relay/board-relay ~/.local/bin/board-relay
ln -sf /var/tmp/hdc-relay/hdc ~/.local/bin/hdc-board
# 若 ~/.local/bin 不在 PATH 中：
# echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc && source ~/.bashrc
```

**两种指定宿主机端口的方式**（下文以 `<HDC_PORT>=18710`、`<RELAY_PORT>=18722` 为例，连其他宿主机请先跑 `board-relay hosts` 查看对应端口）：
- **方式 1（推荐，多机切换不易误操作）**：每条命令显式带 `-p <端口>`。
- **方式 2（当前终端固定连某一台机子）**：在当前 shell 临时导出环境变量后即可省掉 `-p`：
  ```bash
  export OHOS_HDC_SERVER_PORT=18710   # 给 hdc-board / 原生 hdc 使用
  export HDC_RELAY_PORT=18722         # 给 board-relay 使用
  ```
  *(注：如果既不传 `-p`/`-s` 也不设环境变量，两个工具都不会默认连某台机子，而是直接列出当前可用的宿主机端口表提示你选择。)*

---

## 三、小文件传输与交互式调试：HDC 直连方案（`-p <HDC_PORT>`）

> 适用：**≤ 50 MiB** 的脚本/配置传输、交互式 `shell`、`hilog` 等。

```bash
# 0. 查看所有共享宿主机及在线端口
hdc-board hosts

# 1. 指定宿主机 HDC 端口，检查版本与在线板子
hdc-board -p 18710 checkserver
hdc-board -p 18710 list targets -v
# （也兼容原生 hdc 的 -s 写法：hdc-board -s 127.0.0.1:18710 list targets -v）

# 2. 小文件直接传到板端（建议按自己用户名建目录）
hdc-board -p 18710 -t <BOARD_SERIAL> shell "mkdir -p /data/local/tmp/$USER/work"
hdc-board -p 18710 -t <BOARD_SERIAL> file send ./run_test.sh /data/local/tmp/$USER/work/

# 3. 小文件直接从板端拉回
hdc-board -p 18710 -t <BOARD_SERIAL> file recv /data/local/tmp/$USER/work/test.log ./

# 4. 进入交互式板端终端
hdc-board -p 18710 -t <BOARD_SERIAL> shell
```

如果你用**自己账号里已有的 `hdc`（需与目标宿主机版本一致）**，同样通过 `-s 127.0.0.1:<HDC_PORT>` 指定：

```bash
hdc -s 127.0.0.1:18710 list targets -v
hdc -s 127.0.0.1:18710 -t <BOARD_SERIAL> file send ./small.cfg /data/local/tmp/$USER/work/
```

**HDC 直连注意事项（必看）**：
1. **禁止使用默认端口 `8710`**。
2. **禁止对共享端口执行 `hdc kill` / `hdc start`**（会把对应宿主机本地 USB HDC server 杀掉；`/var/tmp/hdc-relay/hdc` 已自动拦截这两个命令）。
3. **直连不带排队锁**：操作前建议先跑一次 `board-relay -p <RELAY_PORT> status` 确认没人正在跑大型测试。
4. **大于 50 MiB 的文件请改用下方 `board-relay push`**。

---

## 四、大文件传输与自动化跑测：`board-relay` 中转方案（`-p <RELAY_PORT>`）

### 1. 查看某台宿主机的中转状态、剩余空间、锁与板子

```bash
board-relay -p 18722 status
board-relay -p 18722 targets
```

### 2. 上传大文件或整个目录到开发板（`push`）

```bash
# 上传单个大文件（目标以 / 结尾表示目录 -> /data/local/tmp/$USER/work/model.omc）
board-relay -p 18722 push ~/work/out/model.omc /data/local/tmp/$USER/work/

# 上传单个文件并重命名
board-relay -p 18722 push ~/work/out/model.omc /data/local/tmp/$USER/work/custom_name.omc

# 上传整个目录（不带末尾 /：保留 omc_dir 目录名 -> /data/local/tmp/$USER/work/omc_dir/...）
board-relay -p 18722 push ~/work/out/omc_dir /data/local/tmp/$USER/work/

# 上传目录内的全部内容（带末尾 /：直接放到目标目录下 -> /data/local/tmp/$USER/work/...）
board-relay -p 18722 push ~/work/out/omc_dir/ /data/local/tmp/$USER/work/

# 宿主机连了多块在线板子时，用 -t 指定序列号
board-relay -p 18722 push -t <BOARD_SERIAL> ~/work/out/model.omc /data/local/tmp/$USER/work/
```

- **断点续传**：中途断网、Ctrl-C 或板子临时离线时，中转缓存会保留 **10 分钟**；10 分钟内重跑**完全相同的 `push` 命令**会自动输出 `RESUMING job ...` 从断点继续上传，不重传已完成分片，也不计算文件哈希。
- **成功即删**：推到板端并核对字节数一致后，宿主机中转目录会立刻被删除。

### 3. 在开发板上运行测试（`shell`）

```bash
# 带板端独占锁、实时回显输出、返回板端命令的真实退出码
board-relay -p 18722 shell "cd /data/local/tmp/$USER/work && ./run_test.sh"

# 指定板子序列号
board-relay -p 18722 shell -t <BOARD_SERIAL> "ls -lh /data/local/tmp/$USER/work"

# 只读查询且不想等锁时可加 --no-lock
board-relay -p 18722 shell --no-lock "df -h /data/local/tmp"
```

### 4. 从开发板拉回大输出/日志文件（`recv`）

```bash
board-relay -p 18722 recv /data/local/tmp/$USER/work/output.bin ./output.bin
board-relay -p 18722 recv /data/local/tmp/$USER/work/output.bin ./results/
```

### 5. 手动清理失败残留的中转缓存（`clean`）

```bash
board-relay -p 18722 clean --job-id <job_id>
board-relay -p 18722 clean --all
```

---

## 五、完整端到端示例

```bash
# 0. 查看在线宿主机并选定端口
board-relay hosts
export OHOS_HDC_SERVER_PORT=<HDC_PORT>
export HDC_RELAY_PORT=<RELAY_PORT>
board-relay status

# 1. 大体积模型走 board-relay 中转（断点续传 + 成功即删缓存）
BOARD_DIR="/data/local/tmp/$USER/omc_test"
board-relay push ~/work/out/model.omc "$BOARD_DIR/"

# 2. 小脚本/配置走 hdc-board 直连（≤50 MiB）
hdc-board file send ~/work/scripts/run_infer.sh "$BOARD_DIR/"

# 3. 上板执行测试（带板端独占锁并透传真实退出码）
board-relay shell "chmod +x $BOARD_DIR/run_infer.sh && cd $BOARD_DIR && ./run_infer.sh"

# 4. 拉回推理输出用于比对
board-relay recv "$BOARD_DIR/out_logits.bin" ./out_logits.bin

# 5. 测完清理板端大文件
board-relay shell "rm -rf $BOARD_DIR"
```

---

## 六、团队协作规范

1. **按用户名隔离板端路径**：请将文件上传到 `/data/local/tmp/<你的用户名>/...`，避免覆盖同组其他人的文件。
2. **用完及时清理板端大文件**：开发板 `/data/local/tmp` 空间有限，测试完成后请随手清理不再使用的 `.omc` 与权重。
3. **不要同时争抢同一块板子**：`board-relay` 默认自动排队；使用 `hdc-board` 直连前建议先看一眼 `board-relay -p <RELAY_PORT> status` 确认无人正在跑测。
4. **禁止使用 `8710` 端口，禁止对共享端口执行 `hdc kill` / `hdc start`**。
5. **不要外泄 Token**：`/var/tmp/hdc-relay/tokens/*.token` 仅供本服务器本地调用。

---

## 七、其他同学如何把自己的开发板也共享到本服务器

`/var/tmp/hdc-relay/hosts.d/` 与 `/var/tmp/hdc-relay/tokens/` 均带粘滞位（`1777`），任何同学都可自助接入（无需 `sudo`，彼此文件互不可删改）：

- **一键完整接入（推荐，同时支持大文件中转与小文件直连）**：在自己连着 USB 开发板的电脑上拉取 `hdc-relay` 仓库，执行 `./host/hdc-relay-host.sh init` 选定未占用端口（如 `18730` / `18732`），然后 `./host/hdc-relay-host.sh start` 即可自动完成转发与登记。
- **仅共享原生 HDC 直连（轻量方式）**：
  1. 在自己电脑建立反向隧道：`ssh -fMN -R 127.0.0.1:18730:127.0.0.1:8710 <你的账号>@<服务器>`；
  2. 在服务器自助写入登记文件（第 5 列填写共享者维护的设备描述，如型号、内存、系统版本等）：
     ```bash
     cat > "/var/tmp/hdc-relay/hosts.d/${USER}.tsv" <<'EOF'
     # host_alias	owner	hdc_port	relay_port	device_desc
     myhost	myuser	18730	-	共享者：你的名字 | 设备：DevBoard-X | 内存：32G | 系统：OpenHarmony-x.y.z
     EOF
     chmod 644 "/var/tmp/hdc-relay/hosts.d/${USER}.tsv"
     ```
     登记后，所有人运行 `board-relay hosts`、`hdc-board hosts` 以及 `board-relay -p <port> status/targets` 时都会看到该设备描述。

---

## 八、常见问题排查

| 报错 / 现象 | 原因 | 处理方法 |
|---|---|---|
| `No target HDC host port specified` / `Please specify which host's relay port` | 未指定要连哪台宿主机端口 | 先看提示里的宿主机表，加 `-p <端口>` 或设置环境变量 |
| `Cannot connect to workstation HDC relay` 或 `hdc-board` 连不上 | 对应宿主机反向隧道未开或已断 | 跑 `board-relay hosts` 确认该端口是否 `OFFLINE`，联系对应机主重开隧道 |
| `hdc` 提示版本不匹配 | 自带 `hdc` 与目标宿主机版本不一致 | 使用共享 `/var/tmp/hdc-relay/hdc` 或切换匹配版本 |
| `No Connected USB HDC board found` / `Offline` | 开发板未上电、重启中或 USB 接触不良 | 联系对应机主检查 USB；若已传完中转缓存，10 分钟内恢复后重跑原 `push` 命令即可直接上板 |
| `Insufficient space on ...` | 宿主机中转盘剩余空间不足（需留 5 GiB 余量） | 执行 `board-relay -p <PORT> status` 检查残留并用 `clean --all` 清理，或联系机主 |
