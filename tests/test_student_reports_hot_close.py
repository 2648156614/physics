import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location('report_close_test_' + name, ROOT / 'deploy/production' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ReportHotCloseTests(unittest.TestCase):
    def test_only_report_locations_change_and_proxy_headers_stay_inherited(self):
        module, cluster = load('close_student_reports'), load('cluster')
        original = cluster.nginx_config()
        changed = module.patched_config(original)
        self.assertEqual(module.patched_config(changed), changed)
        for path in module.PATHS:
            self.assertIn('location = ' + path + ' {', changed)
        for line in original.splitlines():
            if 'location / {' not in line:
                self.assertIn(line, changed)
        # No child location receives a partial proxy_set_header override.
        child = changed.split('        location / {')[1]
        self.assertNotIn('proxy_set_header', child)
        self.assertIn('proxy_set_header Accept-Encoding "";', changed)
        self.assertIn('location ^~ /admin/ { proxy_pass http://management; }', changed)
        self.assertIn('proxy_pass http://answers;', child)
        self.assertIn('a[href="/history"]', child)
        self.assertIn('a[href="/student/answer-details"]', child)
        self.assertIn(module.ANSWER_RULE, child)

    def test_upgrade_previous_hot_patch_adds_only_wrong_answer_hiding(self):
        module, cluster = load('close_student_reports'), load('cluster')
        current = module.patched_config(cluster.nginx_config())
        old = current.replace(module.ANSWER_RULE, '')
        self.assertEqual(module.patched_config(old), current)

    def test_unexpected_configuration_is_not_overwritten(self):
        module = load('close_student_reports')
        with self.assertRaises(RuntimeError):
            module.patched_config('a custom nginx configuration')

    def test_invalid_nginx_config_restores_file_without_reload(self):
        module, cluster = load('close_student_reports'), load('cluster')
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            (runtime / 'state.json').write_text(json.dumps(dict(phase='deployed')))
            target = runtime / 'nginx.conf'
            original = cluster.nginx_config().encode()
            target.write_bytes(original)
            nginx = Mock(side_effect=RuntimeError('invalid module'))
            with patch.object(module, 'RUNTIME', runtime), patch.object(module, 'nginx', nginx):
                with self.assertRaisesRegex(RuntimeError, 'invalid module'):
                    module.apply()
            self.assertEqual(target.read_bytes(), original)
            nginx.assert_called_once_with('-t')

    def test_failed_post_reload_checks_restore_original_configuration(self):
        module, cluster = load('close_student_reports'), load('cluster')
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            (runtime / 'state.json').write_text(json.dumps(dict(phase='deployed')))
            target = runtime / 'nginx.conf'
            original = cluster.nginx_config().encode()
            target.write_bytes(original)
            with patch.object(module, 'RUNTIME', runtime), patch.object(module, 'nginx') as nginx, \
                 patch.object(module, 'verify', side_effect=RuntimeError('HTTP check failed')), patch.object(module.time, 'sleep'):
                with self.assertRaisesRegex(RuntimeError, 'HTTP check failed'):
                    module.apply()
            self.assertEqual(target.read_bytes(), original)
            self.assertEqual(nginx.call_count, 4)

    def test_success_uses_only_nginx_validation_and_reload_and_keeps_backup(self):
        module, cluster = load('close_student_reports'), load('cluster')
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            (runtime / 'state.json').write_text(json.dumps(dict(phase='deployed')))
            target = runtime / 'nginx.conf'
            target.write_text(cluster.nginx_config())
            with patch.object(module, 'RUNTIME', runtime), patch.object(module, 'nginx') as nginx, patch.object(module, 'verify'):
                module.apply()
                self.assertEqual([call.args for call in nginx.call_args_list], [('-t',), ('-s', 'reload')])
                meta = json.loads((runtime / 'student-reports-close.json').read_text())
                self.assertEqual(Path(meta['backup']).read_text(), cluster.nginx_config())
                module.restore()
                self.assertEqual(target.read_text(), cluster.nginx_config())


if __name__ == '__main__':
    unittest.main()
