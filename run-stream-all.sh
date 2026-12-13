#!/bin/zsh
# lilyco 后台全量转存：两频道 -> 酷夸（零落盘内存流）
# 幂等游标保证可反复续跑；每频道循环重跑直到游标不再增长（=全部完成）。
set -u

cd /home/lilyco/work/tgmirror-lilyco || exit 1

# Non-interactive (systemd) runs get a minimal environment: be explicit.
export HOME=/home/lilyco
export PATH=/usr/local/bin:/usr/bin:/bin:/home/lilyco/.local/bin
export UV_CACHE_DIR=/home/lilyco/.cache/uv
export TGMIRROR_API_ID_FILE=/home/lilyco/.config/tgmirror/api_id
export TGMIRROR_API_HASH_FILE=/home/lilyco/.config/tgmirror/api_hash

set -a
. /home/lilyco/.config/kuake/.env 2>/dev/null
set +a

UV=/usr/bin/uv
LOG=.stream-runner.log
CURSOR="$HOME/.local/share/tgmirror/stream_cursor.jsonl"

count_cursor() { wc -l < "$CURSOR" 2>/dev/null | tr -d ' '; }

log() { echo "[$(date -Is)] $*" >> "$LOG"; }

# run_channel <name> <dest> <delay> <max_wait> <logfile>
# Loops the stream command. The per-channel watermark guarantees each round
# starts below the previous one, so "watermark stopped moving" is the real
# completion signal (a round can walk many link-only messages and upload none).
# A long run-timeout keeps rounds long so restart overhead stays negligible.
run_channel() {
  local name="$1" dest="$2" delay="$3" maxwait="$4" logfile="$5"
  local round=0
  # A round that made no progress is not proof of completion: a network hiccup or
  # an idle timeout looks identical. Only the oldest message (watermark 0, or 1 —
  # Telegram ids start at 1) is. Two consecutive stalls are treated as a real
  # stop so a poison message cannot spin forever, and the reason is logged.
  local stalls=0
  local wmfile="$HOME/.local/share/tgmirror/stream_watermark_$name.json"
  wm() { /usr/bin/python3 -c "import json;print(json.load(open('$wmfile'))['offset_id'])" 2>/dev/null || echo 0; }
  while (( round < 1000 )); do
    round=$((round + 1))
    local wbefore; wbefore=$(wm)
    local cbefore; cbefore=$(count_cursor)
    log "$name round $round start (cursor=$cbefore watermark=$wbefore)"
    "$UV" run tgmirror lilyco stream "$name" \
      --dest "$dest" --limit 0 --delay "$delay" --max-wait "$maxwait" \
      --idle-timeout 120 --run-timeout 21600 --delay 0 --mem-budget 3072 \
      >> "$logfile" 2>&1
    local rc=$?
    local wafter; wafter=$(wm)
    local cafter; cafter=$(count_cursor)
    log "$name round $round end rc=$rc (cursor $cbefore->$cafter watermark $wbefore->$wafter)"
    if (( wafter <= 1 )); then
      log "$name: watermark reached the oldest message ($wafter) — complete"
      break
    fi
    if (( wafter >= wbefore && wbefore > 0 )); then
      stalls=$((stalls + 1))
      log "$name: no progress this round (stall $stalls/2)"
      if (( stalls >= 2 )); then
        log "$name: STOPPED at watermark $wafter after 2 stalled rounds — see $logfile"
        return 3
      fi
    else
      stalls=0
      log "$name: progress made, looping again"
    fi
    sleep 5
  done
  return 0
}

log "===== START ====="

# A stalled channel returns 3 rather than claiming success, so the whole list is
# walked again: a stall in zyzzz6 must not mean lps999 is finished and zyzzz6 is
# abandoned. Two full passes make no progress → give up loudly (the watermark and
# cursor are on disk, so a later start resumes exactly there).
typeset -A done_ch
for pass in 1 2 3; do
  log "----- pass $pass -----"
  remaining=0

  if [[ -z "${done_ch[zyzzz6]:-}" ]]; then
    run_channel zyzzz6 /tg-resources/zyzzz6 0 600 .stream-zyzzz6.log
    if (( $? == 0 )); then done_ch[zyzzz6]=1; log "===== zyzzz6 done ====="; else remaining=1; fi
  fi

  if [[ -z "${done_ch[lps999]:-}" ]]; then
    run_channel lps999 /tg-resources/lps999 0 900 .stream-lps999.log
    if (( $? == 0 )); then done_ch[lps999]=1; log "===== lps999 done ====="; else remaining=1; fi
  fi

  if (( remaining == 0 )); then
    log "===== ALL DONE ====="
    exit 0
  fi
  log "pass $pass left a channel incomplete — retrying the list"
  sleep 60
done

log "===== GAVE UP after 3 passes — watermark/cursor kept, restart resumes ====="
exit 1
