"""Offline application upgrade: exports, flags and permanent student UI privacy."""
import argparse
import copy
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from manage import ROOT, RUNTIME, STATE, CONFIG, dc, run, inspect, save, http_check, data_counts

FILES = ('app.py', 'routes/admin.py', 'templates/admin_exam_detail.html',
         'services/numeric_submission_service.py', 'services/mysql_connection_pool.py',
         'services/exam_request_diagnostics.py',
         'services/exam_result_export_service.py', 'services/exam_student_flag_service.py',
         'routes/exam.py', 'routes/student.py', 'templates/base.html',
         'templates/dashboard.html', 'templates/problem_ajax.html')
APPS = ('grader', 'web1', 'web2', 'web3', 'web4')
META = RUNTIME / 'exam-exports-update.json'
GRADER = 'physics_production_cluster-grader-1'
NGINX = 'physics_production_cluster-nginx-1'
PROTECTED = ('physics_mysql', 'physics_redis', NGINX)


def updated_config(config, image, timestamp):
    updated = copy.deepcopy(config)
    for name in APPS:
        updated['services'][name]['image'] = image
        updated['services'][name]['environment'].update(APP_VERSION=image.split(':')[-1], APP_BUILD_TIME=timestamp)
    return updated


def protected_snapshot(names=PROTECTED):
    result = {}
    for name in names:
        container = inspect(name)
        if not container['State']['Running']:
            raise RuntimeError('Expected a running production container: ' + name)
        result[name] = (container['Id'], container['State']['StartedAt'], container['RestartCount'])
    return result


def nginx_reload():
    run(['docker', 'exec', NGINX, 'nginx', '-t'])
    run(['docker', 'exec', NGINX, 'nginx', '-s', 'reload'])


def start_apps(apps=APPS):
    # Migrate the added flag table before any updated Web imports application code.
    dc('up', '-d', '--wait', '--wait-timeout', '300', '--no-deps', '--no-build', '--pull', 'never', 'grader')
    webs = [name for name in apps if name != 'grader']
    if webs:
        dc('up', '-d', '--wait', '--wait-timeout', '300', '--no-deps', '--no-build', '--pull', 'never', *webs)
    nginx_reload()  # Resolve all new application IPs; preserve nginx.conf bytes.
    http_check(80)


def no_active_exam(allow_active_exams=False):
    code = '''import json
from db import get_db_connection
c=get_db_connection(); q=c.cursor(dictionary=True)
q.execute("""SELECT e.id AS exam_id,b.id AS batch_id,b.name AS batch_name
 FROM exam_batches b JOIN exams e ON e.id=b.exam_id
 WHERE e.status='published' AND b.status='active'
 AND (b.start_time IS NULL OR b.start_time<=CURRENT_TIMESTAMP)
 AND (b.end_time IS NULL OR b.end_time>CURRENT_TIMESTAMP)""")
print('ACTIVE_EXAMS='+json.dumps(q.fetchall(),ensure_ascii=False)); q.close(); c.close()
'''
    result = run(['docker', 'exec', GRADER, 'python', '-c', code], text=True, capture_output=True)
    marker = next((line for line in result.stdout.splitlines() if line.startswith('ACTIVE_EXAMS=')), None)
    if marker is None:
        raise RuntimeError('无法核对考试时间，请保留终端输出；未修改部署。')
    active = json.loads(marker.split('=', 1)[1])
    if active:
        details = json.dumps(active, ensure_ascii=False)
        if not allow_active_exams:
            raise RuntimeError('仍有处于考试时间的批次，请结束考试后再更新；未修改部署：' + details)
        print('按 --allow-active-exams 参数继续更新，不修改考试时间或学生名单：' + details)
        print('应用节点将重建，正在访问或提交的请求可能短暂失败。')


def verify():
    meta = json.loads(META.read_text())
    if meta['phase'] != 'applied':
        raise RuntimeError('This update is not applied; inspect the last command output')
    http_check(80)
    apps = meta.get('apps', ['grader'])  # Compatibility with the earlier ZIP updater.
    for name in apps:
        if inspect('physics_production_cluster-' + name + '-1')['Config']['Image'] != meta['image']:
            raise RuntimeError('Running application image does not match the update: ' + name)
    code = '''from pathlib import Path
from services.exam_result_export_service import HEADERS
from db import get_db_connection
assert '作弊标记' in HEADERS and '考试状态' not in HEADERS
assert '导出当前批次成绩' in Path('/app/templates/admin_exam_detail.html').read_text()
c=get_db_connection();q=c.cursor();q.execute('SELECT exam_id,user_id,flagged,note,updated_by,updated_at FROM exam_student_flags LIMIT 0');q.fetchall();q.close();c.close()
print('Single-sheet export, batch buttons and flag table checks passed.')
'''
    run(['docker', 'exec', GRADER, 'python', '-c', code])
    if meta.get('files'):
        check_code = '''import hashlib,json,sys
from pathlib import Path
expected=json.loads(sys.argv[1])
for relative,digest in expected.items():
    assert hashlib.sha256((Path('/app')/relative).read_bytes()).hexdigest()==digest, relative
print('Application source hashes match the deployed update.')
'''
        for name in apps:
            run(['docker', 'exec', 'physics_production_cluster-' + name + '-1', 'python', '-c', check_code,
                 json.dumps(meta['files'])])
    if protected_snapshot(tuple(meta['protected'])) != {name: tuple(value) for name, value in meta['protected'].items()}:
        raise RuntimeError('A protected container changed since this update; check container history')
    print('Application update verified. MySQL, Redis and Nginx containers were not restarted.')


def apply(allow_active_exams=False):
    fingerprint = hashlib.sha256()
    file_hashes = {}
    for relative in FILES:
        fingerprint.update(relative.encode())
        content = (ROOT / relative).read_bytes()
        fingerprint.update(content)
        file_hashes[relative] = hashlib.sha256(content).hexdigest()
    digest = fingerprint.hexdigest()
    if META.exists():
        previous = json.loads(META.read_text())
        if previous.get('phase') == 'applied' and previous.get('fingerprint') == digest:
            verify()
            return
        if previous.get('phase') not in ('applied', 'rolled-back'):
            raise RuntimeError('A previous update record exists; inspect it before applying another update')
    if json.loads(STATE.read_text()).get('phase') != 'deployed':
        raise RuntimeError('Expected the deployed production cluster')
    config = json.loads(CONFIG.read_text())
    if set(config['services']) != {'grader', 'web1', 'web2', 'web3', 'web4', 'nginx'}:
        raise RuntimeError('Unexpected production topology')
    grader_env = config['services']['grader']['environment']
    if grader_env.get('MYSQL_DATABASE') == 'physics_loadtest' or any(k.startswith('LT_') for k in grader_env):
        raise RuntimeError('Refusing a test database/environment')
    no_active_exam(allow_active_exams)
    protected = protected_snapshot()
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    backup = RUNTIME / ('before-export-update-' + stamp)
    backup.mkdir(mode=0o700)
    for filename in ('compose.json', 'state.json', 'nginx.conf'):
        shutil.copy2(RUNTIME / filename, backup / filename)
        (backup / filename).chmod(0o600)
    if META.exists():
        shutil.copy2(META, backup / 'previous-update.json')
        (backup / 'previous-update.json').chmod(0o600)
    counts = data_counts()
    save(backup / 'data-counts.json', counts)
    dump = backup / 'production.sql'
    with dump.open('wb') as handle:
        run(['docker', 'exec', 'physics_mysql', 'sh', '-c',
             'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysqldump -uroot --single-transaction '
             '--routines --triggers --events --hex-blob --no-tablespaces --set-gtid-purged=OFF '
             '--databases "$MYSQL_DATABASE"'], stdout=handle)
    dump.chmod(0o600)
    if dump.stat().st_size < 100:
        raise RuntimeError('Database backup is empty; deployment not changed')
    base = inspect(GRADER)['Image']
    pinned = 'physics-web:before-export-' + base.split(':')[-1][:12]
    image = 'physics-web:exam-admin-' + digest[:12]
    run(['docker', 'image', 'tag', base, pinned])
    build = RUNTIME / ('export-build-' + stamp)
    build.mkdir(mode=0o700)
    for relative in FILES:
        target = build / 'payload' / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, target)
    (build / 'Dockerfile').write_text('FROM ' + pinned + '\nWORKDIR /app\nCOPY payload/ /app/\n', encoding='utf-8')
    run(['docker', 'build', '--pull=false', '--network=none', '-t', image, str(build)])
    run(['docker', 'run', '--rm', '--pull', 'never', '--network', 'none', '--entrypoint', 'python', image,
         '-c', 'import services.exam_result_export_service,services.exam_student_flag_service; '
               'import ast; ast.parse(open("/app/app.py",encoding="utf-8").read()); '
               'ast.parse(open("/app/routes/admin.py",encoding="utf-8").read()); print("Offline import checks passed")'])
    no_active_exam(allow_active_exams)  # Recheck after the potentially slow backup/build.
    meta = dict(phase='prepared', image=image, fingerprint=digest, backup=str(backup),
                protected=protected, apps=list(APPS), files=file_hashes,
                allow_active_exams=bool(allow_active_exams))
    save(META, meta)
    try:
        save(CONFIG, updated_config(config, image, datetime.now().isoformat(timespec='seconds')))
        start_apps()
        after = data_counts()
        if any(after.get(name, -1) < value for name, value in counts.items()):
            raise RuntimeError('Original data counts decreased unexpectedly')
        state = json.loads(STATE.read_text())
        state['admin_exports_image'] = image
        state['image'] = image
        save(STATE, state)
        meta['phase'] = 'applied'
        save(META, meta)
        verify()
    except Exception:
        print('Update failed; restoring the previous application deployment. No SQL data restore is performed.')
        rollback()
        raise
    print('Updated exports, manual cheating flags and student report/answer visibility. Database backup: ' + str(backup))


def rollback():
    meta = json.loads(META.read_text())
    if meta['phase'] not in ('prepared', 'applied'):
        raise RuntimeError('Update already rolled back')
    current = json.loads(CONFIG.read_text())
    apps = meta.get('apps', ['grader'])
    if any(current['services'][name]['image'] != meta['image'] for name in apps):
        raise RuntimeError('Application configuration changed subsequently; refusing to overwrite it')
    backup = Path(meta['backup'])
    previous = json.loads((backup / 'compose.json').read_text())
    # Do not overwrite unrelated configuration changes or the Nginx visibility patch.
    for name in apps:
        current['services'][name] = previous['services'][name]
    save(CONFIG, current)
    start_apps(apps)
    state = json.loads(STATE.read_text())
    old_state = json.loads((backup / 'state.json').read_text())
    state['image'] = old_state['image'] if 'image' in old_state else state.get('image', 'unknown')
    if 'admin_exports_image' in old_state:
        state['admin_exports_image'] = old_state['admin_exports_image']
    else:
        state.pop('admin_exports_image', None)
    save(STATE, state)
    meta['phase'] = 'rolled-back'
    save(META, meta)
    print('Previous application versions restored. Answers, scores and flag records were preserved.')


if __name__ == '__main__':
    if sys.platform != 'linux' or os.geteuid() != 0:
        raise SystemExit('Run on Linux using sudo python3.')
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=('apply', 'verify', 'rollback'))
    parser.add_argument('--allow-active-exams', action='store_true',
                        help='Explicitly allow application recreation while exam time windows remain open')
    args = parser.parse_args()
    command = args.command
    if args.allow_active_exams and command != 'apply':
        parser.error('--allow-active-exams is only valid with apply')
    import fcntl
    with (RUNTIME / 'deployment.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if command == 'apply':
            apply(allow_active_exams=args.allow_active_exams)
        else:
            {'verify': verify, 'rollback': rollback}[command]()
