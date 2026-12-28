# Windows + WSL2 宿主机 USB HDC 与中转盘配置指南

如果你是在 **Windows + WSL2** 环境下连接 OpenHarmony USB 开发板，并将它通过 `hdc-relay` 共享给远端 Linux 编译服务器，下面这些实践细节可以帮你避开最常见的坑。

---

## 1. 为什么推荐将中转目录放在 Windows 数据盘（如 `/mnt/e/hdc-stage`）

WSL2 的根文件系统（`/`）存储在动态扩容的 `ext4.vhdx` 虚拟磁盘中，写入几个 GiB 的临时文件再删除后，**`.vhdx` 文件体积默认不会自动缩回**。

将 `RELAY_STAGE_DIR` 配置在 Windows 独立数据盘（例如 `/mnt/e/hdc-stage`）有以下好处：
- 中转文件在传输验证完成后立即删除，磁盘空间立刻归还给 Windows，不会撑大 `ext4.vhdx`；
- Windows 侧直观可见中转目录内容；
- 跨网传输瓶颈在 Tailscale/公网链路，DrvFs (`/mnt/e`) 的读写吞吐远高于网络链路，不会成为瓶颈。

---

## 2. 将 USB 开发板通过 `usbipd-win` 透传给 WSL2

在 Windows 上安装 [usbipd-win](https://github.com/dorssel/usbipd-win) 后：

### 2.1 查看并共享设备（仅首次需要管理员 PowerShell）

```powershell
usbipd list
# 找到你的 OpenHarmony HDC 设备（如 VID:PID 为 12d1:5000 或 12d1:1101），记下 BUSID（例如 1-1）
usbipd bind --busid <BUSID>
```

### 2.2 挂载到 WSL2（普通 PowerShell 或 WSL 内均可）

```powershell
usbipd attach --wsl --busid <BUSID>
```

### 2.3 给当前动态分配的 `/dev/bus/usb/BBB/DDD` 节点授权

每次重新插拔后设备编号都会变化，先在 WSL2 中通过 VID:PID 查找当前节点，再给该节点临时赋权（不要递归修改整个 `/dev/bus/usb`）：

```bash
# 示例：将 VID_PID 替换为你设备的实际值（用 lsusb 查看）
VID_PID="12d1:5000"
USB_NODE=$(
  for d in /sys/bus/usb/devices/*; do
    vid=$(cat "$d/idVendor" 2>/dev/null || true)
    pid=$(cat "$d/idProduct" 2>/dev/null || true)
    [ "$vid:$pid" = "$VID_PID" ] || continue
    printf '/dev/bus/usb/%03d/%03d\n' "$(cat "$d/busnum")" "$(cat "$d/devnum")"
  done | head -n 1
)
echo "USB_NODE=$USB_NODE"

# 若当前节点权限为 root:root 0600，仅对该节点临时赋权
sudo chmod 0666 "$USB_NODE"
# （若未配置免密 sudo，也可在 Windows 侧用 wsl.exe -d "$WSL_DISTRO_NAME" -u root -- chmod 0666 "$USB_NODE"）

# 重启本地 hdc 并确认在线
hdc kill -r
hdc list targets -v
```

---

## 3. 为什么本方案在严格 Tailscale Tailnet ACL 下也能无痛工作

在共享团队 Tailnet 中，管理员经常只放行入站 TCP `22` 端口，拦截 `8710`/`18710`/`18722` 等自定义端口。

`hdc-relay` 完全不依赖从服务器直连你电脑的任何入站端口：
- 所有端口（`RELAY_HDC_PORT` 与 `RELAY_PORT`）均通过宿主机**出站 SSH**（TCP 22）连到编译服务器，并由 SSH `RemoteForward` 绑定到服务器的 `127.0.0.1`；
- 宿主机本地 `hdc-relay-server.py` 仅监听 `127.0.0.1`，Windows 防火墙零改动、Tailnet ACL 零改动。

---

## 4. 建议的网络配置

如果宿主机通过 Tailscale 接入服务器，建议在 Windows `%USERPROFILE%\.wslconfig` 中使用镜像网络模式，让 WSL2 直接复用 Windows 的 Tailscale 链路：

```ini
[wsl2]
networkingMode=mirrored
dnsTunneling=true
```
