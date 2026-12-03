"""Offload favicon traffic while retaining the current production Nginx rules."""
import argparse
from datetime import datetime
import hashlib
import json
import os
import sys
import time

from close_student_reports import RUNTIME, nginx, request

RULE = '        location = /favicon.ico { access_log off; return 204; }'
META = RUNTIME / 'gateway-optimization.json'


def patched_config(text):
    if RULE in text:
        return text
    if 'location = /favicon.ico' in text:
        raise ValueError('A custom favicon rule already exists; inspect it before updating')
    anchor = '        location = /health { proxy_pass http://management; }'
    if text.count(anchor) != 1:
        raise ValueError('Cannot identify the production server block safely')
    return text.replace(anchor, anchor + '\n' + RULE)


def verify():
    status, _, body = request('/favicon.ico')
    if status != 204 or body:
        raise RuntimeError('Favicon offload check failed')
    status, _, body = request('/health')
    if status != 200 or json.loads(body).get('status') != 'healthy':
        raise RuntimeError('Production health check failed')


def apply():
    target = RUNTIME / 'nginx.conf'
    original = target.read_bytes()
    updated = patched_config(original.decode('utf-8')).encode('utf-8')
    if updated == original:
        verify()
        return
    backup = RUNTIME / ('nginx-before-gateway-' + datetime.now().strftime('%Y%m%d-%H%M%S-%f') + '.conf')
    backup.write_bytes(original)
    backup.chmod(0o600)
    reloaded = False
    try:
        # Preserve the inode of the existing bind mount, and every privacy rule.
        target.write_bytes(updated)
        nginx('-t')
        reloaded = True
        nginx('-s', 'reload')
        for attempt in range(10):
            try:
                verify()
                break
            except Exception:
                if attempt == 9:
                    raise
                time.sleep(0.5)
    except Exception:
        target.write_bytes(original)
        if reloaded:
            nginx('-t')
            nginx('-s', 'reload')
        raise
    META.write_text(json.dumps(dict(backup=str(backup), sha256=hashlib.sha256(updated).hexdigest())), encoding='utf-8')
    META.chmod(0o600)
    print('Favicon handled by Nginx; application and database containers were not restarted. Backup: ' + str(backup))


def restore():
    meta = json.loads(META.read_text())
    target = RUNTIME / 'nginx.conf'
    original = target.read_bytes()
    if hashlib.sha256(original).hexdigest() != meta['sha256']:
        raise RuntimeError('Nginx rules changed subsequently; refusing to overwrite them')
    from pathlib import Path
    try:
        target.write_bytes(Path(meta['backup']).read_bytes())
        nginx('-t')
        nginx('-s', 'reload')
    except Exception:
        target.write_bytes(original)
        nginx('-t')
        nginx('-s', 'reload')
        raise


if __name__ == '__main__':
    if sys.platform != 'linux' or os.geteuid() != 0:
        raise SystemExit('Run on Linux using sudo python3.')
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=('apply', 'verify', 'restore'))
    args = parser.parse_args()
    import fcntl
    with (RUNTIME / 'deployment.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        dict(apply=apply, verify=verify, restore=restore)[args.command]()
