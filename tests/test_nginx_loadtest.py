import copy
import importlib.util
import os
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch

from flask import Flask, jsonify, session

DIR = Path(__file__).parents[1] / 'deploy/loadtest'


def load(name):
    spec = importlib.util.spec_from_file_location('nginx_test_' + name, DIR / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class NginxTopologyTests(unittest.TestCase):
    def setUp(self):
        self.module = load('nginx_cluster')
        self.key = 'a' * 64
        self.base = dict(services={
            'lt-db': dict(image='mysql:8.0', networks={'isolated': None}, tmpfs=['/var/lib/mysql']),
            'lt-redis': dict(image='redis:7-alpine', networks={'isolated': None}),
            'lt-web': dict(image='physics-web:loadtest-isolated',
                environment=dict(MYSQL_HOST='lt-db', MYSQL_DATABASE='physics_loadtest', SECRET_KEY='same-secret',
                                 REDIS_URL='redis://lt-redis:6379/0'),
                ports=[dict(target=5000, published='18080', host_ip='10.59.63.128', protocol='tcp')],
                networks={'isolated': None, 'ingress': None}, volumes=[],
                depends_on={'lt-db': dict(condition='service_healthy'), 'lt-redis': dict(condition='service_started')})},
            networks=dict(isolated=dict(internal=True), ingress=dict(driver='bridge')))

    def build(self):
        return self.module.make_cluster_config(self.base, Path('/test/runtime'), '10.128.201.85', self.key)

    def test_only_nginx_publishes_port_and_database_settings_are_unchanged(self):
        before = copy.deepcopy(self.base)
        cfg = self.build()
        self.assertEqual(self.base, before)
        self.assertEqual(cfg['services']['lt-db'], before['services']['lt-db'])
        self.assertEqual(cfg['services']['lt-redis'], before['services']['lt-redis'])
        self.assertEqual([n for n, service in cfg['services'].items() if 'ports' in service], ['lt-nginx'])
        port = cfg['services']['lt-nginx']['ports'][0]
        self.assertEqual((port['host_ip'], port['published'], port['target']), ('10.59.63.128', '18080', 80))
        for name in (*self.module.WEB_NAMES, 'lt-grader'):
            self.assertEqual(cfg['services'][name]['networks'], {'isolated': None})

    def test_exactly_one_grader_and_bounded_pool_budget(self):
        cfg = self.build()
        roles = [service.get('environment', {}).get('LT_ROLE') for service in cfg['services'].values()]
        self.assertEqual(roles.count('grader'), 1)
        self.assertEqual(roles.count('web'), 4)
        pools = 0
        for name in (*self.module.WEB_NAMES, 'lt-grader'):
            node = cfg['services'][name]
            pools += int(node['environment']['DB_POOL_SIZE'])
            self.assertEqual(node['environment']['SECRET_KEY'], 'same-secret')
            self.assertEqual(node['environment']['REDIS_URL'], 'redis://lt-redis:6379/0')
            self.assertTrue(any(v['source'] == 'remote_static' for v in node['volumes']))
            if name != 'lt-grader':
                self.assertEqual(node['environment']['RUN_DB_MIGRATIONS'], 'false')
                self.assertEqual(node['depends_on']['lt-grader']['condition'], 'service_healthy')
        self.assertEqual(pools, 68)

    def test_nginx_checks_access_before_static_and_does_not_replay_posts(self):
        config = self.module.nginx_config('10.128.201.85', self.key)
        self.assertIn('least_conn;', config)
        for name in self.module.WEB_NAMES:
            self.assertIn('server ' + name + ':5000;', config)
        self.assertIn('proxy_next_upstream off;', config)
        self.assertIn('proxy_set_header X-Forwarded-For $remote_addr;', config)
        self.assertIn('location ^~ /__loadtest__/ { proxy_pass http://exam_control; }', config)
        self.assertLess(config.index('if ($allowed_key = 0)'), config.index('location /static/'))
        self.assertIn('alias /srv/static/;', config)
        self.assertIn('alias /srv/static/images/;', config)
        with self.assertRaises(ValueError):
            self.module.nginx_config('10.128.201.85', 'bad"; return 200;')

    def test_rejects_production_or_already_expanded_topology(self):
        self.base['services']['lt-web']['environment']['MYSQL_DATABASE'] = 'physics_new3'
        with self.assertRaises(ValueError):
            self.build()
        self.base['services']['lt-web']['environment']['MYSQL_DATABASE'] = 'physics_loadtest'
        self.base['services']['production'] = {}
        with self.assertRaises(ValueError):
            self.build()

    def controller_context(self, folder, dc):
        control = load('remote_control')
        runtime = Path(folder) / 'runtime'
        runtime.mkdir()
        config = runtime / 'remote-compose.json'
        state = runtime / 'remote-state.json'
        config.write_text(json.dumps(self.base))
        state.write_text(json.dumps(dict(full_resources=True, client_ip='10.128.201.85', key=self.key)))
        fake_fcntl = SimpleNamespace(flock=Mock(), LOCK_EX=2, LOCK_NB=4)
        modules = patch.dict(sys.modules, {'nginx_cluster': self.module, 'fcntl': fake_fcntl})
        paths = patch.multiple(control, RUNTIME=runtime, CONFIG=config, STATE=state,
                               dc=dc, run=Mock(), require_stopped=Mock(), require_previous_finished=Mock())
        return control, config, state, modules, paths

    def test_controller_saves_backups_and_single_web_rollback_restores_them(self):
        with tempfile.TemporaryDirectory() as folder:
            dc = Mock()
            control, config, state, modules, paths = self.controller_context(folder, dc)
            original = config.read_bytes()
            with modules, paths:
                control.configure_cluster()
                self.assertEqual(json.loads(state.read_text())['topology'], 'nginx4')
                self.assertIn('lt-nginx', json.loads(config.read_text())['services'])
                control.restore_single()
                control.require_previous_finished.assert_called_once()
            self.assertEqual(config.read_bytes(), original)
            self.assertIn('--remove-orphans', dc.call_args.args)

    def test_active_exam_prevents_topology_change(self):
        with tempfile.TemporaryDirectory() as folder:
            dc = Mock()
            control, config, state, modules, paths = self.controller_context(folder, dc)
            original = config.read_bytes()
            with modules, paths:
                control.require_previous_finished.side_effect = RuntimeError('still grading')
                with self.assertRaisesRegex(RuntimeError, 'still grading'):
                    control.configure_cluster()
            self.assertEqual(config.read_bytes(), original)
            self.assertFalse(dc.called)

    def test_refresh_keeps_database_config_and_restores_invalid_nginx_config(self):
        for invalid in (False, True):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as folder:
                dc = Mock()
                control, config, state, modules, paths = self.controller_context(folder, dc)
                original_compose = config.read_bytes()
                value = json.loads(state.read_text())
                value['topology'] = 'nginx4'
                state.write_text(json.dumps(value))
                target = Path(folder) / 'runtime/nginx/nginx.conf'
                target.parent.mkdir()
                target.write_bytes(b'previous configuration')
                if invalid:
                    dc.side_effect = RuntimeError('invalid config')
                with modules, paths, patch.object(control, 'verify_static') as verify:
                    if invalid:
                        with self.assertRaisesRegex(RuntimeError, 'invalid config'):
                            control.refresh_nginx()
                        self.assertEqual(target.read_bytes(), b'previous configuration')
                        verify.assert_not_called()
                    else:
                        control.refresh_nginx()
                        self.assertIn('gzip on;', target.read_text())
                        self.assertEqual(dc.call_count, 2)
                        verify.assert_called_once()
                self.assertEqual(config.read_bytes(), original_compose)

    def test_static_verification_checks_actual_compression_header(self):
        control = load('remote_control')
        result = SimpleNamespace(stdout='', stderr='Content-Encoding: gzip\n')
        with patch.object(control, 'dc', return_value=result) as dc:
            control.verify_static()
        self.assertIn('Accept-Encoding: gzip', dc.call_args.args[-1])
        self.assertIn('$LT_REMOTE_KEY', dc.call_args.args[-1])


class NodeRoleTests(unittest.TestCase):
    def run_role(self, role):
        module = load('remote_server')
        functions = ['initialize_database', 'ensure_user_columns', 'create_admin_user',
                     'repair_database', 'ensure_performance_indexes', 'get_db_connection',
                     'update_user_completion_status']
        app_module = SimpleNamespace(**{name: Mock() for name in functions})
        serve = Mock()
        start = Mock()
        with patch.object(module, 'create_test_app', return_value='test-app'), \
             patch.dict(os.environ, dict(LT_ROLE=role, WAITRESS_THREADS='16')), \
             patch.dict(sys.modules, {'app': app_module,
                    'start_server': SimpleNamespace(setup_logging=Mock()),
                    'waitress': SimpleNamespace(serve=serve),
                    'services.exam_auto_submit_service': SimpleNamespace(start_worker=start)}):
            module.main()
        return app_module, serve, start

    def test_web_does_not_migrate_or_start_grading(self):
        app, serve, start = self.run_role('web')
        app.initialize_database.assert_not_called()
        start.assert_not_called()
        self.assertEqual(serve.call_args.kwargs['threads'], 16)
        self.assertEqual(serve.call_args.kwargs['trusted_proxy_count'], 1)

    def test_grader_initializes_once_and_starts_one_scheduler(self):
        app, serve, start = self.run_role('grader')
        for name in ['initialize_database', 'ensure_user_columns', 'create_admin_user',
                     'repair_database', 'ensure_performance_indexes']:
            getattr(app, name).assert_called_once()
        start.assert_called_once()
        start.call_args.args[1](7, 9)
        app.update_user_completion_status.assert_called_once_with(7, 9)

    def app_for_node(self, name, role):
        app = Flask(name)
        app.secret_key = 'shared-signing-secret'

        @app.route('/set')
        def write():
            session['user_id'] = 7
            session['current_problem'] = dict(exam_id=9, token='same-redis-token')
            return 'saved'

        @app.route('/get')
        def read():
            return jsonify(dict(session))

        env = dict(LT_ISOLATED='1', MYSQL_HOST='lt-db', MYSQL_DATABASE='physics_loadtest',
                   REDIS_URL='redis://lt-redis:6379/0', LT_REMOTE_KEY='a' * 64,
                   LT_REMOTE_CLIENT_IP='10.128.201.85', LT_WORKER_NAME=name, LT_ROLE=role)
        module = load('remote_server')
        with patch.dict(os.environ, env), patch.dict(sys.modules, {
                'app': SimpleNamespace(app=app, get_db_connection=Mock()),
                'services.exam_auto_submit_service': SimpleNamespace(notify_schedule_changed=Mock())}):
            module.create_test_app()
        return app, env

    def test_session_cookie_survives_switching_between_web_nodes(self):
        first, env1 = self.app_for_node('web1', 'web')
        second, env2 = self.app_for_node('web2', 'web')
        with patch.dict(os.environ, env1):
            response = first.test_client().get('/set')
        cookie = response.headers['Set-Cookie'].split(';')[0]
        with patch.dict(os.environ, env2):
            response = second.test_client(use_cookies=False).get('/get', headers={'Cookie': cookie})
        self.assertEqual(response.json['user_id'], 7)
        self.assertEqual(response.json['current_problem']['token'], 'same-redis-token')
        self.assertEqual(response.headers['X-Loadtest-Backend'], 'web2')

    def test_web_refuses_direct_activation_and_wrong_peer(self):
        app, env = self.app_for_node('web1', 'web')
        with patch.dict(os.environ, env):
            client = app.test_client()
            self.assertEqual(client.post('/__loadtest__/start', json={'run_id': 'test'}).status_code, 404)
            response = client.get('/get', headers={'X-Loadtest-Key': 'a' * 64, 'X-Forwarded-For': '10.128.201.85'},
                                  environ_overrides={'REMOTE_ADDR': '10.128.201.86'})
            self.assertEqual(response.status_code, 403)
