# Hermes 主机备份：调研结论 + 落地方案

> 2026-11-26 调研（三路并行：官方文档 / 通用备份工具 / 多 agent 共用场景）
> 适用：小型 VPS，systemd --user 托管，S3 兼容对象存储
> 更新：2026-12-07（补充实际迁移与离线副本经验）

## 0. 一句话结论

**不要手写全盘 tar。** Hermes 官方内置 `hermes backup` / `hermes import`，实测 51 秒产 155MB zip，
排除 1.1GB 源码与缓存，恢复一条命令。PG 数据库单独 `pg_dump`。上传工具需先实测与目标 S3 后端的签名兼容性。

## 1. 官方原生命令（已实测，非传闻）

```bash
hermes backup -o <path>          # 全量 zip（config/skills/sessions/memories/cron/secrets）
hermes backup --quick            # 快速快照：仅 config, state.db, .env, auth, cron
hermes backup -k N               # 保留最近 N 份，自动删旧（默认 3，0 = 全留）
hermes import <zip>              # 恢复
hermes import --force            # 不确认直接覆盖
hermes import --keep-host        # 保留本机的 Portal 登录 / model-provider / tool-gateway 设置
```

**排除项（官方自动跳过，不用自己写 exclude）**：`hermes-agent/` 源码（**1.1GB**）、`cache/`、
下载的 tools/runtimes、build caches、checkpoints、旧 backups、浏览器 profile、`*.db-wal`/`*.db-shm`、
`gateway.pid`、`cron.pid`、`.backup.lock`。

**一次实测数字示例**：

| 项 | 大小 |
|---|---|
| skills | 66 MB |
| state.db | 180 MB |
| cron | 2.1 MB |
| memories | 84 KB |
| secrets | 88 KB |
| **zip 实产** | **155 MB / 51 秒** |
| 被排除的 hermes-agent | 1.1 GB |
| 被排除的 cache | 47 MB |

⚠️ `~/.pg0/`（Hindsight 的 PostgreSQL）**在 Hermes home 之外，`hermes backup` 不包含**，必须单独 `pg_dump`。

## 2. 工具选型（为什么不用 restic）

三路调研都指向 restic 是通用场景首选：原生 S3、AES-256、块级去重、单二进制。
**但本场景不选它的理由**：

- `hermes backup` 已经把「哪些该备、哪些排除」做完了，再套 restic 等于重复造轮子
- restic `prune` 在 1.9GB 内存上**有 OOM 记录**（[restic forum #6902](https://forum.restic.net/t/restic-prune-runtime-out-of-memory/6902)、[GitHub #3844](https://github.com/restic/restic/issues/3844)），需 `GOMAXPROCS=1` 压低并发
- restic 仓库密码丢失 = 数据永久丢失，又多一把需要离线保管的密钥
- 只有 155MB，全量每周一次不会撑爆 10GB

**若未来体积涨到 1GB+ 再考虑 restic**，届时用 `--keep-daily 7 --keep-weekly 4 --keep-monthly 3 --prune`。

## 3. Garage 后端的三个必踩坑

1. **path-style 强制开**：`force_path_style=true` / aws cli 直接给 `--endpoint-url` 即可（默认 path style）
2. **region 必填**：写后端要求的 region，写错会报 `AuthorizationHeaderMalformed ... unexpected scope`
3. **rclone 签名不兼容**：某些 rclone 配置对着 Garage 会回
   `403 AccessDenied: Forbidden: Invalid signature`（2026-11-26 再次复现，ListBuckets 与 ListObjects 都挂）。
   **aws cli 同一凭证与 endpoint 实测成功**。所以：
   > 技能里曾写「rclone 已恢复可用」——**该结论不成立，以本文为准：用 aws cli。**

## 4. 关键坑点清单

| 坑 | 后果 | 对策 |
|---|---|---|
| `cp -r ~/.pg0/` 当备份 | 数据目录正在写，拷出来不一致 | 必须 `pg_dump` |
| `tar` 正在写的文件 | GNU tar 返回 **exit 1**，归档含截断数据 | 走 `hermes backup`；`set -e` 会把 exit 1 当崩溃，要区分 0/1/2 |
| `pg_dump -Fc -j N` 并行 | 小机器内存吃紧 | 本场景用 `pg_dump \| gzip` 串行即可 |
| 只 `gzip -t` 就报成功 | 只验 CRC，不验语义 | 加 `pg_restore --list` / 实跑 `SELECT count(*)` |
| restic forget 不带 `--prune` | 只删引用不回收空间 | （若启用 restic）必带 |
| docker 容器运行中 tar volume | 数据损坏 | `docker stop` → tar → `start`，或用应用级导出 |

## 5. 落地方案（最终）

```
hermes backup -o ~/backups/host/hermes-YYYYMMDD.zip -k 2   # 155MB，每周
pg_dump | gzip -6 > ~/backups/hindsight/dump-YYYYMMDD.sql.gz # 45MB，每周
     ↓ aws cli s3 cp（先实测兼容性）
s3://<your-bucket>/host/YYYYMMDD/
```

- **本地保留 2 份**，对象存储每周一份，并按配额定期清理
- 备份时机：凌晨低负载窗口，不必停服务（`hermes backup` 用流式 zip，`pg_dump` 用 MVCC 快照不锁表）
- 恢复演练：每季度在 `/tmp` 解一次 zip + `pg_restore --list` 验可读，**没演练过的备份只是希望**

## 6. 敏感性分级（secrets 怎么处理）

| 数据 | 级别 | 处置 |
|---|---|---|
| `secrets/`（API key、token） | 🔴 极高 | 官方 backup **会包含**（88KB）。接受现状的前提是：桶私有 + 不公开 endpoint + key 可随时轮换 |
| PG 数据（记忆库） | 🟡 高 | 逻辑 dump + 压缩即可 |
| config / skills / memories / cron / scripts | 🟢 低-中 | 直接进 zip |

> 业界更严的做法是 SOPS+age 把 secrets 单独加密、解密密钥离线保管。
> 若选择不额外加密，必须接受：**任何拿到对象存储凭证的人都可能拿到备份内的第三方服务凭证**，密钥轮换是重要止损手段。

## 7. 社区参考项目

- `NousResearch/hermes-agent` PR #59596（`hermes-backup` skill，rclone 加密备份 40+ 后端，含 SHA256 manifest）—— 维护者已指出主线有原生 `hermes backup`，该 skill 只作补充
- PR #153715（restic 双目标 + SQLite shadow copy 防撕裂）—— 状态 withdrawn
- Issue #117005（提议 `hermes backup verify` 在隔离 HOME 做真实恢复验证）—— 未合入
- `sjespersen/homelab-agent`、`CodingCogs-OSS/pg-backup-s3`、`valpiks/backupctl` —— 通用参考

## 8. 恢复 runbook（大纲）

1. 新机装同版本 Hermes + PostgreSQL
2. `hermes import <zip>`（若只想换 agent 保留宿主设置，加 `--keep-host`）
3. `gunzip < dump.sql.gz | psql` 恢复 Hindsight
4. `systemctl --user daemon-reload`，按 PG → gateway → 其它顺序启动
5. 验证：`SELECT count(*) FROM memory_units` 对得上、微信/TG 能回话、cron 能触发
6. 记录耗时与偏差，更新本文

## 9. 来源

- 官方文档 <https://hermes-agent.nousresearch.com/docs/reference/faq>、`/reference/profile-commands`
- 本地 `hermes backup --help`、`hermes import --help`（2026-11-26 实测）
- Garage 官方 CLI 文档 <https://garagehq.deuxfleurs.fr/documentation/connect/cli/>
- PostgreSQL 官方备份章节 <https://www.postgresql.org/docs/current/backup.html>
- restic prune 内存问题 <https://forum.restic.net/t/restic-prune-runtime-out-of-memory/6902>
## 10. 2026-12-07 实际迁移补充

一次真实主机迁移验证了以下顺序：

1. 先做应用级备份与数据库逻辑 dump，并记录校验和；不要只复制运行中的数据目录。
2. 新机先恢复数据库与配置，再启动 gateway；旧机数据保留一段回滚期，不要迁移成功后立刻删除。
3. 域名/Tunnel 切换后分别验证 API、消息通道、定时任务与备份任务，不能只看进程存活。
4. 另留一份离线/异地副本；对象存储、源机与新机不能算三份独立备份。
5. 备份包可能含配置与凭证，公开仓库只放方法，不放包、清单中的个人路径、桶名或账号标识。
6. 临时迁移密钥与中间包在验证后清理；长期备份密钥单独保管并可轮换。
