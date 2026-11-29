"""Run Locust on Windows against the explicitly exported isolated LAN endpoint."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.request

from protocol import validate_remote_host


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise RuntimeError('测试入口发生重定向，已拒绝发送测试账号')


def request_json(config, path, payload=None):
    host = validate_remote_host(config['host'])
    request = urllib.request.Request(host + path,
        headers={'X-Loadtest-Key': config['key'], 'Content-Type': 'application/json'},
        data=json.dumps(payload).encode() if payload is not None else None)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=15) as response:
        return json.load(response)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, default=Path('loadtest-windows-run.json'))
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding='utf-8-sig'))
    host = validate_remote_host(config['host'])
    if (not re.fullmatch(r'lt_[0-9a-f]{10}_', config['prefix'])
            or not re.fullmatch(r'[0-9a-f]{64}', config['key'])
            or not re.fullmatch(r'[0-9a-f]{48}', config['run_id'])
            or not 1 <= config['users'] <= 1000 or not 300 <= config['seconds'] <= 3600):
        raise ValueError('测试配置无效，请重新从Linux导出')
    identity = request_json(config, '/__loadtest__/identity')
    health = request_json(config, '/health')
    if (identity.get('instance') != 'physics-loadtest-isolated'
            or health.get('instance') != 'physics-loadtest-isolated' or health.get('database') != 'connected'):
        raise RuntimeError('隔离身份校验失败，已拒绝发送账号')
    print('校园网连接及隔离身份检查通过：' + host)
    if args.check:
        return
    if importlib.util.find_spec('locust') is None:
        raise RuntimeError('请先运行 Setup-Windows.ps1 安装Locust')
    reports = Path(__file__).resolve().parent / 'reports'
    reports.mkdir(exist_ok=True)
    marker = reports / ('used-' + config['run_id'])
    # One local run per exported fixture avoids accidentally reusing answered users.
    with marker.open('x'):
        pass
    started = request_json(config, '/__loadtest__/start', {'run_id': config['run_id']})
    env = os.environ.copy()
    env.update(LT_ISOLATED='1', LT_REMOTE_HOST=host, LT_REMOTE_KEY=config['key'],
               LT_EXAM_ID=str(started['exam_id']), LT_DEADLINE=str(started['deadline']),
               LT_CLOCK_OFFSET=str(started['server_time'] - time.time()),
               LT_USER_PREFIX=config['prefix'], LT_USER_OFFSET='0',
               LT_ACCOUNT_PASSWORD=config['password'], LT_MODE='normal',
               GEVENT_LOOP='libuv', PYTHONUTF8='1')
    label = time.strftime('%Y%m%d-%H%M%S')
    base = reports / label
    command = [sys.executable, '-m', 'locust', '-f', str(Path(__file__).with_name('locustfile.py')),
               '--host', host, '--headless', '--only-summary', '--users', str(config['users']),
               '--spawn-rate', '10', '--run-time', str(config['seconds']) + 's',
               '--html', str(base) + '.html', '--csv', str(base), '--exit-code-on-error', '1']
    print(f"开始 {config['users']} 人测试，运行 {config['seconds']} 秒。报告：{reports}")
    with (reports / (label + '-console.log')).open('w', encoding='utf-8') as log:
        process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, encoding='utf-8', errors='replace')
        try:
            for line in process.stdout:
                print(line, end='')
                log.write(line)
                log.flush()
            code = process.wait()
        except KeyboardInterrupt:
            process.terminate()
            process.wait(timeout=15)
            code = 130
    print('测试结束。请在Linux执行 remote_control.py report 查询最终判分。')
    raise SystemExit(code)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        raise SystemExit(str(error))
