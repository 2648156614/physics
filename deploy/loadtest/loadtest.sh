#!/usr/bin/env bash
# All mutations are restricted to one fixed Docker Compose project.
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
DIR="$ROOT/deploy/loadtest"
RUNTIME="$DIR/runtime"
PROJECT=physics_exam_loadtest
mkdir -p "$RUNTIME"
chmod 700 "$RUNTIME"
dc() { docker compose --project-name "$PROJECT" --env-file "$RUNTIME/env" -f "$DIR/compose.yml" "$@"; }
ready() {
  [[ -f "$RUNTIME/env" ]] || { echo '先运行 prepare'; exit 1; }
  dc exec -T lt-web python -c "import urllib.request,json; d=json.load(urllib.request.urlopen('http://localhost:5000/health')); assert d['instance']=='physics-loadtest-isolated' and d['database']=='connected'"
}
metadata() {
  python3 - "$RUNTIME/fixture.json" "$1" "${2:-0}" <<'PY'
import json,sys
d=json.load(open(sys.argv[1]));key=sys.argv[2];i=int(sys.argv[3])
print(d[key][i] if isinstance(d[key],list) else d[key])
PY
}
seed() {
  local users=$1 seconds=$2 overlap=$3
  local args=(--users "$users" --seconds "$seconds")
  if [[ "$overlap" == overlap ]]; then args+=(--overlap); fi
  dc exec -T lt-web python /app/deploy/loadtest/seed.py "${args[@]}" | tee "$RUNTIME/seed.log" | sed -n 's/^LT_RESULT=//p' > "$RUNTIME/fixture.json"
  python3 - "$RUNTIME/fixture.json" <<'PY'
import json,sys
d=json.load(open(sys.argv[1]));assert d['prefix'].startswith('lt_') and d['exams']
PY
  # Restart test web only, never physics_web. This also registers fixture deadlines.
  dc restart lt-web
  dc up -d --wait --wait-timeout 240 lt-web
}
report() {
  ready
  mapfile -t exams < <(python3 - "$RUNTIME/fixture.json" <<'PY'
import json,sys
for exam in json.load(open(sys.argv[1]))['exams']:print(exam)
PY
  )
  dc exec -T lt-web python /app/deploy/loadtest/seed.py --report "${exams[@]}" | tee "$RUNTIME/database-report.log"
}
case "${1:-help}" in
prepare)
  command -v docker >/dev/null
  command -v python3 >/dev/null
  command -v flock >/dev/null
  docker compose version
  python3 - <<'PY'
import os
from pathlib import Path
memory={line.split(':')[0]:int(line.split()[1])*1024 for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith(('MemTotal:','MemAvailable:'))}
assert (os.cpu_count() or 0)>=32, '保守压测配置要求至少32个逻辑CPU；请先人工调整测试资源上限'
assert memory['MemAvailable']>=16*1024**3, '可用内存不足16GiB，暂不启动压测'
print('Host preflight passed: CPU and available memory have sufficient reserve')
PY
  if [[ ! -f "$RUNTIME/env" ]]; then
    # Read only the running production image name. No production env, DB or volume.
    base="$(docker inspect physics_web --format '{{.Config.Image}}')"
    [[ "$base" =~ ^physics-web:[A-Za-z0-9_.-]+$ ]] || { echo '无法确认基础镜像'; exit 1; }
    umask 077
    python3 - "$RUNTIME/env" "$base" <<'PY'
import sys,secrets
with open(sys.argv[1],'x') as f:
 f.write('LT_BASE_IMAGE='+sys.argv[2]+'\n')
 for key in ['LT_DB_PASSWORD','LT_SECRET','LT_ACCOUNT_PASSWORD']:f.write(key+'='+secrets.token_hex(24)+'Aa1!\n')
PY
  fi
  # Reuse installed DB/cache images; never move production mysql/redis tags.
  docker image inspect mysql:8.0 >/dev/null 2>&1 || docker pull mysql:8.0
  docker image inspect redis:7-alpine >/dev/null 2>&1 || docker pull redis:7-alpine
  docker image inspect locustio/locust:2.42.5 >/dev/null 2>&1 || dc --profile tools pull lt-load
  dc build --pull=false lt-web
  ;;
up)
  dc up -d --wait --wait-timeout 300 lt-db lt-redis lt-web
  ready
  echo '隔离站点已就绪：http://127.0.0.1:18080；正式网站未重启。'
  ;;
run)
  exec 9>"$RUNTIME/run.lock"
  flock -n 9 || { echo '已有压测正在运行；请先停止，不要叠加压测。'; exit 2; }
  users="${2:-50}";seconds="${3:-600}";mode="${4:-normal}"
  [[ "$users" =~ ^[0-9]+$ && "$seconds" =~ ^[0-9]+$ ]] || exit 2
  (( users>=1 && users<=1000 && seconds>=180 && seconds<=3600 )) || { echo '人数1~1000，时长180~3600秒'; exit 2; }
  [[ "$mode" == normal || "$mode" == burst || "$mode" == overlap ]] || exit 2
  ready;seed "$users" "$seconds" "$mode"
  prefix="$(metadata prefix)";exam="$(metadata exams)";deadline="$(metadata deadlines)"
  stamp="$(date +%Y%m%d-%H%M%S)"
  run_load() {
    local cohort=$1 offset=$2 examid=$3 end=$4 runtime=$5
    dc --profile tools run --rm -e LT_EXAM_ID="$examid" -e LT_USER_OFFSET="$offset" \
      -e LT_USER_PREFIX="$prefix" -e LT_DEADLINE="$end" -e LT_MODE="$mode" lt-load \
      --users "$users" --spawn-rate 10 --run-time "${runtime}s" \
      --csv "/reports/${stamp}-${cohort}" --html "/reports/${stamp}-${cohort}.html" --exit-code-on-error 1
  }
  if [[ "$mode" == overlap ]]; then
    # Two cohorts intentionally overlap only inside the isolated project.
    status=0
    run_load first 0 "$exam" "$deadline" "$((seconds+$(metadata lead_seconds)))" & first_pid=$!
    trap 'dc --profile tools down --remove-orphans; exit 130' INT TERM
    delay="$(( deadline-$(date +%s) ))"
    if (( delay>0 )); then sleep "$delay"; fi
    run_load next "$users" "$(metadata exams 1)" "$(metadata deadlines 1)" "$seconds" || status=$?
    wait "$first_pid" || status=$?
    trap - INT TERM
  else
    status=0
    run_load first 0 "$exam" "$deadline" "$seconds" || status=$?
  fi
  report
  echo "HTTP报告：$RUNTIME；未判分队列可能仍在处理，请稍后再执行 report。"
  exit "$status"
  ;;
report) report ;;
status) dc --profile tools ps -a ;;
logs) dc logs --tail=100 lt-web ;;
stop)
  # Fixed project only. No prune, no production compose, no named-volume deletion.
  dc --profile tools down --remove-orphans
  echo '压测环境已停止，临时数据库已释放；报告保留。'
  ;;
*) echo '用法：sudo bash deploy/loadtest/loadtest.sh prepare|up|run [人数] [秒] [normal|burst|overlap]|report|status|logs|stop' ;;
esac
