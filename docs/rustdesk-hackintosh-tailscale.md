# RustDesk 控制黑苹果：Tailscale 直连运维记录

> 实测环境：Windows 控制端，Intel 黑苹果（macOS 15）被控端，RustDesk 1.5.4。
> 目标是绕开公网中继，只走 Tailscale 内网，并解决黑苹果硬件编码、键盘映射、隐私模式和崩溃自愈问题。

## 架构

```text
Windows RustDesk ── Tailscale ──> Mac RustDesk direct server :21118
```

在 Mac 的 `~/Library/Preferences/com.carriez.RustDesk/RustDesk2.toml` 的 `[options]` 中启用直连：

```toml
direct-server = 'Y'
direct-access-port = '21118'
```

Windows 连接地址使用 Mac 的 Tailscale IP：

```text
<mac-tailscale-ip>:21118
```

不要把 21118 暴露到公网；只允许可信内网访问。固定密码在被控端本地设置，不要写进仓库或聊天记录。

## macOS 权限

被控端必须给 RustDesk 以下权限，缺一都会出现“能连但黑屏/点不动”：

- 屏幕录制
- 辅助功能
- 输入监控

授权后完全退出并重启 RustDesk。

## 黑苹果编码坑

实测 H265 硬件编码（`hevc_videotoolbox`）反复报 `RAM encode failed: -1`，随后 RustDesk 进程退出。VP9 软件编码在 2560×1440 下也跟不上，画面会冻结。

稳定组合：

```toml
enable-hwcodec = 'N'
codec-preference = 'vp8'
```

控制端会话里同样选 **VP8 + 平衡/低画质**。这台双核四线程机器上，RustDesk 约占 23% 单核，明显轻于之前的 UU。

## Windows 键盘习惯

目标：`Ctrl+C` / `Ctrl+V` 直接对应 macOS 的复制/粘贴。

Windows 端对应 peer 配置（`%APPDATA%\RustDesk\config\peers\<peer>.toml`）：

```toml
keyboard_mode = 'legacy'
allow_swap_key = true
```

注意：`keyboard_mode = 'map'` 时交换 Ctrl/Command 实测无效，改 `legacy` 后正常。

## 剪贴板同步

剪贴板同步曾在日志出现 `clipboard updated on host` 后进程 signal 11 退出。临时关闭可恢复稳定：

```toml
enable-clipboard = 'N'
enable-file-transfer = 'N'
```

之后单独重新打开剪贴板同步实测正常，文件传输保持关闭。遇到同类崩溃时，先关剪贴板定位，不要同时改多个变量。

## 隐私模式（被控端黑屏）

被控端只负责“允许”隐私模式，真正开启在控制端。默认开启要写控制端 peer 配置：

```toml
privacy_mode = true
privacy-mode-impl-key = 'privacy_mode_impl_macos'
```

关键坑：实现键不能用 Windows 的 `privacy_mode_impl_mag`，否则 Mac 端会崩溃或远程看不到画面；必须用 `privacy_mode_impl_macos`。

不要用 macOS 显示器睡眠代替隐私模式，远程画面会黑屏或冻结。

## 崩溃自愈看门狗

macOS LaunchAgent 每 15 秒检查一次，进程不在就重新打开 RustDesk。保存为 `~/Library/LaunchAgents/com.example.rustdesk-watchdog.plist`（把路径换成实际安装位置）：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>com.example.rustdesk-watchdog</string>
<key>ProgramArguments</key><array><string>/bin/sh</string><string>-c</string><string>pgrep -x RustDesk &gt;/dev/null || open "$HOME/Applications/RustDesk.app"</string></array>
<key>StartInterval</key><integer>15</integer>
<key>RunAtLoad</key><true/>
</dict></plist>
```

加载：

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.rustdesk-watchdog.plist
```

实测手动杀掉 RustDesk 后，15 秒内自动拉起并恢复 21118 监听。

## 排查顺序

1. 先看被控端进程和监听：`pgrep -x RustDesk`、`lsof -nP -iTCP:21118 -sTCP:LISTEN`
2. 再看日志尾部：`~/Library/Logs/RustDesk/RustDesk_rCURRENT.log`
3. 连接后立刻断开：优先查编码（H265 硬编）和隐私模式实现键
4. 能看不能点：查辅助功能/输入监控权限
5. 快捷键不对：查 `keyboard_mode` 是否为 `legacy` 且已交换 Ctrl/Command
