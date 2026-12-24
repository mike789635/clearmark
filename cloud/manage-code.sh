#!/usr/bin/env bash
# ClearMark 发码器（卖码工具）
# 依赖：Node.js + npm + wrangler（npm i -g wrangler），且已 wrangler login
#
# 用法：
#   bash manage-code.sh put    <码> <free|basic|premium> <天数,0=买断> <buyout|subscription>
#   bash manage-code.sh disable <码>
#   bash manage-code.sh get     <码>
#   bash manage-code.sh unbind  <码>
#
# 激活码规范：大写字母+数字，避开易混字符 0/O、1/I。
# 预置示例：SZH159635 (premium, 30天, subscription)

set -e
cd "$(dirname "$0")"

ACTION="${1:-}"
CODE="${2:-}"

# 激活码规范化：去空格、转大写
normalize_code() {
  echo "$1" | tr -d '[:space:]' | tr '[:lower:]' '[:upper:]'
}
CODE="$(normalize_code "$CODE")"

check_code() {
  if [ -z "$CODE" ]; then
    echo "[错误] 激活码不能为空"; exit 1
  fi
  # 校验字符集：只允许大写字母和数字
  if echo "$CODE" | grep -qE '[^A-Z0-9]'; then
    echo "[错误] 激活码只能包含大写字母和数字"; exit 1
  fi
}

# 从 wrangler.toml 读取 KV binding 名称
KV_BINDING="CM_KV"

case "$ACTION" in
  put)
    PLAN="${3:-basic}"
    DAYS="${4:-0}"
    OFFER="${5:-buyout}"
    check_code
    case "$PLAN" in free|basic|premium) ;; *) echo "[错误] 档位必须是 free/basic/premium"; exit 1;; esac
    case "$OFFER" in buyout|subscription) ;; *) echo "[错误] offer 必须是 buyout/subscription"; exit 1;; esac
    # 写码定义
    VALUE="{\"plan\":\"$PLAN\",\"duration_days\":$DAYS,\"offer\":\"$OFFER\",\"active\":true}"
    echo "写入码定义: $CODE -> $VALUE"
    echo "$VALUE" | npx wrangler kv key put "code:$CODE" --binding "$KV_BINDING" --remote
    # 新码若存在旧激活记录则清除，按新定义重新绑定
    echo "清除旧激活记录（如有）"
    npx wrangler kv key delete "act:$CODE" --binding "$KV_BINDING" --remote 2>/dev/null || true
    echo "✓ 码 $CODE 已写入并重置绑定"
    ;;
  disable)
    check_code
    RAW=$(npx wrangler kv key get "code:$CODE" --binding "$KV_BINDING" --remote 2>/dev/null || echo "")
    if [ -z "$RAW" ]; then echo "[错误] 码不存在: $CODE"; exit 1; fi
    # 把 active 置为 false（用 node 安全改 JSON，避免 sed 破坏结构）
    NEW=$(echo "$RAW" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{const o=JSON.parse(s);o.active=false;console.log(JSON.stringify(o))})')
    echo "$NEW" | npx wrangler kv key put "code:$CODE" --binding "$KV_BINDING" --remote
    echo "✓ 码 $CODE 已停用"
    ;;
  get)
    check_code
    echo "code:$CODE"
    npx wrangler kv key get "code:$CODE" --binding "$KV_BINDING" --remote
    echo "act:$CODE"
    npx wrangler kv key get "act:$CODE" --binding "$KV_BINDING" --remote 2>/dev/null || echo "(未激活)"
    ;;
  unbind)
    check_code
    npx wrangler kv key delete "act:$CODE" --binding "$KV_BINDING" --remote 2>/dev/null || true
    echo "✓ 码 $CODE 的机器绑定已清除，下次激活将绑定新设备（解绑冷却 30 天，请人工遵守）"
    ;;
  *)
    echo "ClearMark 发码器"
    echo "用法:"
    echo "  bash manage-code.sh put    <码> <free|basic|premium> <天数,0=买断> <buyout|subscription>"
    echo "  bash manage-code.sh disable <码>"
    echo "  bash manage-code.sh get     <码>"
    echo "  bash manage-code.sh unbind  <码>"
    echo "示例:"
    echo "  bash manage-code.sh put SZH159635 premium 30 subscription"
    exit 1
    ;;
esac
