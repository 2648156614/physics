"""Offline production cutover with data backups and a retained original container."""
import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request

from cluster import PROJECT, NGINX_IMAGE, env_dict, make_config, nginx_config

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
RUNTIME = HERE / 'runtime'
STATE = RUNTIME / 'state.json'
CONFIG = RUNTIME / 'compose.json'
ORIGINAL = ('physics_web', 'physics_mysql', 'physics_redis')


def run(args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def inspect(name):
    return json.loads(run(['docker', 'inspect', name], capture_output=True, text=True).stdout)[0]


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    path.chmod(0o600)


def dc(*args):
    return run(['docker', 'compose', '--project-name', PROJECT, '-f', str(CONFIG), *args])


def ready(name):
    for _ in range(120):
        state = inspect(name)['State']
        if state.get('Health', {}).get('Status') == 'healthy':
            return
        time.sleep(1)
    raise RuntimeError('Container did not become healthy: ' + name)


def http_check(port):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = 'http://127.0.0.1:' + str(port)
    with opener.open(base + '/health', timeout=10) as response:
        result = json.load(response)
    if (result.get('status') != 'healthy' or result.get('redis') != 'redis' or
            result.get('instance') != 'production-grader'):
        raise RuntimeError('Unexpected production health identity')
    request = urllib.request.Request(base + '/static/vendor/mathjax-3.2.2/es5/tex-mml-chtml.js',
                                     headers={'Accept-Encoding': 'gzip'})
    with opener.open(request, timeout=30) as response:
        if response.headers.get('Content-Encoding') != 'gzip':
            raise RuntimeError('Production MathJax compression is missing')
        if len(response.read()) < 10000:
            raise RuntimeError('Production MathJax response is incomplete')
    print('Production health, Redis and MathJax gzip checks passed.')


def data_counts():
    tables = ('users', 'exams', 'exam_papers', 'problem_templates', 'user_responses')
    sql = ' UNION ALL '.join("SELECT '%s', COUNT(*) FROM `%s`" % (name, name) for name in tables)
    result = run(['docker', 'exec', 'physics_mysql', 'sh', '-c',
                  'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -uroot --batch --skip-column-names '
                  '"$MYSQL_DATABASE" -e "$1"', 'sh', sql], text=True, capture_output=True)
    return {name: int(count) for name, count in (line.split('\t') for line in result.stdout.splitlines())}


def prepare():
    if STATE.exists():
        raise RuntimeError('A prepared deployment already exists. Use deploy/status/rollback, not prepare again.')
    old = inspect('physics_web')
    db, redis = inspect('physics_mysql'), inspect('physics_redis')
    tested = inspect('physics_exam_loadtest-lt-web-1')
    if env_dict(tested).get('LT_ISOLATED') != '1' or env_dict(tested).get('LT_ROLE') != 'web':
        raise RuntimeError('Cannot identify the tested isolated Web image')
    base = tested['Image']
    run(['docker', 'image', 'inspect', NGINX_IMAGE], stdout=subprocess.DEVNULL)
    image = 'physics-web:prod-nginx4-' + base.split(':')[-1][:12]
    # Validate everything we can before stopping the original application.
    RUNTIME.mkdir(parents=True, exist_ok=True)
    RUNTIME.chmod(0o700)
    backup = RUNTIME / ('backup-' + datetime.now().strftime('%Y%m%d-%H%M%S'))
    backup.mkdir(mode=0o700)
    cfg = make_config(old, db, redis, image, RUNTIME)
    save(backup / 'original-web-inspect.json', old)
    (RUNTIME / 'nginx.conf').write_text(nginx_config(), encoding='utf-8')
    save(CONFIG, cfg)
    # BuildKit resolves named local images reliably; never treat "sha256:..."
    # as a Dockerfile repository name. The tag pins the exact tested image ID.
    pinned_base = 'physics-web:tested-base-' + base.split(':')[-1][:12]
    run(['docker', 'image', 'tag', base, pinned_base])
    dockerfile = HERE / 'Dockerfile'
    dockerfile.write_text('FROM ' + pinned_base + '\nWORKDIR /app\n'
        'COPY server.py /app/deploy/production/server.py\n'
        'RUN rm -rf /app/deploy/loadtest\n'
        'ENTRYPOINT ["python", "/app/deploy/production/server.py"]\nCMD []\n', encoding='utf-8')
    run(['docker', 'build', '--network=none', '--pull=false', '-f', str(dockerfile), '-t', image, str(HERE)])
    check = ['docker', 'run', '--rm', '--pull', 'never', '--network', 'none', '--entrypoint', 'nginx',
             '--mount', 'type=bind,source=' + str(RUNTIME / 'nginx.conf') + ',target=/etc/nginx/nginx.conf,readonly']
    for name in ('web1', 'web2', 'web3', 'web4', 'grader'):
        check += ['--add-host', name + ':127.0.0.1']
    run([*check, NGINX_IMAGE, '-t'])
    if old['State']['Running']:
        run(['docker', 'stop', '-t', '60', 'physics_web'])
    try:
        run(['docker', 'start', 'physics_mysql', 'physics_redis'])
        ready('physics_mysql')
        ready('physics_redis')
        counts = data_counts()
        save(backup / 'data-counts.json', counts)
        # No credentials in argv/logs; mysqldump obtains the existing password inside MySQL.
        dump = backup / 'production.sql'
        with dump.open('wb') as output:
            run(['docker', 'exec', 'physics_mysql', 'sh', '-c',
                 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysqldump -uroot --single-transaction '
                 '--routines --triggers --events --hex-blob --no-tablespaces --set-gtid-purged=OFF '
                 '--databases "$MYSQL_DATABASE"'], stdout=output)
        dump.chmod(0o600)
        if dump.stat().st_size < 100:
            raise RuntimeError('Database backup was unexpectedly empty')
        mounts = []
        for name in ('images', 'avatars'):
            mounts += ['--mount', 'type=volume,source=' + cfg['volumes'][name]['name'] + ',target=/' + name + ',readonly']
        code = ("import tarfile; "
                "t=tarfile.open('/backup/uploads.tar.gz','w:gz'); "
                "t.add('/images',arcname='images'); t.add('/avatars',arcname='avatars'); t.close()")
        run(['docker', 'run', '--rm', '--pull', 'never', '--network', 'none', '--entrypoint', 'python',
             *mounts, '--mount', 'type=bind,source=' + str(backup) + ',target=/backup', image, '-c', code])
        for path in (dump, backup / 'uploads.tar.gz'):
            path.chmod(0o600)
            with path.open('rb') as handle:
                digest = hashlib.sha256()
                for chunk in iter(lambda: handle.read(1024 * 1024), b''):
                    digest.update(chunk)
            (backup / (path.name + '.sha256')).write_text(digest.hexdigest() + '  ' + path.name + '\n')
        save(STATE, dict(image=image, base_image=base, backup=str(backup), phase='prepared', counts=counts))
    except Exception:
        print('Preparation failed; restarting the retained original Web.')
        run(['docker', 'start', 'physics_web'])
        raise
    print('Prepared production image and backups: ' + str(backup))
    print('The original Web container and all original volumes are retained. Next: deploy')


def rollback():
    # Stop only this cluster; never use down -v or alter original MySQL/Redis volumes.
    if CONFIG.exists():
        dc('stop', '-t', '60')
    run(['docker', 'start', 'physics_mysql', 'physics_redis'])
    ready('physics_mysql')
    ready('physics_redis')
    run(['docker', 'start', 'physics_web'])
    ready('physics_web')
    if STATE.exists():
        state = json.loads(STATE.read_text())
        state['phase'] = 'rolled-back'
        save(STATE, state)
    print('Original single-Web container restarted; database and uploads were not restored or overwritten.')


def deploy():
    state = json.loads(STATE.read_text())
    if state['phase'] != 'prepared':
        raise RuntimeError('Expected a prepared deployment; use status to inspect current state')
    if inspect('physics_web')['State']['Running']:
        raise RuntimeError('Original Web is running; stop it before cutover')
    try:
        dc('up', '-d', '--wait', '--wait-timeout', '300', '--no-build', '--pull', 'never')
        http_check(18081)
        counts = data_counts()
        if any(counts.get(name, -1) < count for name, count in state['counts'].items()):
            raise RuntimeError('Production data counts unexpectedly decreased; cutover cancelled')
        print('Production row-count check passed: ' + json.dumps(counts))
        cfg = json.loads(CONFIG.read_text())
        cfg['services']['nginx']['ports'][0].update(published='80', host_ip='0.0.0.0')
        save(CONFIG, cfg)
        dc('up', '-d', '--wait', '--wait-timeout', '120', '--no-deps', '--no-build', '--pull', 'never', 'nginx')
        http_check(80)
    except Exception:
        print('Cutover failed; reverting to the retained original Web.')
        rollback()
        raise
    state['phase'] = 'deployed'
    save(STATE, state)
    # Preserve the finished test containers and their data, but remove their resource usage.
    names = run(['docker', 'ps', '-q', '--filter', 'label=com.docker.compose.project=physics_exam_loadtest'],
                text=True, capture_output=True).stdout.split()
    if names:
        run(['docker', 'stop', '-t', '30', *names])
    print('Production now serves port 80 through Nginx + 4 Web + one admin/grader node.')
    print('Original database, Redis, uploaded images, avatars, SECRET_KEY and SEB settings are retained.')
    print('Backups: ' + state['backup'])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=('prepare', 'deploy', 'rollback', 'status', 'logs'))
    command = parser.parse_args().command
    if command == 'prepare':
        prepare()
    elif command == 'deploy':
        deploy()
    elif command == 'rollback':
        rollback()
    elif command == 'status':
        dc('ps')
        state = json.loads(STATE.read_text())
        print('Deployment phase: ' + state['phase'])
        http_check(80 if state['phase'] == 'deployed' else 18081)
    elif command == 'logs':
        dc('logs', '--tail', '100', '--no-color')


if __name__ == '__main__':
    if sys.platform != 'linux' or os.geteuid() != 0:
        raise SystemExit('Run this script on Linux with sudo python3.')
    import fcntl
    RUNTIME.mkdir(parents=True, exist_ok=True)
    RUNTIME.chmod(0o700)
    with (RUNTIME / 'deployment.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        main()
