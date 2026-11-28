#!/usr/bin/env sh
# Synthetic end-to-end demo:
#   plan -> letters -> arrival -> settle -> reverse a wrong arrival -> owed
#   shares -> re-report rejections -> make-good (supplement) -> settle again.
# Requires the service at $BASE (default http://127.0.0.1:8000) and curl.
# It assumes a fresh ledger (new container volume).  Reset with:
#   docker compose down -v && docker compose up --build
set -eu

BASE="${BASE:-http://127.0.0.1:8000}"

say() { printf '\n=== %s ===\n' "$1"; }
post() { curl -fsS -X POST "$BASE$1" -H 'Content-Type: application/json' -d "$2"; echo; }
put() { curl -fsS -X PUT "$BASE$1" -H 'Content-Type: application/json' -d "$2"; echo; }
patch() { curl -fsS -X PATCH "$BASE$1" -H 'Content-Type: application/json' -d "$2"; echo; }
get() { curl -fsS "$BASE$1"; echo; }
status_of() { curl -s -o /dev/null -w '%{http_code}' "$@"; }

say "1. 录入现券：600519，现券 0 股（本演示让到账券承担全部还券）"
put /api/book '{"symbol":"600519","on_hand_shares":0}'

say "2. 还券期限：01-05 需 300 股；01-20 需 100 股"
post /api/obligations '{"due_date":"2027-01-05","shares":300}'
post /api/obligations '{"due_date":"2027-01-20","shares":100}'

say "3. 借出批次：中信 300 股（01-03，费 400）、华泰 300 股（01-04，费 450）、国泰 200 股（01-15，费 100）"
post /api/batches '{"borrower":"中信证券","shares":300,"expected_arrival":"2027-01-03","recall_fee":400}'
post /api/batches '{"borrower":"华泰证券","shares":300,"expected_arrival":"2027-01-04","recall_fee":450}'
post /api/batches '{"borrower":"国泰君安","shares":200,"expected_arrival":"2027-01-15","recall_fee":100}'

say "4. 发函前试算：01-05 需 300 股且要扛住任一借券方整体落空，01-20 累计需 400 股，故需 1+2+3"
get /api/plan

say "5. 发出召回函（批次 1、2、3）"
post /api/recalls '{"batch_ids":[1,2,3]}'

say "6. 批次 1 整批到账 300 股，重复确认不会重复入账"
post /api/batches/1/arrive '{}'
post /api/batches/1/arrive '{}'

say "7. 结清第一笔还券 300 股（可用券刚好足额）"
post /api/obligations/1/settle '{}'

say "8. 托管行撤回误记的批次 1：凭批次号冲正，填新预计到账日 2027-01-09"
post /api/batches/1/reverse '{"new_expected_arrival":"2027-01-09"}'

say "9. 账面分列：可用 0 股、欠券 300 股；原召回函保留，已结清还券仍为 settled"
get /api/state

say "10. 冲正后的试算：以可用减欠券（-300）为起点，批次 1 按新预计日计入"
get /api/plan

say "11. 重报不得改期或再扣券：重复冲正、改期、旧到账接口均被拒绝"
printf '   再次冲正     -> HTTP '; status_of -X POST "$BASE/api/batches/1/reverse" \
  -H 'Content-Type: application/json' -d '{"new_expected_arrival":"2027-01-11"}'; echo
printf '   重报改期     -> HTTP '; status_of -X PATCH "$BASE/api/batches/1/expected-arrival" \
  -H 'Content-Type: application/json' -d '{"expected_arrival":"2027-01-12"}'; echo
printf '   旧到账接口   -> HTTP '; status_of -X POST "$BASE/api/batches/1/arrive"; echo
printf '   重复发函（幂等空操作） -> HTTP '; status_of -X POST "$BASE/api/recalls" \
  -H 'Content-Type: application/json' -d '{"batch_ids":[1]}'; echo

say "12. 欠券未清：第二笔还券不能结清"
printf '   结清第二笔   -> HTTP '; status_of -X POST "$BASE/api/obligations/2/settle"; echo

say "13. 后续到账先抵欠券：批次 2 到账 300 股，全部用于抵欠券，可用仍为 0"
post /api/batches/2/arrive '{}'
get /api/state

say "14. 托管行实际补到：凭批次号 1 和新回单号入账，每批一次"
post /api/batches/1/supplement '{"receipt_no":"CUST-2027-0001"}'

say "15. 欠券清零后试算：可用 300 股覆盖剩余 100 股需求，无需新增召回"
get /api/plan

say "16. 重复补到即使换回单号也不会二次入账"
printf '   再次补到     -> HTTP '; status_of -X POST "$BASE/api/batches/1/supplement" \
  -H 'Content-Type: application/json' -d '{"receipt_no":"CUST-2027-0002"}'; echo

say "17. 欠券清零且余券足额，结清第二笔还券 100 股"
post /api/obligations/2/settle '{}'

say "18. 最终账面与试算"
get /api/state
get /api/plan
