# VPS Ops Toolkit

通用 VPS 运维工具集：SOCKS5 代理隧道、基础设施健康检查、搜索 API 封装、Komari 容器探针、Hindsight 体积监控与运维笔记。

所有凭据通过环境变量或 `.env` 文件加载，**无任何硬编码**。

## 快速开始

```bash
# 1. 复制配置模板
cp .env.example .env

# 2. 编辑 .env，填入你的 VPS 连接信息
vim .env

# 3. 检查依赖
bash run.sh deps

# 4. 跑所有健康检查
bash run.sh check
```

### 环境变量

| 变量 | 说明 | 必填 |
|---|---|:---:|
| `VPS_HOST` | VPS 公网 IP 或域名 | ✅ |
| `VPS_SOCKS_PORT` | SOCKS5 代理端口 | ✅ |
| `VPS_SOCKS_USER` | SOCKS5 用户名 | ✅ |
| `VPS_SOCKS_PASS` | SOCKS5 密码 | ✅ |
| `VPS_SSH_PORT` | SSH 端口 | 默认 22 |
| `VPS_SSH_USER` | SSH 用户名 | 默认 root |
| `VPS_SSH_KEY` | SSH 私钥路径 | 默认 ~/.ssh/id_ed25519 |
| `SEARCH_API_KEY` | 搜索 API 密钥 | 可选 |
| `SEARCH_API_URL` | 搜索 API 地址 | 可选 |

## 命令一览

统一入口 `run.sh`，自动加载 `.env`：

| 命令 | 用途 |
|---|---|
| `bash run.sh check` | 跑所有检查（SOCKS5 + VPS 系统状态） |
| `bash run.sh check socks5` | 只检查 SOCKS5 代理 |
| `bash run.sh check vps` | 只检查 VPS 系统状态 |
| `bash run.sh check service <name>` | 检查指定 systemd 服务 |
| `bash run.sh tunnel [host] [port] [listen]` | 启动本地 SOCKS5 隧道 |
| `bash run.sh search <query>` | 搜索（走 SOCKS5 代理） |
| `bash run.sh deps` | 检查依赖（curl/python3/ssh） |
| `bash run.sh help` | 显示帮助 |

### 示例

```bash
# 全部健康检查
bash run.sh check

# 检查 sing-box 服务
bash run.sh check service sing-box

# 启动隧道：本地 8443 → 目标 example.com:443
bash run.sh tunnel example.com 443 8443

# 搜索
bash run.sh search "QwenPaw latest version"

# 直接用脚本（不经过 run.sh）
bash scripts/check_socks5.sh
python3 scripts/socks5_tunnel.py example.com 443 8443
```

## 推送安全

`.gitignore` 已配置，以下文件不会被提交：
- `.env`（真实凭据）
- `.secrets/` 目录
- SSH 密钥文件（`*.pem`、`id_ed25519` 等）

推送前运行 `bash pre_push_check.sh` 扫描敏感信息（IP/密钥/token），发现即拒绝。
GitHub Actions CI 会在每次 push 时自动跑语法检查 + 敏感信息扫描。

## 文件结构

```
├── run.sh                         # 统一入口
├── pre_push_check.sh              # 推送前敏感信息扫描
├── scripts/                       # 通用检查与 SOCKS5 工具
│   ├── check_socks5.sh
│   ├── check_vps.sh
│   ├── check_service.sh
│   ├── search_wrapper.sh
│   ├── socks5_tunnel.py
│   └── ssh_proxy.py
├── komari/container_probe.py      # Komari 容器/宿主机探针
├── hindsight/size_monitor.py      # Hindsight/PostgreSQL 体积监控
├── hermes/backup-notes.md         # Hermes 备份笔记
├── openclaw/deployment-guide.md   # OpenClaw 部署运维手册
├── openwebui/provider-ipv6-relay-fix.md
├── docs/
│   ├── dedirock-10usd-vps-ops.md  # 低价 VPS 运维笔记
│   ├── gcp-e2-micro-free-tier.md  # GCP e2-micro 免费层指南
│   └── rustdesk-hackintosh-tailscale.md  # RustDesk 黑苹果直连运维
├── .env.example
├── .github/workflows/             # CI 与 gitleaks
├── LICENSE
└── README.md
```


## Komari 容器探针

`komari/container_probe.py` 适用于 cgroup/`statvfs` 会暴露宿主机数值的容器/proot 环境。必填 `KOMARI_WS_BASE`、`KOMARI_TOKEN`；可选 `KOMARI_HOST_TOKEN`、`KOMARI_PING_TARGETS`、`CONTAINER_MEM_MB`、`CONTAINER_DISK_MB`、`CONTAINER_CORES`；配额变量只在 cgroup/statvfs 暴露宿主机数值时填写。

## Hindsight 体积监控

`hindsight/size_monitor.py` 只读查询 PostgreSQL 元数据。数据库连接走 `PGHOST`/`PGUSER`/`PGDATABASE`/`PGPASSWORD`，日志路径走 `HIN_LOG`；Telegram 告警可选配置 `NOTIFY_TG_TOKEN` 与 `NOTIFY_TG_CHAT_ID`；阈值可用 `HIN_MAX_DB_MB`、`HIN_MAX_7D_AVG`、`HIN_MAX_XDUP_PCT` 调整。

## 运维笔记

- [US$10.88/年 VPS 能跑多少服务](docs/dedirock-10usd-vps-ops.md)：DediRock 1C/2GB/30GB 的实际服务分工、资源预算与迁移经验。
- [GCP e2-micro 免费层指南](docs/gcp-e2-micro-free-tier.md)：区域、标准盘、外部 IPv4 与流量计费坑。
- [RustDesk 控制黑苹果](docs/rustdesk-hackintosh-tailscale.md)：Tailscale 直连、VP8 编码、键盘映射、隐私模式与崩溃自愈。
- [Hermes 备份笔记](hermes/backup-notes.md)：原生备份、数据库 dump、对象存储与恢复演练。
- [OpenClaw 部署运维手册](openclaw/deployment-guide.md)：低配部署历史踩坑与 2026-12 更新。
- [OpenWebUI IPv6 中继修复](openwebui/provider-ipv6-relay-fix.md)：Docker 无 IPv6 出口时的受限 relay 方案。

## 许可证

MIT
