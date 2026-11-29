"""Linux-side controller. All Compose operations target physics_exam_loadtest."""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
from datetime import datetime

ROOT = Path(__file__).resolve().parents[2]
DIR = ROOT / 'deploy/loadtest'
RUNTIME = DIR / 'runtime'
CONFIG = RUNTIME / 'remote-compose.json'
STATE = RUNTIME / 'remote-state.json'
PROJECT = 'physics_exam_loadtest'
PRODUCTION = ('physics_web', 'physics_mysql', 'physics_redis')


def ipv4(value):
    addr = ipaddress.IPv4Address(value)
    if addr.is_loopback or addr.is_multicast or addr.is_unspecified:
        raise ValueError('请输入校园网IPv4地址')
    return str(addr)


def run(args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def dc(*args, capture=False):
    return run(['docker', 'compose', '--project-name', PROJECT, '-f', str(CONFIG), *args],
               text=True, capture_output=capture)


def require_stopped():
    for name in PRODUCTION:
        running = run(['docker', 'inspect', name, '--format', '{{.State.Running}}'],
                      text=True, capture_output=True).stdout.strip()
        if running != 'false':
            raise RuntimeError('不限资源模式要求先停止正式容器：' + name)


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.chmod(0o600)
    temp.replace(path)


def make_remote_config(base, server, client, key, full=False):
    # base is the resolved JSON of the isolated Compose, never production Compose.
    cfg = json.loads(json.dumps(base))
    assert set(cfg['services']) == {'lt-db', 'lt-redis', 'lt-web', 'lt-load'}
    web = cfg['services']['lt-web']
    assert web['environment']['MYSQL_HOST'] == 'lt-db'
    assert web['environment']['MYSQL_DATABASE'] == 'physics_loadtest'
    del cfg['services']['lt-load']  # Load generation moves to Windows.
    if full:
        for service in cfg['services'].values():
            for field in ('cpus', 'cpu_shares', 'cpu_quota', 'cpu_period', 'cpuset', 'mem_limit', 'memswap_limit', 'mem_reservation'):
                service.pop(field, None)
    web['ports'] = [dict(target=5000, published='18080', host_ip=ipv4(server), protocol='tcp')]
    web['environment'].update(LT_REMOTE_KEY=key, LT_REMOTE_CLIENT_IP=ipv4(client), TRUST_PROXY_HEADERS='false')
    web['networks']['ingress'] = None
    cfg['networks']['ingress'] = dict(name=PROJECT + '_ingress', driver='bridge')
    web['entrypoint'] = ['python', '/app/deploy/loadtest/remote_server.py']
    web.setdefault('volumes', []).extend([
        dict(type='bind', source=str(DIR / 'remote_server.py'), target='/app/deploy/loadtest/remote_server.py', read_only=True),
        dict(type='bind', source=str(RUNTIME / 'control'), target='/app/deploy/loadtest/control', read_only=True),
    ])
    return cfg


def open_site(args):
    if args.server_ip == 'auto':
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((ipv4(args.client_ip), 18080))
            args.server_ip = probe.getsockname()[0]
    ipv4(args.server_ip)
    ipv4(args.client_ip)
    if args.full_resources:
        require_stopped()
    if not (RUNTIME / 'env').exists():
        raise RuntimeError('请先执行原有 loadtest.sh prepare 和 up')
    # Refuse to replace networking/resource configuration during an active run.
    import fcntl
    with (RUNTIME / 'run.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        base = run(['docker', 'compose', '--project-name', PROJECT, '--profile', 'tools', '--env-file', str(RUNTIME / 'env'),
                    '-f', str(DIR / 'compose.yml'), 'config', '--format', 'json'],
                   text=True, capture_output=True)
        key = secrets.token_hex(32)
        cfg = make_remote_config(json.loads(base.stdout), args.server_ip, args.client_ip, key, args.full_resources)
        if CONFIG.exists():
            backup = RUNTIME / ('remote-compose-' + datetime.now().strftime('%Y%m%d-%H%M%S') + '.json')
            backup.write_bytes(CONFIG.read_bytes())
            backup.chmod(0o600)
        (RUNTIME / 'control').mkdir(mode=0o700, exist_ok=True)
        save(CONFIG, cfg)
        save(STATE, dict(server_ip=args.server_ip, client_ip=args.client_ip, key=key, full_resources=args.full_resources))
        dc('config', '--quiet')
        dc('up', '-d', '--wait', '--wait-timeout', '300', '--no-build', '--pull', 'never')
    print(f'测试入口：http://{args.server_ip}:18080；仅允许 {args.client_ip} 携带密钥访问。')
    print('CPU/内存限额：' + ('已取消' if args.full_resources else '保留原有限额'))
    run(['docker', 'inspect', 'physics_exam_loadtest-lt-web-1', 'physics_exam_loadtest-lt-db-1',
         'physics_exam_loadtest-lt-redis-1', '--format',
         '{{.Name}} NanoCpus={{.HostConfig.NanoCpus}} Memory={{.HostConfig.Memory}}'])
    print('如测试数据库因容器重建被清空，原报告仍保留。下一步执行 seed。')


def seed_remote(args):
    state = json.loads(STATE.read_text())
    if state['full_resources']:
        require_stopped()
    import fcntl
    with (RUNTIME / 'run.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Do not replace an active remote fixture while Windows is using it.
        current = RUNTIME / 'control/fixture.json'
        if current.exists():
            old = json.loads(current.read_text())
            check = dc('exec', '-T', 'lt-web', 'python', '-c',
                       "from config import DB_CONFIG; import mysql.connector; c=mysql.connector.connect(**DB_CONFIG); "
                       "q=c.cursor(); q.execute('SELECT end_time>CURRENT_TIMESTAMP AND start_time<=CURRENT_TIMESTAMP FROM exams WHERE id=%s',(" + str(int(old['exams'][0])) + ",)); "
                       "r=q.fetchone(); print(int(bool(r and r[0]))); q.close(); c.close()", capture=True)
            if check.stdout.strip().endswith('1'):
                raise RuntimeError('上一场远程测试尚未到期，请等它结束后再 seed')
        result = dc('exec', '-T', 'lt-web', 'python', '/app/deploy/loadtest/seed.py',
                    '--users', str(args.users), '--seconds', str(args.seconds), capture=True)
        fixture = json.loads(next(line[10:] for line in result.stdout.splitlines() if line.startswith('LT_RESULT=')))
        fixture.update(run_id=secrets.token_hex(24), seconds=args.seconds)
        # Prepare a future exam. Actual timing starts when Windows presses run.
        pending = """import sys
from datetime import datetime,timedelta
import mysql.connector
from config import DB_CONFIG
exam=int(sys.argv[1]); c=mysql.connector.connect(**DB_CONFIG); q=c.cursor()
try:
 start=datetime.now()+timedelta(days=1); end=start+timedelta(hours=1)
 q.execute('UPDATE exams SET start_time=%s,end_time=%s WHERE id=%s',(start,end,exam))
 q.execute('UPDATE exam_batches SET start_time=%s,end_time=%s WHERE exam_id=%s',(start,end,exam)); c.commit()
finally:q.close();c.close()
"""
        dc('exec', '-T', 'lt-web', 'python', '-c', pending, str(fixture['exams'][0]))
        save(current, fixture)
        save(RUNTIME / 'fixture.json', fixture)
        env = dict(line.split('=', 1) for line in (RUNTIME / 'env').read_text().splitlines() if '=' in line)
        client = dict(host='http://' + state['server_ip'] + ':18080', key=state['key'],
                      run_id=fixture['run_id'], prefix=fixture['prefix'], users=args.users,
                      seconds=args.seconds, password=env['LT_ACCOUNT_PASSWORD'])
        export = ROOT / 'loadtest-windows-run.json'
        save(export, client)
        export.chmod(0o644)  # Only synthetic credentials, never DB/root passwords.
    print('准备完成。将此文件传回Windows：' + str(export))
    print('考试尚未计时；Windows启动时才开始。每轮 seed 后需换用新配置文件。')


def require_previous_finished():
    current = RUNTIME / 'control/fixture.json'
    if not current.exists():
        return
    exam = int(json.loads(current.read_text())['exams'][0])
    query = """import sys,mysql.connector
from config import DB_CONFIG
c=mysql.connector.connect(**DB_CONFIG);q=c.cursor();exam=int(sys.argv[1])
try:
 q.execute('SELECT start_time<=CURRENT_TIMESTAMP AND end_time>CURRENT_TIMESTAMP FROM exams WHERE id=%s',(exam,));r=q.fetchone();active=bool(r and r[0])
 q.execute('SELECT COUNT(DISTINCT u.user_id) FROM exam_user_questions u LEFT JOIN exam_grading_done d ON d.exam_id=u.exam_id AND d.user_id=u.user_id WHERE u.exam_id=%s AND d.user_id IS NULL',(exam,))
 print('LT_IDLE='+str(int(not active and q.fetchone()[0]==0)))
finally:q.close();c.close()
"""
    result = dc('exec', '-T', 'lt-web', 'python', '-c', query, str(exam), capture=True)
    if 'LT_IDLE=1' not in result.stdout.splitlines():
        raise RuntimeError('上一场仍在考试或后台判分，请等 report 中 graded=entered 后再切换')


def configure_cluster():
    from nginx_cluster import NGINX_IMAGE, make_cluster_config, nginx_config
    require_stopped()
    state = json.loads(STATE.read_text())
    if not state.get('full_resources'):
        raise RuntimeError('请先按说明开启 full-resources 远程测试模式')
    if state.get('topology') == 'nginx4':
        print('已经是Nginx+4Web模式。')
        dc('ps')
        return
    run(['docker', 'image', 'inspect', NGINX_IMAGE], capture_output=True)
    import fcntl
    with (RUNTIME / 'run.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require_previous_finished()
        backup = RUNTIME / 'remote-compose.single.json'
        state_backup = RUNTIME / 'remote-state.single.json'
        backup.write_bytes(CONFIG.read_bytes())
        backup.chmod(0o600)
        state_backup.write_bytes(STATE.read_bytes())
        state_backup.chmod(0o600)
        base = json.loads(CONFIG.read_text())
        config = make_cluster_config(base, RUNTIME, state['client_ip'], state['key'])
        folder = RUNTIME / 'nginx'
        folder.mkdir(mode=0o700, exist_ok=True)
        target = folder / 'nginx.conf'
        target.write_text(nginx_config(state['client_ip'], state['key']), encoding='utf-8')
        target.chmod(0o600)
        # Validate syntax in a throwaway offline container before changing the
        # running topology. Dummy hosts are only for this syntax check.
        check = ['docker', 'run', '--rm', '--pull', 'never', '--network', 'none', '--entrypoint', 'nginx',
                 '--mount', 'type=bind,source=' + str(target) + ',target=/etc/nginx/nginx.conf,readonly']
        for name in ('lt-web', 'lt-web2', 'lt-web3', 'lt-web4', 'lt-grader'):
            check.extend(['--add-host', name + ':127.0.0.1'])
        run([*check, NGINX_IMAGE, '-t'])
        save(CONFIG, config)
        dc('config', '--quiet')
        # Then verify the real backends and Docker DNS after all nodes are healthy.
        dc('up', '-d', '--wait', '--wait-timeout', '300', '--no-build', '--pull', 'never')
        dc('exec', '-T', 'lt-nginx', 'nginx', '-t')
        state['topology'] = 'nginx4'
        save(STATE, state)
    print('Nginx+4Web已启动；单独判分节点负责初始化和判分。测试入口不变。')
    print('每个Web 16线程/16连接，判分节点2线程/4连接，总应用连接池上限68。')
    dc('ps')


def restore_single():
    # Only the fixed isolated project is changed. Production is never started here.
    require_stopped()
    import fcntl
    with (RUNTIME / 'run.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        backup = RUNTIME / 'remote-compose.single.json'
        state_backup = RUNTIME / 'remote-state.single.json'
        if not backup.exists() or not state_backup.exists():
            raise RuntimeError('没有找到单Web配置备份')
        CONFIG.write_bytes(backup.read_bytes())
        STATE.write_bytes(state_backup.read_bytes())
        dc('up', '-d', '--wait', '--wait-timeout', '300', '--no-build', '--pull', 'never', '--remove-orphans')
    print('已恢复隔离环境的单Web模式；正式站点未改动。')


def save_logs():
    services = json.loads(CONFIG.read_text())['services']
    names = ['lt-web']
    if 'lt-nginx' in services:
        names = ['lt-nginx', 'lt-web', 'lt-web2', 'lt-web3', 'lt-web4', 'lt-grader']
    result = dc('logs', '--since', '30m', '--no-color', *names, capture=True)
    path = ROOT / 'loadtest-remote-latest.log'
    path.write_text(result.stdout + result.stderr, encoding='utf-8')
    path.chmod(0o644)
    print('已导出最近30分钟日志：' + str(path))


def refresh_nginx():
    from nginx_cluster import nginx_config
    require_stopped()
    state = json.loads(STATE.read_text())
    if state.get('topology') != 'nginx4':
        raise RuntimeError('此命令只更新现有Nginx+4Web测试环境')
    import fcntl
    with (RUNTIME / 'run.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require_previous_finished()
        target = RUNTIME / 'nginx/nginx.conf'
        original = target.read_bytes()
        backup = target.with_name('nginx-' + datetime.now().strftime('%Y%m%d-%H%M%S') + '.conf')
        backup.write_bytes(original)
        backup.chmod(0o600)
        # Keep the existing bind-mounted inode so Nginx sees the new contents.
        target.write_text(nginx_config(state['client_ip'], state['key']), encoding='utf-8')
        try:
            dc('exec', '-T', 'lt-nginx', 'nginx', '-t')
            dc('exec', '-T', 'lt-nginx', 'nginx', '-s', 'reload')
        except Exception:
            target.write_bytes(original)
            raise
    print('已热更新测试Nginx：启用文本压缩和传输诊断；数据库和Web容器未重建。')
    verify_static()


def verify_static():
    import time
    command = ('wget -S -O /dev/null --header="X-Loadtest-Key:$LT_REMOTE_KEY" '
               '--header="Accept-Encoding: gzip" '
               'http://127.0.0.1/static/vendor/mathjax-3.2.2/es5/tex-mml-chtml.js')
    for _ in range(10):
        result = dc('exec', '-T', 'lt-nginx', 'sh', '-c', command, capture=True)
        headers = result.stdout + result.stderr
        if 'content-encoding: gzip' in headers.lower():
            print('MathJax响应头检查通过：Content-Encoding: gzip')
            return
        time.sleep(0.3)
    raise RuntimeError('未检测到MathJax压缩响应，请保留终端输出并执行 logs')


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('open')
    p.add_argument('--server-ip', default='auto')
    p.add_argument('--client-ip', default='10.128.201.85')
    p.add_argument('--full-resources', action='store_true')
    p = sub.add_parser('seed')
    p.add_argument('--users', type=int, default=100)
    p.add_argument('--seconds', type=int, default=600)
    sub.add_parser('report')
    sub.add_parser('stop')
    sub.add_parser('status')
    sub.add_parser('nginx4')
    sub.add_parser('single-web')
    sub.add_parser('logs')
    sub.add_parser('monitor')
    sub.add_parser('refresh-nginx')
    sub.add_parser('verify-static')
    args = parser.parse_args()
    if args.command == 'open':
        open_site(args)
    elif args.command == 'seed':
        if not 1 <= args.users <= 1000 or not 300 <= args.seconds <= 3600:
            parser.error('人数1～1000，时长300～3600秒')
        seed_remote(args)
    elif args.command == 'report':
        fixture = json.loads((RUNTIME / 'fixture.json').read_text())
        dc('exec', '-T', 'lt-web', 'python', '/app/deploy/loadtest/seed.py', '--report', *map(str, fixture['exams']))
    elif args.command == 'stop':
        dc('down', '--remove-orphans')
        print('只停止了隔离环境；测试库已释放，报告保留。')
    elif args.command == 'status':
        dc('ps')
    elif args.command == 'nginx4':
        configure_cluster()
    elif args.command == 'single-web':
        restore_single()
    elif args.command == 'logs':
        save_logs()
    elif args.command == 'monitor':
        dc('stats')
    elif args.command == 'refresh-nginx':
        refresh_nginx()
    elif args.command == 'verify-static':
        verify_static()


if __name__ == '__main__':
    if sys.platform != 'linux':
        raise SystemExit('此脚本只在Linux服务器运行；Windows请用 remote_client.py')
    if os.geteuid() != 0:
        raise SystemExit('请用 sudo python3 运行')
    try:
        main()
    except (ValueError, RuntimeError, FileNotFoundError, BlockingIOError) as error:
        raise SystemExit(str(error))
    except KeyboardInterrupt:
        raise SystemExit(130)
