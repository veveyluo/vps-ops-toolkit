#!/usr/bin/env python3
"""Hindsight 记忆库体积监控（只读，不扫描、不算向量）。

每次运行记录一行到 HIN_LOG（默认 ./hin_size_monitor.log）：
  时间 | memory_units 行数 | memory_units 体积 | 库总体积 | 磁盘剩余

超阈值时可经 Telegram Bot 推送（需配置环境变量）：
  - 库总体积 > HIN_MAX_DB_MB（默认 1024 MB）
  - 近 7 天日均写入 > HIN_MAX_7D_AVG（默认 1500）
  - 跨 session 重复占比 > HIN_MAX_XDUP_PCT（默认 5%）

设计纪律：只查 pg_class / pg_stat 元数据 + count(*)，不碰向量、不做两两比较。
"""
import os
import subprocess
import sys
from datetime import datetime

PSQL = os.environ.get("PSQL_BIN", "psql")
ENV = {**os.environ, "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
LOG = os.environ.get("HIN_LOG", "hin_size_monitor.log")

MAX_DB_MB = int(os.environ.get("HIN_MAX_DB_MB", "1024"))
MAX_7D_AVG = int(os.environ.get("HIN_MAX_7D_AVG", "1500"))
CROSS_DUP_PCT = float(os.environ.get("HIN_MAX_XDUP_PCT", "5"))


def cross_session_dup():
    """跨 session 重复：同一去噪文本出现在 >=2 个不同 session_id 里。

    只做一次 GROUP BY + LIMIT 采样，不读向量、不做两两比较。
    用 md5(左 120 字去数字) 做键，规避 UUID/端口差异。
    """
    try:
        r = q(
            "WITH k AS ("
            "  SELECT regexp_replace(left(text,120), '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9]+', '', 'g') AS h,"
            "         metadata->>'session_id' AS sid, id"
            "  FROM memory_units WHERE created_at > now() - interval '7 days'"
            "), g AS ("
            "  SELECT h, count(DISTINCT sid) ns, count(*) n FROM k GROUP BY h HAVING count(DISTINCT sid) > 1"
            ") SELECT coalesce(sum(n),0) || '|' || count(*) FROM g"
        )[0].split("|")
        dup_rows, dup_groups = int(r[0]), int(r[1])
        total7 = int(q("SELECT count(*) FROM memory_units WHERE created_at > now() - interval '7 days'")[0])
        pct = round(dup_rows * 100.0 / total7, 2) if total7 else 0.0
        return dup_rows, dup_groups, pct
    except Exception as e:
        print(f"  (跨 session 重复检查跳过: {e})")
        return 0, 0, 0.0


def q(sql):
    r = subprocess.run([PSQL, "-h", os.environ.get("PGHOST", "127.0.0.1"), "-U", os.environ.get("PGUSER", "hindsight"), "-d", os.environ.get("PGDATABASE", "hindsight"),
                        "-At", "-F", "|", "-c", sql],
                       capture_output=True, text=True, env=ENV, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip())
    return [l for l in r.stdout.strip().split("\n") if l]


def notify(text):
    """经 Notify Bot 推送；失败不抛，只打日志。"""
    token = os.environ.get("NOTIFY_TG_TOKEN", "")
    chat = os.environ.get("NOTIFY_TG_CHAT_ID", "")
    if not token or not chat:
        print("  (未配置 NOTIFY_TG_TOKEN/NOTIFY_TG_CHAT_ID，跳过推送)")
        return
    subprocess.run(["curl", "-s", "-m", "20",
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    "-d", f"chat_id={chat}", "--data-urlencode", f"text={text}"],
                   capture_output=True, timeout=30)


def main():
    rows, db_bytes, mu_bytes = q(
        "SELECT (SELECT count(*) FROM memory_units) || '|' || "
        "pg_database_size(current_database()) || '|' || pg_total_relation_size('memory_units')"
    )[0].split("|")
    rows = int(rows)
    db_mb = round(int(db_bytes) / 1048576)
    mu_mb = round(int(mu_bytes) / 1048576)

    # 近 7 天日均写入（走 created_at 索引，count 很快）
    d7 = int(q(
        "SELECT count(*) FROM memory_units WHERE created_at > now() - interval '7 days'"
    )[0])
    avg7 = round(d7 / 7)

    df = subprocess.run(["df", "-h", "/"], capture_output=True, text=True, timeout=10)
    free = df.stdout.strip().split("\n")[-1].split()[3] if df.returncode == 0 else "?"

    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    dup_rows, dup_groups, dup_pct = cross_session_dup()
    line = (f"{ts} | units={rows} | mu={mu_mb}MB | db={db_mb}MB | avg7d={avg7} | "
            f"xdup={dup_rows}({dup_pct}%,{dup_groups}组) | disk_free={free}")
    print(line)
    log_dir = os.path.dirname(os.path.abspath(LOG))
    os.makedirs(log_dir, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")

    alerts = []
    if db_mb > MAX_DB_MB:
        alerts.append(f"库体积 {db_mb}MB 超过上限 {MAX_DB_MB}MB")
    if avg7 > MAX_7D_AVG:
        alerts.append(f"近7天日均 {avg7} 条 超过上限 {MAX_7D_AVG} 条")
    if dup_pct > CROSS_DUP_PCT:
        alerts.append(f"跨session重复 {dup_rows} 条({dup_pct}%)超过 {CROSS_DUP_PCT}%，共 {dup_groups} 组")
    if alerts:
        msg = "⚠️ Hindsight 记忆库超阈值\n" + "\n".join(f"· {a}" for a in alerts) + f"\n· 当前 {rows} 条 / 磁盘剩余 {free}"
        print("ALERT: " + msg.replace("\n", " / "))
        notify(msg)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"监控失败: {e}", file=sys.stderr)
        sys.exit(1)