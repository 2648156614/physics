"""Close student report URLs and hide their links via graceful Nginx reload only."""
import argparse
from datetime import datetime
import hashlib
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import time

RUNTIME = Path(__file__).resolve().parent / 'runtime'
NGINX = 'physics_production_cluster-nginx-1'
PATHS = ('/history', '/stats', '/student/answer-details', '/student/profile', '/debug/history')
MARKER = 'student-reports-closed-20261129'
ANSWER_RULE = '#feedback-correct-answer{display:none!important}'
ANCHOR = '        location / { proxy_pass http://answers; }'


def patched_config(text):
    if MARKER in text:
        if ANSWER_RULE in text:
            return text
        start = text.find('<style id="' + MARKER + '">')
        end = text.find('</style>', start)
        if start < 0 or end < 0:
            raise RuntimeError('Unexpected existing report-hiding filter; no change made')
        return text[:end] + ANSWER_RULE + text[end:]
    if text.count(ANCHOR) != 1 or text.count('        proxy_http_version 1.1;') != 1:
        raise RuntimeError('Unexpected production configuration; no change made')
    if 'lt-web' in text or 'allowed_key' in text:
        raise RuntimeError('Refusing a load-test configuration')
    selectors = ','.join('a[href="' + path + '"],a[href^="' + path + '?"]' for path in PATHS)
    style = '<style id="' + MARKER + '">' + selectors + '{display:none!important}' + ANSWER_RULE + '</style></head>'
    locations = '\n'.join('        location = ' + path + ' { add_header X-Student-Reports closed always; return 302 /dashboard; }'
                          for path in PATHS)
    # Preserve the existing server-level forwarded headers. Defining only one
    # proxy_set_header in a child location would suppress their inheritance.
    text = text.replace('        proxy_http_version 1.1;',
        '        proxy_http_version 1.1;\n        proxy_set_header Accept-Encoding "";')
    return text.replace(ANCHOR, '        # ' + MARKER + '\n' + locations + '\n'
        '        location / {\n            proxy_pass http://answers;\n'
        "            sub_filter '</head>' '" + style + "';\n"
        '            sub_filter_once on;\n        }')


def nginx(*args):
    subprocess.run(['docker', 'exec', NGINX, 'nginx', *args], check=True)


def request(path):
    conn = http.client.HTTPConnection('127.0.0.1', 80, timeout=10)
    try:
        conn.request('GET', path, headers={'Accept-Encoding': 'identity'})
        response = conn.getresponse()
        return response.status, dict((k.lower(), v) for k, v in response.getheaders()), response.read()
    finally:
        conn.close()


def verify():
    for path in PATHS:
        status, headers, _ = request(path)
        if status != 302 or headers.get('x-student-reports') != 'closed' or not headers.get('location', '').endswith('/dashboard'):
            raise RuntimeError('Report access check failed: ' + path)
    status, _, body = request('/login')
    if status != 200 or MARKER.encode() not in body:
        raise RuntimeError('Link-hiding HTML filter check failed')
    if ANSWER_RULE.encode() not in body:
        raise RuntimeError('Wrong-answer solution visibility check failed')
    status, _, body = request('/health')
    if status != 200 or json.loads(body).get('status') != 'healthy':
        raise RuntimeError('Production health check failed')


def apply():
    if json.loads((RUNTIME / 'state.json').read_text())['phase'] != 'deployed':
        raise RuntimeError('Production cluster is not deployed')
    target = RUNTIME / 'nginx.conf'
    original = target.read_bytes()
    updated = patched_config(original.decode('utf-8')).encode('utf-8')
    if updated == original:
        verify()
        print('Already closed; access, HTML filter and health checks passed.')
        return
    backup = RUNTIME / ('nginx-before-report-close-' + datetime.now().strftime('%Y%m%d-%H%M%S-%f') + '.conf')
    backup.write_bytes(original)
    backup.chmod(0o600)
    state_file = RUNTIME / 'student-reports-close.json'
    original_backup = backup
    if state_file.exists():
        previous = json.loads(state_file.read_text())
        if previous.get('applied_sha256') != hashlib.sha256(original).hexdigest():
            raise RuntimeError('Existing backup does not match current config; inspect before updating')
        original_backup = Path(previous['backup'])
    attempted_reload = False
    try:
        # Preserve the inode used by the running container's bind mount.
        target.write_bytes(updated)
        nginx('-t')
        attempted_reload = True
        nginx('-s', 'reload')
        last_error = None
        for _ in range(10):
            try:
                verify()
                last_error = None
                break
            except Exception as error:
                last_error = error
                time.sleep(0.5)
        if last_error:
            raise last_error
    except Exception:
        target.write_bytes(original)
        if attempted_reload:
            nginx('-t')
            nginx('-s', 'reload')
        print('Update failed; previous Nginx configuration restored. No application containers restarted.')
        raise
    state = dict(backup=str(original_backup), applied_sha256=hashlib.sha256(updated).hexdigest())
    state_file.write_text(json.dumps(state), encoding='utf-8')
    state_file.chmod(0o600)
    print('Student report URLs closed; navigation links hidden on newly loaded HTML pages.')
    print('Correct-answer feedback hidden; grading, saving and retries unchanged.')
    print('Nginx reloaded gracefully. Web, grader, MySQL and Redis were NOT restarted.')
    print('Access, HTML filter and health checks passed. Backup: ' + str(backup))


def restore():
    state = json.loads((RUNTIME / 'student-reports-close.json').read_text())
    target = RUNTIME / 'nginx.conf'
    current = target.read_bytes()
    if hashlib.sha256(current).hexdigest() != state['applied_sha256']:
        raise RuntimeError('Nginx configuration changed subsequently; refusing to overwrite it')
    target.write_bytes(Path(state['backup']).read_bytes())
    try:
        nginx('-t')
        nginx('-s', 'reload')
    except Exception:
        target.write_bytes(current)
        raise
    print('Previous report access restored via Nginx reload only.')


if __name__ == '__main__':
    if sys.platform != 'linux' or os.geteuid() != 0:
        raise SystemExit('Run on the production Linux server with sudo python3.')
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=('apply', 'verify', 'restore'))
    command = parser.parse_args().command
    import fcntl
    with (RUNTIME / 'deployment.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        {'apply': apply, 'verify': verify, 'restore': restore}[command]()
