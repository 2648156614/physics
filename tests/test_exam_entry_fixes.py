import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from services.numeric_submission_service import parse_answer, parse_time, FLOAT_MAX
from services.mysql_connection_pool import MySQLConnectionPool


class ExamEntryFixTests(unittest.TestCase):
    def test_slow_request_logs_location_without_answer_or_query(self):
        from flask import Flask
        from services.exam_request_diagnostics import install
        app = Flask('diagnostic-test')
        install(app)
        app.add_url_rule('/api/submit/1', view_func=lambda: 'ok', methods=['POST'])
        with patch('services.exam_request_diagnostics.time.monotonic', side_effect=[1, 5]):
            with self.assertLogs(app.logger, level='WARNING') as logs:
                response = app.test_client().post('/api/submit/1?secret=private', json={'answer': 'private-answer'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('path=/api/submit/1', logs.output[0])
        self.assertNotIn('private', logs.output[0])

    def test_numeric_storage_bounds_and_small_answers_are_not_rounded(self):
        for value in (0, -1.2, 398491237, 1e-30, FLOAT_MAX, -FLOAT_MAX):
            self.assertEqual(parse_answer(value), float(value))
        for value in ('bad', None, True, float('nan'), float('inf'), 1e39, -1e39):
            with self.assertRaises(ValueError):
                parse_answer(value)
        self.assertEqual(parse_time(-1), 0)
        self.assertEqual(parse_time(90000), 3600)
        with self.assertRaises(ValueError):
            parse_time('NaN')

    def test_slow_lease_is_logged_and_connection_still_returned(self):
        raw = Mock()
        pool = MySQLConnectionPool(lambda: raw, 1)
        with patch('services.mysql_connection_pool.time.monotonic', return_value=1):
            lease = pool.get_connection()
        with patch('services.mysql_connection_pool.time.monotonic', return_value=7):
            with self.assertLogs('services.mysql_connection_pool', level='WARNING') as logs:
                lease.close()
        self.assertIn('held_seconds=6.000', logs.output[0])
        self.assertIs(pool.get_connection()._connection, raw)

    def gateway(self):
        folder = Path(__file__).parents[1] / 'deploy/production'
        with patch.object(sys, 'path', [str(folder)] + sys.path):
            spec = importlib.util.spec_from_file_location('gateway_under_test', folder / 'optimize_exam_gateway.py')
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        return module

    def test_gateway_patch_preserves_privacy_and_is_idempotent(self):
        module = self.gateway()
        text = '        location = /health { proxy_pass http://management; }\n' + \
               '        location = /history { return 302 /dashboard; }\n#feedback-correct-answer{display:none!important}'
        result = module.patched_config(text)
        self.assertIn(text.splitlines()[1], result)
        self.assertIn('#feedback-correct-answer{display:none!important}', result)
        self.assertEqual(module.patched_config(result), result)
        with self.assertRaises(ValueError):
            module.patched_config('unrecognized config')

    def test_gateway_validation_failure_restores_original_without_restart(self):
        module = self.gateway()
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            target = runtime / 'nginx.conf'
            original = b'        location = /health { proxy_pass http://management; }'
            target.write_bytes(original)
            with patch.object(module, 'RUNTIME', runtime), patch.object(module, 'nginx', side_effect=RuntimeError('invalid')):
                with self.assertRaises(RuntimeError):
                    module.apply()
            self.assertEqual(target.read_bytes(), original)
