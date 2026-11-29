"""Authenticated LAN access and start control for the isolated test image only."""
import hmac
import ipaddress
import json
import os
from pathlib import Path
import runpy
import sys
import time


def peer_allowed(peer, client_ip, supplied_key, expected_key):
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    if address.is_loopback:
        return True  # Container-local Docker health checks and shell readiness.
    return (str(address) == client_ip and bool(expected_key)
            and hmac.compare_digest(supplied_key or '', expected_key))


def activate_fixture(connect, fixture, run_id):
    """Idempotently start one prepared synthetic exam using the server clock."""
    from datetime import datetime, timedelta
    if not hmac.compare_digest(str(run_id), fixture['run_id']):
        raise ValueError('测试批次不匹配，请重新导出Windows配置')
    exam_id = int(fixture['exams'][0])
    conn = connect()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute('SELECT * FROM exams WHERE id=%s FOR UPDATE', (exam_id,))
        exam = cur.fetchone()
        if not exam or exam['name'] != fixture['prefix'] + '0':
            raise ValueError('拒绝启动非本次测试考试')
        now = datetime.now()
        if exam['start_time'] > now:
            start, end = now - timedelta(minutes=1), now + timedelta(seconds=fixture['seconds'] - 60)
            cur.execute('UPDATE exams SET start_time=%s,end_time=%s WHERE id=%s', (start, end, exam_id))
            cur.execute('UPDATE exam_batches SET start_time=%s,end_time=%s WHERE exam_id=%s', (start, end, exam_id))
        else:
            end = exam['end_time']
        if end <= now:
            raise ValueError('本次测试已结束，请在Linux重新准备虚拟学生')
        conn.commit()
        return dict(exam_id=exam_id, deadline=int(end.timestamp()), server_time=time.time())
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def create_test_app():
    assert os.getenv('LT_ISOLATED') == '1'
    assert os.getenv('MYSQL_HOST') == 'lt-db'
    assert os.getenv('MYSQL_DATABASE') == 'physics_loadtest'
    assert os.getenv('REDIS_URL') == 'redis://lt-redis:6379/0'
    assert len(os.environ.get('LT_REMOTE_KEY', '')) >= 32
    sys.path.insert(0, '/app')
    from app import app, get_db_connection
    from flask import jsonify, request
    from services.exam_auto_submit_service import notify_schedule_changed

    @app.before_request
    def isolated_gate():
        if not peer_allowed(request.remote_addr, os.environ['LT_REMOTE_CLIENT_IP'],
                            request.headers.get('X-Loadtest-Key'), os.environ['LT_REMOTE_KEY']):
            return jsonify(error='仅允许指定的压测电脑和测试密钥访问'), 403
        if request.path == '/__loadtest__/identity':
            return jsonify(instance='physics-loadtest-isolated', server_time=time.time())
        if request.path == '/__loadtest__/start':
            if os.getenv('LT_ROLE') == 'web':
                return jsonify(error='测试启动必须经过判分控制节点'), 404
            if request.method != 'POST':
                return jsonify(error='Use POST'), 405
            try:
                fixture = json.loads(Path('/app/deploy/loadtest/control/fixture.json').read_text())
                result = activate_fixture(get_db_connection, fixture, (request.get_json(silent=True) or {}).get('run_id'))
                notify_schedule_changed()
                return jsonify(result)
            except (ValueError, FileNotFoundError) as error:
                return jsonify(error=str(error)), 400

    @app.after_request
    def identify_backend(response):
        response.headers['X-Loadtest-Backend'] = os.getenv('LT_WORKER_NAME', 'single')
        return response

    return app


def main():
    app = create_test_app()
    role = os.getenv('LT_ROLE', 'single')
    if role == 'single':
        runpy.run_path('/app/start_server.py', run_name='__main__')
        return
    if role not in ('web', 'grader'):
        raise RuntimeError('Unknown isolated node role')
    from start_server import setup_logging
    setup_logging(5000)
    if role == 'grader':
        # Only this node migrates schema and schedules grading. Web replicas never
        # start a grading worker, preventing multiplied deadline processing.
        from app import (initialize_database, ensure_user_columns, create_admin_user,
                         repair_database, ensure_performance_indexes,
                         get_db_connection, update_user_completion_status)
        initialize_database()
        ensure_user_columns()
        create_admin_user()
        repair_database()
        ensure_performance_indexes()
        from services.exam_auto_submit_service import start_worker
        start_worker(get_db_connection, lambda user, exam: update_user_completion_status(user, exam),
                     pause_seconds=int(os.getenv('AUTO_GRADING_PAUSE_MS', '250')) / 1000)
    print('Isolated node ready: role=' + role + ', name=' + os.getenv('LT_WORKER_NAME', role), flush=True)
    from waitress import serve
    # No backend has a published port. Only the isolated Nginx can reach these
    # sockets from the campus network; it replaces all forwarded IP headers.
    serve(app, host='0.0.0.0', port=5000,
          threads=int(os.environ.get('WAITRESS_THREADS', '16')),
          connection_limit=2000, channel_timeout=120, asyncore_use_poll=True,
          trusted_proxy='*', trusted_proxy_count=1,
          trusted_proxy_headers={'x-forwarded-for', 'x-forwarded-proto', 'x-forwarded-host'})


if __name__ == '__main__':
    main()
