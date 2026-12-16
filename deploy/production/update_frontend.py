"""Deploy the frontend refresh to the existing production cluster, with application rollback."""
import argparse
from contextlib import closing
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import urllib.request

from manage import CONFIG, ROOT, RUNTIME, STATE, dc, http_check, inspect, run
from update_exam_exports import APPS, GRADER, NGINX, no_active_exam, updated_config


RELEASE = RUNTIME / 'frontend-release.json'
SOURCE = (
    'app.py', 'config.py', 'db.py', 'extensions.py', 'start_server.py',
    'routes', 'services', 'utils', 'templates', 'static',
)
CHECK_ASSETS = ('css/exam-admin.css', 'css/exam-lobby.css', 'js/exam-admin.js',
                'js/exam-lobby.js', 'js/exam-question-planner.js')


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def save_json(path, value):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as output:
        json.dump(value, output, indent=2, ensure_ascii=False)
        temporary = Path(output.name)
    temporary.replace(path)


def git(*args, **kwargs):
    return run(['git', '-c', f'safe.directory={ROOT}', '-C', str(ROOT), *args], **kwargs)


def start():
    options = ('-d', '--wait', '--wait-timeout', '300', '--no-deps', '--no-build', '--pull', 'never')
    dc('up', *options, 'grader')
    dc('up', *options, *(name for name in APPS if name != 'grader'))
    dc('up', *options, '--force-recreate', 'nginx')
    run(['docker', 'exec', NGINX, 'nginx', '-s', 'reload'])


def verify_config(config, expected_assets=None):
    http_check(80)
    for name in APPS:
        container = inspect(f'physics_production_cluster-{name}-1')
        if container['Config']['Image'] != config['services'][name]['image']:
            raise RuntimeError(f'Unexpected image on {name}')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with closing(opener.open('http://127.0.0.1/health', timeout=10)) as response:
        expected = config['services']['grader']['environment']['APP_VERSION']
        if json.load(response).get('version') != expected:
            raise RuntimeError('Production health reports a different version')
    for path, expected in (expected_assets or {}).items():
        with closing(opener.open(f'http://127.0.0.1/static/{path}', timeout=10)) as response:
            if hashlib.sha256(response.read()).hexdigest() != expected:
                raise RuntimeError(f'Nginx serves different bytes for {path}')


def rollback():
    release = read_json(RELEASE)
    if release['phase'] not in ('prepared', 'applied'):
        raise RuntimeError('No frontend release to roll back')
    backup = Path(release['backup'])
    old = read_json(backup / 'compose.json')
    target = read_json(backup / 'release-compose.json')
    current = read_json(CONFIG)
    if current != old and current != target:
        raise RuntimeError('Production configuration has changed since the release')
    save_json(CONFIG, old)
    start()
    verify_config(old)
    release['phase'] = 'rolled-back'
    save_json(RELEASE, release)
    print('Restored previous application images and Nginx static volume.')


def apply(revision):
    version = git('rev-parse', '--verify', f'{revision}^{{commit}}', capture_output=True, text=True).stdout.strip()
    if RELEASE.exists():
        previous = read_json(RELEASE)
        if previous['phase'] != 'rolled-back':
            if previous['phase'] == 'applied' and previous['version'] == version:
                verify_config(read_json(CONFIG), previous['assets'])
                return
            raise RuntimeError('An existing frontend release still owns the rollback point')

    config = read_json(CONFIG)
    if read_json(STATE).get('phase') != 'deployed' or set(config['services']) != {*APPS, 'nginx'}:
        raise RuntimeError('The installed production cluster was not found')
    verify_config(config)
    no_active_exam()

    backup = Path(tempfile.mkdtemp(prefix=f'frontend-before-{version[:12]}-', dir=RUNTIME))
    shutil.copyfile(CONFIG, backup / 'compose.json')
    (backup / 'compose.json').chmod(0o600)
    with (backup / 'production.sql').open('wb') as dump:
        os.fchmod(dump.fileno(), 0o600)
        run(['docker', 'exec', 'physics_mysql', 'sh', '-c',
             'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysqldump -uroot --single-transaction '
             '--routines --triggers --events --hex-blob --no-tablespaces --set-gtid-purged=OFF '
             '--databases "$MYSQL_DATABASE"'], stdout=dump)
    if (backup / 'production.sql').stat().st_size < 100:
        raise RuntimeError('Database backup was empty')

    image = f'physics-web:frontend-{version[:12]}'
    base = inspect(GRADER)['Image']
    base_tag = f'physics-web:frontend-base-{base.split(":")[-1][:12]}'
    run(['docker', 'image', 'tag', base, base_tag])
    with tempfile.TemporaryDirectory(prefix='frontend-build-', dir=RUNTIME) as working:
        build = Path(working)
        payload = build / 'payload'
        payload.mkdir()
        git('archive', '--output', str(build / 'source.tar'), version, '--', *SOURCE)
        run(['tar', '-xf', str(build / 'source.tar'), '-C', str(payload)])
        (build / 'source.tar').unlink()
        hashes = {path: hashlib.sha256((payload / 'static' / path).read_bytes()).hexdigest() for path in CHECK_ASSETS}
        (build / 'Dockerfile').write_text(f'FROM {base_tag}\nWORKDIR /app\nCOPY payload/ /app/\n', encoding='utf-8')
        environment = dict(os.environ, DOCKER_BUILDKIT='0')
        run(['docker', 'build', '--pull=false', '--network=none', '-t', image, str(build)], env=environment)

    volume = 'physics_production_cluster_assets_' + backup.name
    run(['docker', 'volume', 'create', volume])
    run(['docker', 'run', '--rm', '--pull', 'never', '--network', 'none', '--entrypoint', 'python',
         '--mount', f'type=volume,source={volume},target=/release-static', image, '-c',
         'from shutil import copytree; copytree("/app/static", "/release-static", dirs_exist_ok=True)'])
    no_active_exam()
    target = updated_config(config, image, datetime.now().isoformat(timespec='seconds'))
    for name in APPS:
        target['services'][name]['environment']['APP_VERSION'] = version[:12]
    target['volumes']['assets'] = dict(name=volume, external=True)
    save_json(backup / 'release-compose.json', target)
    release = dict(phase='prepared', version=version, backup=str(backup), assets=hashes)
    save_json(RELEASE, release)
    try:
        save_json(CONFIG, target)
        start()
        verify_config(target, hashes)
        release['phase'] = 'applied'
        save_json(RELEASE, release)
    except (Exception, KeyboardInterrupt):
        print('Release failed. Restoring the previous application deployment.', flush=True)
        rollback()
        raise
    print(f'Production is running {version[:12]}. Configuration and SQL backup: {backup}')


def main():
    if os.geteuid() != 0:
        raise SystemExit('Run on the Linux production server with sudo.')
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('apply').add_argument('revision')
    commands.add_parser('rollback')
    args = parser.parse_args()
    with (RUNTIME / 'deployment.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.command == 'apply':
            apply(args.revision)
        else:
            rollback()


if __name__ == '__main__':
    main()
