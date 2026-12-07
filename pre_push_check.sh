#!/bin/bash
# pre_push_check.sh — 推送前敏感信息扫描 (v3)
# 扫描全部已跟踪文件（包括 Markdown 与 workflow），只报告文件与类型，不打印命中内容。
set -euo pipefail
cd "$(dirname "$0")"
FAIL=0; CHECKED=0
while IFS= read -r -d '' f; do
  [ -f "$f" ] || continue
  CHECKED=$((CHECKED + 1))
  # Public IPv4, excluding loopback/private/CGNAT/documentation ranges.
  if grep -IqP '\b((25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b' "$f" &&      grep -IoP '\b((25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b' "$f" |      grep -qvP '^(127\.|0\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.|192\.0\.2\.|198\.51\.100\.|203\.0\.113\.|255\.255\.255\.255$)'; then
    echo "⚠️  $f: 疑似公网 IPv4"; FAIL=1
  fi
  declare -A PATTERNS=(
    [private_key]='BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY'
    [github_token]='gh[pousr]_[A-Za-z0-9_]{20,}'
    [aws_key]='AKIA[0-9A-Z]{16}'
    [generic_api_key]='sk-[A-Za-z0-9_-]{32,}'
    [telegram_bot]='\b[0-9]{8,12}:[A-Za-z0-9_-]{30,}\b'
    [proxy_link]='(vmess|vless|trojan)://[^[:space:]<>]{20,}'
    [bearer]='Authorization:[[:space:]]*Bearer[[:space:]]+[A-Za-z0-9._-]{20,}'
  )
  for name in "${!PATTERNS[@]}"; do
    if grep -IqP "${PATTERNS[$name]}" "$f"; then
      # Documentation placeholders are not credentials.
      if [ "$name" = bearer ] && grep -IqP 'Bearer[[:space:]]+<[^>]+>' "$f"; then continue; fi
      echo "⚠️  $f: 疑似 $name"; FAIL=1
    fi
  done
  unset PATTERNS
done < <(git ls-files -z)
echo "扫描 $CHECKED 个已跟踪文件"
if [ "$FAIL" -eq 1 ]; then echo "❌ 发现敏感信息，推送已阻止。"; exit 1; fi
echo "✅ 检查通过，未发现敏感信息"
