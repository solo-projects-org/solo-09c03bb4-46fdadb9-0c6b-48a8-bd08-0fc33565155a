#!/usr/bin/env bash
# 文旅住宿人夜数供数 API 演示脚本。
#
# 用法:
#   1) docker compose up -d --build      # 先启动服务
#   2) ./demo/demo.sh                    # 本脚本默认访问 http://localhost:8000
#   可用 BASE_URL 环境变量覆盖地址。
set -u

BASE_URL="${BASE_URL:-http://localhost:8000}"
HERE="$(cd "$(dirname "$0")" && pwd)"

if ! command -v curl >/dev/null; then
  echo "需要 curl"; exit 1
fi
if ! command -v jq >/dev/null; then
  echo "需要 jq (apt install jq)"; exit 1
fi

post() { # $1=path  $2=json file
  curl -sS -X POST "$BASE_URL$1" -H 'Content-Type: application/json' \
    --data-binary "@$2" -w '\n[HTTP %{http_code}]\n'
}
post_body() { # $1=path  $2=raw json body
  curl -sS -X POST "$BASE_URL$1" -H 'Content-Type: application/json' \
    --data-binary "$2" -w '\n[HTTP %{http_code}]\n'
}
get() { curl -sS "$BASE_URL$1" | jq .; }
# 含中文等非 ASCII 查询参数时用 --data-urlencode 自动编码
get_encoded() { # $1=path  其余参数形如 key=value
  local path="$1"; shift
  local args=()
  for kv in "$@"; do args+=(--data-urlencode "$kv"); done
  curl -sS -G "$BASE_URL$path" "${args[@]}" | jq .
}

banner() { printf '\n========== %s ==========\n' "$1"; }

# --------------------------------------------------------------------------- #
banner "0. 健康检查"
curl -sS "$BASE_URL/health" -w '\n[HTTP %{http_code}]\n'

# 可重入: 先尝试撤回演示单号(不存在/已撤回均忽略)
for n in ORD-2026-001 ORD-2026-002 ORD-2026-003 ORD-2026-004 ORD-2026-005; do
  curl -sS -X POST "$BASE_URL/orders/withdraw" -H 'Content-Type: application/json' \
    --data-binary "{\"order_no\":\"$n\"}" >/dev/null
done

# --------------------------------------------------------------------------- #
banner "1. 成批新增 ORD-001: 一张单号 3 条住宿, 含两名旅客"
# T-A1B2 北京 03-01..03-05 (4 夜, 单城程)
# T-C3D4 北京 03-02..03-04 + 天津 03-04..03-07 (首尾相接 -> 多城程)
post /orders "$HERE/01_submit_batch.json"

banner "1.1 旅客 T-C3D4 的旅程 (应为 1 个 multi 多城程, 北京2夜+天津3夜)"
get /passengers/T-C3D4/trips

# --------------------------------------------------------------------------- #
banner "2. 多城同报冲突: 北京单 03-01..03-10 + 天津单 03-05..03-12"
post /orders "$HERE/02_submit_beijing.json"
post /orders "$HERE/03_submit_conflict.json"
# 03-05..03-10 五夜被两个城市同时申报 -> 冲突夜全部不计,
# 旅程在冲突空档处断开为两个单城程: 北京 03-01..03-05(4夜), 天津 03-10..03-12(2夜)
banner "2.1 旅客 T-E5F6 的旅程 (应为 2 个 single, 冲突 5 夜消失)"
get /passengers/T-E5F6/trips

# --------------------------------------------------------------------------- #
banner "3. 跨月住宿: 01-30..02-02, 各夜归实际过夜月份"
post /orders "$HERE/04_submit_cross_month.json"
banner "3.1 2026-01 月报 (T-A1B2 北京 2 夜)"
get "/stats/monthly?year=2026&month=1"
banner "3.2 2026-02 月报 (T-A1B2 北京 1 夜)"
get "/stats/monthly?year=2026&month=2"

# --------------------------------------------------------------------------- #
banner "4. 长住不逐日展开: 上海 2026-01-01..2027-01-01 共 365 夜"
post /orders "$HERE/05_submit_long_stay.json"
banner "4.1 2026-01 月报 (上海 31 夜, 住宿单仍只有 1 条)"
get_encoded /stats/monthly year=2026 month=1 city=上海

# --------------------------------------------------------------------------- #
banner "5. 2026-03 全量月报 (只读预聚合表, 不回读住宿单)"
get "/stats/monthly?year=2026&month=3"

# --------------------------------------------------------------------------- #
banner "6. 更正 ORD-002: 北京 03-01..03-10 改为 03-12..03-15"
# 冲突解除: T-E5F6 变为 天津 03-05..03-12 与 北京 03-12..03-15 在 03-12 首尾相接,
# 合并为一个多城程(原两个单城程消失); 原 3 月各城市归类随之更新。
post /orders/correct "$HERE/06_correct_order_002.json"
banner "6.1 更正后 T-E5F6 的旅程 (应为 1 个 multi: 天津7夜 + 北京3夜)"
get /passengers/T-E5F6/trips
banner "6.2 更正后 2026-03 月报 (天津7夜/北京3夜均归 multi_city)"
get "/stats/monthly?year=2026&month=3"
banner "6.3 订单版本号 (version 应升到 2)"
get /orders/ORD-2026-002

# --------------------------------------------------------------------------- #
banner "7. 撤回 ORD-004: 跨月住宿的 3 夜从 1 月/2 月统计移除"
post_body /orders/withdraw '{"order_no":"ORD-2026-004"}'
banner "7.1 撤回后 2026-02 月报 (T-A1B2 的 1 夜消失, 上海长住不受影响)"
get "/stats/monthly?year=2026&month=2"

# --------------------------------------------------------------------------- #
banner "8. 错误与并发安全演示"
banner "8.1 重复单号 (期望 409, 不产生重复统计)"
post /orders "$HERE/02_submit_beijing.json"
banner "8.2 更正不存在的单号 (期望 404)"
post_body /orders/correct '{"order_no":"NO-SUCH","entries":[{"passenger_code":"X","city":"北京","check_in":"2026-03-01","check_out":"2026-03-02"}]}'
banner "8.3 离店不晚于入住 (期望 422 校验错误)"
post_body /orders '{"order_no":"BAD-DATE","entries":[{"passenger_code":"X","city":"北京","check_in":"2026-03-05","check_out":"2026-03-01"}]}'
banner "8.4 重复撤回 (期望 409)"
post_body /orders/withdraw '{"order_no":"ORD-2026-004"}'

banner "演示完成。可访问 $BASE_URL/docs 查看交互式 API 文档。"
