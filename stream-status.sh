#!/bin/zsh
# 一次性进度快照：给用户/助手看当前后台任务真实状态
cd /home/lilyco/work/tgmirror-lilyco || exit 1
CURSOR="$HOME/.local/share/tgmirror/stream_cursor.jsonl"
set -a; . /home/lilyco/.config/kuake/.env 2>/dev/null; set +a

count_cursor() { wc -l < "$CURSOR" 2>/dev/null | tr -d ' '; }
wm() { /usr/bin/python3 -c "import json;print(json.load(open('/home/lilyco/.local/share/tgmirror/stream_watermark_$1.json'))['offset_id'])" 2>/dev/null || echo 0; }
kuake_count() {
  timeout 25 ~/.local/bin/kuake list "$1" 2>/dev/null | /usr/bin/python3 -c "import sys,json;print(len([f for f in json.load(sys.stdin).get('data',{}).get('list',[]) if not f.get('dir')]))" 2>/dev/null || echo "?"
}

echo "===== 进程 ====="
ps -eo pid,etime,cmd | awk '/\.venv\/bin\/tgmirror lilyco|run-stream-all\.sh/ && !/awk/ {print}'
echo
echo "===== 全局游标 ====="
echo "  已上传总数: $(count_cursor)"
echo
for ch in zyzzz6 lps999; do
  if [ -f ".stream-$ch.log" ]; then
    echo "----- $ch -----"
    echo "  水位线: $(wm $ch)"
    echo "  本频道上传(日志): $(grep -c '酷夸:' .stream-$ch.log)"
    echo "  失败: $(grep -c '^\[失败\]' .stream-$ch.log)  重试: $(grep -c '\[重试\]' .stream-$ch.log)  超时: $(grep -c '超时' .stream-$ch.log)  限速: $(grep -c '限速' .stream-$ch.log)"
    echo "  提取链接: $(grep -c '^\[链接\]' .stream-$ch.log)"
    echo "  酷夸实际文件: $(kuake_count /tg-resources/$ch)"
    echo
  fi
done
echo "===== runner 轮次 ====="
grep "round" .stream-runner.log 2>/dev/null | tail -4
