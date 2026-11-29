"""Offline deployment checks: no Docker, production databases or network access."""
import copy
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

DIR = Path(__file__).parents[1] / 'deploy/production'


def load(name):
    spec = importlib.util.spec_from_file_location('production_test_' + name, DIR / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProductionDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.cluster = load('cluster')
        self.web = dict(Config=dict(Env=['SECRET_KEY=original-secret', 'MYSQL_DATABASE=physics_new3',
            'MYSQL_PASSWORD=original-password', 'SEB_INTEGRATION_ENABLED=true',
            'REDIS_URL=redis://:password@redis:6379/2']),
            NetworkSettings=dict(Networks={'physics_project_default': {}}),
            Mounts=[dict(Type='volume', Name='original-images', Destination='/app/static/images'),
                    dict(Type='volume', Name='original-avatars', Destination='/app/static/avatars')])
        self.db = copy.deepcopy(self.web)
        self.redis = copy.deepcopy(self.web)

    def config(self, port=18081):
        return self.cluster.make_config(self.web, self.db, self.redis, 'physics-web:prod-tested', Path('/runtime'), port)

    def test_reuses_original_credentials_uploads_and_external_network(self):
        before = copy.deepcopy(self.web)
        cfg = self.config()
        self.assertEqual(self.web, before)
        self.assertEqual(set(cfg['services']), {'nginx', 'grader', 'web1', 'web2', 'web3', 'web4'})
        self.assertNotIn('db', cfg['services'])
        self.assertNotIn('redis', cfg['services'])
        self.assertEqual(cfg['volumes']['images'], dict(external=True, name='original-images'))
        self.assertTrue(cfg['networks']['production']['external'])
        for name in ('grader', 'web1', 'web2', 'web3', 'web4'):
            env = cfg['services'][name]['environment']
            self.assertEqual(env['SECRET_KEY'], 'original-secret')
            self.assertEqual(env['MYSQL_PASSWORD'], 'original-password')
            self.assertEqual(env['SEB_INTEGRATION_ENABLED'], 'true')
            self.assertEqual(env['REDIS_URL'], 'redis://:password@physics_redis:6379/2')
            self.assertNotIn('ports', cfg['services'][name])
        self.assertEqual(sum(int(cfg['services'][name]['environment']['DB_POOL_SIZE'])
                             for name in ('grader', 'web1', 'web2', 'web3', 'web4')), 68)

    def test_staging_port_is_loopback_and_cutover_restores_original_port(self):
        self.assertEqual(self.config()['services']['nginx']['ports'][0]['host_ip'], '127.0.0.1')
        port = self.config(80)['services']['nginx']['ports'][0]
        self.assertEqual((port['host_ip'], port['published']), ('0.0.0.0', '80'))

    def test_rejects_test_database_ambiguous_network_and_wrong_upload_mount(self):
        for case in ('test', 'network', 'mount'):
            with self.subTest(case=case):
                self.setUp()
                if case == 'test':
                    self.web['Config']['Env'].append('LT_ISOLATED=1')
                elif case == 'network':
                    for obj in (self.web, self.db, self.redis):
                        obj['NetworkSettings']['Networks']['extra'] = {}
                else:
                    self.web['Mounts'][0]['Type'] = 'bind'
                with self.assertRaises(ValueError):
                    self.config()

    def test_admin_schedule_notifications_stay_with_only_grader(self):
        cfg = self.config()
        roles = [node.get('environment', {}).get('PRODUCTION_ROLE') for node in cfg['services'].values()]
        self.assertEqual(roles.count('grader'), 1)
        nginx = self.cluster.nginx_config()
        self.assertIn('location ^~ /admin/ { proxy_pass http://management; }', nginx)
        self.assertIn('location = /admin { proxy_pass http://management; }', nginx)
        self.assertIn('location / { proxy_pass http://answers; }', nginx)
        self.assertIn('proxy_next_upstream off;', nginx)
        self.assertNotIn('allowed_key', nginx)
        self.assertIn('location ^~ /__loadtest__/ { return 404; }', nginx)

    def test_failed_staging_check_rolls_back_before_public_port_switch(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(sys.modules, {'cluster': self.cluster}):
            control = load('manage')
            state, config = Path(folder) / 'state.json', Path(folder) / 'compose.json'
            state.write_text(json.dumps(dict(phase='prepared', counts={})))
            config.write_text(json.dumps(self.config()))
            with patch.multiple(control, STATE=state, CONFIG=config,
                    inspect=Mock(return_value=dict(State=dict(Running=False))),
                    dc=Mock(), http_check=Mock(side_effect=RuntimeError('unhealthy')),
                    rollback=Mock()):
                with self.assertRaisesRegex(RuntimeError, 'unhealthy'):
                    control.deploy()
                control.rollback.assert_called_once()
                self.assertEqual(control.dc.call_count, 1)
                self.assertEqual(json.loads(config.read_text())['services']['nginx']['ports'][0]['published'], '18081')

    def test_only_grader_starts_scheduler_and_database_initialization(self):
        import os
        names = ['initialize_database', 'ensure_user_columns', 'create_admin_user',
                 'repair_database', 'ensure_performance_indexes', 'get_db_connection',
                 'update_user_completion_status']
        for role in ('web', 'grader'):
            app = SimpleNamespace(app='application', **{name: Mock() for name in names})
            start = Mock()
            with patch.dict(os.environ, {'PRODUCTION_ROLE': role, 'MYSQL_DATABASE': 'physics_new3',
                    'INSTANCE_ID': 'production-' + role, 'WAITRESS_THREADS': '16'}, clear=True), \
                 patch.dict(sys.modules, {'app': app, 'start_server': SimpleNamespace(setup_logging=Mock()),
                     'extensions': SimpleNamespace(redis_client=Mock()),
                     'waitress': SimpleNamespace(serve=Mock()),
                     'services.exam_auto_submit_service': SimpleNamespace(start_worker=start)}), \
                 patch('os.chdir'), patch.object(Path, 'is_dir', return_value=False):
                server = load('server')
                server.main()
            self.assertEqual(start.call_count, int(role == 'grader'))
            self.assertEqual(app.initialize_database.call_count, int(role == 'grader'))


if __name__ == '__main__':
    unittest.main()
