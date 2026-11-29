#!/usr/bin/env bash
# Run one isolated test and capture evidence while it is blocked.
set -uo pipefail
cd /home/ncst/physics_project || exit 1
mkdir -p deploy/loadtest/runtime
stamp=$(date +%Y%m%d-%H%M%S)
folder="deploy/loadtest/runtime/diagnose-$stamp"
mkdir -p "$folder"
chmod 700 "$folder"
touch "$folder/snapshots.log"
bash deploy/loadtest/loadtest.sh run 100 300 normal >"$folder/run.log" 2>&1 &
runner=$!
echo "压测和诊断已启动，约6分钟。输出目录：$folder"
for round in $(seq 1 24); do
    sleep 15
    kill -0 "$runner" 2>/dev/null || break
    {
        date '+%Y-%m-%d %H:%M:%S %Z'
        docker exec -i physics_exam_loadtest-lt-db-1 sh -c \
          'exec env MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot --table' <<'SQL'
SHOW GLOBAL STATUS WHERE Variable_name IN ('Threads_running','Threads_connected','Innodb_row_lock_current_waits');
SELECT trx_mysql_thread_id,trx_state,TIMESTAMPDIFF(SECOND,trx_started,NOW()) AS seconds_running,trx_rows_locked,LEFT(trx_query,180) AS current_query FROM information_schema.innodb_trx ORDER BY trx_started;
SELECT ID,COMMAND,TIME,STATE,LEFT(INFO,180) AS query_sample FROM information_schema.PROCESSLIST WHERE ID<>CONNECTION_ID() AND COMMAND<>'Daemon' ORDER BY TIME DESC LIMIT 35;
SQL
        docker stats --no-stream physics_exam_loadtest-lt-web-1 physics_exam_loadtest-lt-db-1 physics_exam_loadtest-lt-redis-1
        docker exec -i physics_exam_loadtest-lt-web-1 python - <<'PY'
from pathlib import Path
for name in ['cpu.stat','memory.events']:
    p=Path('/sys/fs/cgroup')/name
    if p.exists(): print(name, p.read_text())
PY
    } >>"$folder/snapshots.log" 2>&1
done
wait "$runner"; result=$?
docker logs --since=10m physics_exam_loadtest-lt-web-1 >"$folder/web.log" 2>&1
cat "$folder/run.log"
echo "===== 诊断快照 ====="
tail -n 160 "$folder/snapshots.log"
echo "完整诊断目录：/home/ncst/physics_project/$folder"
tar -czf "loadtest-diagnostic-$stamp.tar.gz" -C "$folder" run.log snapshots.log web.log
chmod 644 "loadtest-diagnostic-$stamp.tar.gz"
echo "可传回的诊断包：/home/ncst/physics_project/loadtest-diagnostic-$stamp.tar.gz（仅测试日志，不含密码文件）"
exit "$result"
