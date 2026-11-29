import importlib.util
import json
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import Mock, patch

import test_exam_arrangement_routes as fixture

ROOT = Path(__file__).parents[1]
DIR = ROOT / 'deploy/loadtest'


def load(name):
    spec = importlib.util.spec_from_file_location('remote_test_' + name, DIR / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    if name == 'remote_client':
        with patch.dict(sys.modules, {'protocol': load('protocol')}):
            spec.loader.exec_module(module)
    else:
        spec.loader.exec_module(module)
    return module


class RemoteBoundaryTests(unittest.TestCase):
    def test_remote_target_requires_literal_ipv4_and_test_port(self):
        validate = load('protocol').validate_remote_host
        self.assertEqual(validate('http://10.1.2.3:18080/'), 'http://10.1.2.3:18080')
        for host in ['http://10.1.2.3', 'http://10.1.2.3:80', 'https://10.1.2.3:18080',
                     'http://127.0.0.1:18080', 'http://localhost:18080', 'http://0.0.0.0:18080',
                     'http://224.1.1.1:18080', 'http://x:y@10.1.2.3:18080',
                     'http://10.1.2.3:18080/dashboard', 'http://10.1.2.3:18080?x=y']:
            with self.subTest(host=host), self.assertRaises(ValueError):
                validate(host)

    def test_only_selected_peer_with_key_can_access_from_lan(self):
        allowed = load('remote_server').peer_allowed
        key = 'a' * 64
        self.assertTrue(allowed('10.128.201.85', '10.128.201.85', key, key))
        self.assertTrue(allowed('127.0.0.1', '10.128.201.85', None, key))
        for peer, provided in [('10.128.201.86', key), ('10.128.201.85', 'bad'),
                               ('10.128.201.85', None), ('not-an-ip', key)]:
            self.assertFalse(allowed(peer, '10.128.201.85', provided, key))

    def test_generated_compose_keeps_database_internal_and_removes_only_test_limits(self):
        control = load('remote_control')
        services = {name: dict(cpus=2, cpu_shares=128, mem_limit='2g', memswap_limit='2g',
                               networks={'isolated': None}, environment={})
                    for name in ['lt-db', 'lt-redis', 'lt-web', 'lt-load']}
        services['lt-web']['environment'] = dict(MYSQL_HOST='lt-db', MYSQL_DATABASE='physics_loadtest')
        base = dict(services=services, networks={'isolated': {'internal': True}})
        before = json.dumps(base)
        cfg = control.make_remote_config(base, '10.1.2.3', '10.128.201.85', 'k' * 64, True)
        self.assertEqual(json.dumps(base), before)
        self.assertNotIn('lt-load', cfg['services'])
        for name, service in cfg['services'].items():
            self.assertNotIn('cpus', service)
            self.assertNotIn('mem_limit', service)
            if name != 'lt-web':
                self.assertNotIn('ports', service)
                self.assertNotIn('ingress', service['networks'])
        self.assertTrue(cfg['networks']['isolated']['internal'])
        self.assertEqual(cfg['services']['lt-web']['ports'][0]['published'], '18080')
        self.assertEqual(cfg['services']['lt-web']['ports'][0]['host_ip'], '10.1.2.3')
        self.assertEqual(cfg['services']['lt-web']['environment']['TRUST_PROXY_HEADERS'], 'false')
        limited = control.make_remote_config(base, '10.1.2.3', '10.128.201.85', 'k' * 64)
        self.assertEqual(limited['services']['lt-web']['cpus'], 2)

    def test_unlimited_mode_refuses_running_production_containers(self):
        control = load('remote_control')
        with patch.object(control, 'run', return_value=Mock(stdout='true\n')):
            with self.assertRaisesRegex(RuntimeError, '先停止正式容器'):
                control.require_stopped()
        with patch.object(control, 'run', return_value=Mock(stdout='false\n')) as inspect:
            control.require_stopped()
            self.assertEqual(inspect.call_count, 3)

    def test_client_refuses_redirect_before_sending_credentials(self):
        client = load('remote_client')
        with self.assertRaisesRegex(RuntimeError, '重定向'):
            client.NoRedirect().redirect_request(None, None, None, None, None, None)

    def test_failure_report_preserves_status_and_server_reason(self):
        describe = load('protocol').failure_description
        response = Mock(status_code=403)
        response.json.return_value = dict(message='考试已结束')
        self.assertIn('HTTP 403; 考试已结束', describe(response, 'save'))
        response.json.side_effect = ValueError()
        self.assertIn('响应不是JSON', describe(response, 'save'))


class RemoteActivationTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript('''
          CREATE TABLE exams(id INT,name TEXT,start_time TEXT,end_time TEXT);
          CREATE TABLE exam_batches(exam_id INT,start_time TEXT,end_time TEXT);
        ''')
        future = datetime.now() + timedelta(days=1)
        self.db.execute('INSERT INTO exams VALUES(9,?,?,?)', ('lt_1234567890_0', future, future + timedelta(hours=1)))
        self.db.execute('INSERT INTO exam_batches VALUES(9,?,?)', (future, future + timedelta(hours=1)))
        self.db.commit()
        self.config = dict(exams=[9], prefix='lt_1234567890_', run_id='one-run', seconds=600)
        self.activate = load('remote_server').activate_fixture
        self.connect = lambda: fixture.Connection(self.db)

    def test_exam_clock_starts_on_activation_and_repeat_is_idempotent(self):
        first = self.activate(self.connect, self.config, 'one-run')
        self.assertLessEqual(abs(first['deadline'] - (datetime.now().timestamp() + 540)), 2)
        second = self.activate(self.connect, self.config, 'one-run')
        self.assertEqual(first['deadline'], second['deadline'])
        row = self.db.execute('SELECT end_time FROM exam_batches').fetchone()
        self.assertEqual(int(datetime.fromisoformat(row[0]).timestamp()), first['deadline'])

    def test_wrong_run_or_non_synthetic_exam_is_not_started(self):
        with self.assertRaisesRegex(ValueError, '批次不匹配'):
            self.activate(self.connect, self.config, 'wrong-run')
        self.db.execute("UPDATE exams SET name='formal exam'")
        self.db.commit()
        with self.assertRaisesRegex(ValueError, '非本次测试'):
            self.activate(self.connect, self.config, 'one-run')
        self.assertGreater(datetime.fromisoformat(self.db.execute('SELECT start_time FROM exams').fetchone()[0]), datetime.now())

    def test_expired_fixture_cannot_be_reopened(self):
        past = datetime.now() - timedelta(hours=1)
        self.db.execute('UPDATE exams SET start_time=?,end_time=?', (past, past))
        self.db.commit()
        with self.assertRaisesRegex(ValueError, '已结束'):
            self.activate(self.connect, self.config, 'one-run')
