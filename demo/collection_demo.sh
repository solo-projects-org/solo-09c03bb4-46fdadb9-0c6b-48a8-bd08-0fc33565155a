#!/usr/bin/env bash
# 收齐日 + 三类人夜(已定单城 / 已定多城 / 待定) 端到端试跑脚本。
#
# 用法:
#   1) docker compose up -d --build        # 或本地 uvicorn (见 README)
#   2) ./demo/collection_demo.sh
#   可用 BASE_URL 环境变量覆盖地址。
#
# 建议在【干净库】上运行(与 demo/demo.sh 相同约定):
#   docker compose down -v && docker compose up -d --build
# 脚本开头会显示当前收齐日; 若已有收齐日(重复运行), 登记更早日期会得到 409,
# 属预期的单调保护; 清空命名卷后重跑即可看到完整流程。
set -u

BASE_URL="${BASE_URL:-http://localhost:8000}"
HERE="$(cd "$(dirname "$0")" && pwd)"

if ! command -v curl >/dev/null; then echo "需要 curl"; exit 1; fi
if ! command -v jq >/dev/null; then echo "需要 jq (apt install jq)"; exit 1; fi

banner() { printf '\n========== %s ==========\n' "$1"; }

post() { # $1=path  $2=json file
  curl -sS -X POST "$BASE_URL$1" -H 'Content-Type: application/json' \
    --data-binary "@$2" -w '\n[HTTP %{http_code}]\n'
}
post_body() { # $1=path  $2=raw json body
  curl -sS -X POST "$BASE_URL$1" -H 'Content-Type: application/json' \
    --data-binary "$2" -w '\n[HTTP %{http_code}]\n'
}
get() { curl -sS "$BASE_URL$1" | jq .; }
get_encoded() { # $1=path  其余参数形如 key=value
  local path="$1"; shift
  local args=()
  for kv in "$@"; do args+=(--data-urlencode "$kv"); done
  curl -sS -G "$BASE_URL$path" "${args[@]}" | jq .
}
register() { # $1=YYYY-MM-DD
  post_body /collection/cutoff "{\"cutoff_date\":\"$1\"}"
}
coll_march() { get_encoded /stats/collection-monthly year=2026 month=3; }

# --------------------------------------------------------------------------- #
banner "0. 健康检查与当前收齐日(干净库应为 cutoff_date=null)"
curl -sS "$BASE_URL/health" -w '\n[HTTP %{http_code}]\n'
get /collection/cutoff

# --------------------------------------------------------------------------- #
banner "1. 先报送 4 张住宿单(此时尚未登记收齐日, 写入不触发回退)"
banner "1.1 COL-2026-C1 北京 03-01..03-05 (4 夜, 较早结束的单城程)"
post /orders "$HERE/coll_01_single_early.json"
banner "1.2 COL-2026-C2 北京2夜+天津3夜, 03-04 首尾相接 (多城程)"
post /orders "$HERE/coll_02_multi_touch.json"
banner "1.3 COL-2026-C3 天津 03-05..03-12 (7 夜, 末端越过 03-10)"
post /orders "$HERE/coll_03_pending_tianjin.json"
banner "1.4 COL-2026-C4 上海长住 2026-01-01..2027-01-01 (区间计算, 不逐日展开)"
post /orders "$HERE/coll_04_long_shanghai.json"

# --------------------------------------------------------------------------- #
banner "2. 统计员登记全域收齐日 = 2026-03-10 (含当天)"
register 2026-03-10
banner "2.1 收齐日状态 (version=1, action=registered)"
get /collection/cutoff

# --------------------------------------------------------------------------- #
banner "3. 2026-03 收齐口径三类人夜 (C=03-10, 只认夜日期<=03-10)"
cat <<'EXPECT'
预期:
  北京: 已定单城 4 (P-COL-A) + 已定多城 2 (P-COL-B 北京段)
  天津: 已定多城 3 (P-COL-B) + 待定 6 (P-COL-C 的 03-05..03-10)
  上海: 待定 10 (长住 3 月 01..10)
EXPECT
coll_march

banner "3.1 2026-01 收齐月报 (上海长住 1 月 31 夜, 全部待定)"
get_encoded /stats/collection-monthly year=2026 month=1

# --------------------------------------------------------------------------- #
banner "4. 继续确认收齐日到 2026-03-15 (向后扩展, version=2)"
register 2026-03-15
cat <<'EXPECT'
预期变化:
  P-COL-C 天津程在 03-12 已结束(最后一夜 03-11), 不再连到收齐日
  -> 天津 已定单城 7, 待定 0
  上海 3 月收齐夜变为 15 (03-01..03-15), 仍待定
EXPECT
coll_march

# --------------------------------------------------------------------------- #
banner "5. 更正 COL-2026-C3: 增加北京 03-12..03-15 并与天津首尾相接"
cat <<'EXPECT'
注意响应里的 cutoff_change: 更正改变了已收齐范围内的过夜记录,
最早变动夜 = 新增北京段首夜 2026-03-12, 收齐日自动退到前一天 2026-03-11,
与更正同事务生效(住宿单 version 升至 2)。
EXPECT
post /orders/correct "$HERE/coll_05_correct_multi.json"

banner "5.1 回退后收齐日 (应为 2026-03-11, version=3)"
get /collection/cutoff
banner "5.2 回退后 2026-03 三类人夜"
cat <<'EXPECT'
预期: P-COL-C 的北京段(03-12 起)超出新收齐日被裁掉, 北京该单不再贡献;
      北京仍有 C1 已定单城 4 与 C2 已定多城 2;
      P-COL-C 只剩天津 7 夜且抵收齐边界 -> 天津 待定 7 (另有 C2 天津已定多城 3)。
EXPECT
coll_march

banner "5.3 收齐日审计历史 (最新在前, 应见 retreated 记录)"
get /collection/cutoff/history

# --------------------------------------------------------------------------- #
banner "6. 统计员复核后重新确认收齐日 = 2026-03-15"
register 2026-03-15
cat <<'EXPECT'
预期: P-COL-C 天津+北京首尾相接成一个两城程 -> 已定多城
      天津 7、北京 3 均计入 confirmed_multi_nights。
EXPECT
coll_march

# --------------------------------------------------------------------------- #
banner "7. 新增 COL-2026-C5: 北京 03-14..03-16 (夜 14、15 在收齐范围内)"
cat <<'EXPECT'
预期 cutoff_change: 最早变动夜 2026-03-14 -> 收齐日退到 2026-03-13。
EXPECT
post /orders "$HERE/coll_06_new_pending.json"

banner "7.1 退到 03-13 后的 2026-03 三类人夜"
cat <<'EXPECT'
预期: COL-2026-C5 从 03-14 起, 全部落在新收齐日之后 -> 不计入;
      P-COL-C 北京段只保留 03-12、03-13 两夜(仍与天津合成多城程);
      上海 3 月待定 13 夜。
EXPECT
coll_march

# --------------------------------------------------------------------------- #
banner "8. 再次确认收齐日 = 2026-03-15, 查看最终三类人夜"
register 2026-03-15
cat <<'EXPECT'
最终 2026-03 预期(三类齐全):
  北京: 已定单城 4  (P-COL-A)
        已定多城 3  (P-COL-C 北京段 03-12..03-15)
        待定     2  (P-COL-E COL-C5 的 03-14、03-15, 单城程抵收齐日)
  天津: 已定多城 10 (P-COL-B 3 + P-COL-C 7)
  上海: 待定     15 (长住 3 月 01..15)
EXPECT
coll_march

banner "8.1 收齐日与完整审计历史"
get /collection/cutoff
get /collection/cutoff/history

banner "演示完成。可访问 $BASE_URL/docs 查看交互式 API 文档(标签含 collection / stats)。"
