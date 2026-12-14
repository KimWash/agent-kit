#!/bin/bash
# 매일 RUN_AT(KST) 이후 하루 한 번 아침 브리핑. 수집(에이전트 병렬)에 최대 ~45분 → 08:10 시작, 09:00에 전달.
# 서버가 꺼져 있어 놓치면 켜진 직후 그날 안에 실행(이때는 09:00이 지났으니 바로 전달).
RUN_AT=${RUN_AT:-0710}
STAMP=~/daily-brief/.last_run
export TZ=Asia/Seoul
cd ~/daily-brief || exit 1
echo "[brief] $(date '+%F %T') scheduler up (daily $RUN_AT KST, deliver 08:00)"
fails=0
while true; do
  today=$(date +%F)
  if [ "$(date +%H%M)" -ge "$RUN_AT" ] && [ "$(cat $STAMP 2>/dev/null)" != "$today" ]; then
    echo "[brief] $(date '+%F %T') run start"
    if python3 brief.py; then
      echo "$today" > $STAMP; fails=0
    else
      fails=$((fails+1))
      echo "[brief] $(date '+%F %T') failed ($fails/3)"
      if [ $fails -ge 3 ]; then echo "$today" > $STAMP; fails=0; else sleep 1800; fi
    fi
  fi
  sleep 60
done
