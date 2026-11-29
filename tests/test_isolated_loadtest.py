"""Offline checks; these tests never start Docker or touch any database."""
import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

ROOT=Path(__file__).parents[1]


def module(name):
    spec=importlib.util.spec_from_file_location('loadtest_'+name,ROOT/'deploy/loadtest'/ (name+'.py'))
    item=importlib.util.module_from_spec(spec);spec.loader.exec_module(item)
    return item


class IsolatedLoadtestTests(unittest.TestCase):
    def test_asset_download_failure_preserves_url_and_network_error(self):
        protocol = module('protocol')
        client = Mock()
        response = Mock()
        from contextlib import nullcontext
        response.status_code = 0
        response.error = RuntimeError('IncompleteRead')
        client.get.return_value = nullcontext(response)
        asset = '/static/vendor/mathjax-3.2.2/es5/tex-mml-chtml.js'
        self.assertFalse(protocol.fetch_asset(client, asset))
        self.assertIn(asset, response.failure.call_args.args[0])
        self.assertIn('IncompleteRead', response.failure.call_args.args[0])
        self.assertEqual(client.get.call_args.kwargs['name'], '04 MathJax')
        self.assertEqual(client.get.call_args.kwargs['timeout'], (10, 60))

    def test_complete_asset_is_successful(self):
        from contextlib import nullcontext
        protocol = module('protocol')
        client, response = Mock(), Mock(status_code=200)
        client.get.return_value = nullcontext(response)
        self.assertTrue(protocol.fetch_asset(client, '/static/test.png'))
        response.failure.assert_not_called()

    def test_seed_refuses_production_and_near_miss_configs(self):
        seed=module('seed')
        valid=dict(LT_ISOLATED='1',MYSQL_HOST='lt-db',MYSQL_DATABASE='physics_loadtest',REDIS_URL='redis://lt-redis:6379/0')
        for key in valid:
            env=dict(valid);env[key]='production'
            with patch.dict(os.environ,env,clear=True),self.assertRaises(RuntimeError):seed.guard()
        with patch.dict(os.environ,valid,clear=True):seed.guard()

    def test_protocol_detects_redirect_html_and_numeric_multi_answers(self):
        protocol=module('protocol')
        for text in ['<html>Login</html>','<form id="answer-form"></form>']:
            with self.assertRaises(ValueError):protocol.parse_question(text)
        text='''<form id="answer-form"></form><img src="/problem_image/test.png">
        const isChoiceQuestion = false;
        let currentCorrectAnswers = [0.000001, 3];'''
        choice,answers,assets=protocol.parse_question(text)
        self.assertFalse(choice);self.assertEqual(answers,[0.000001,3]);self.assertEqual(assets,['/problem_image/test.png'])
        self.assertEqual(protocol.answer_payload(choice,answers,'receipt')['answer2'],3)

    def test_choice_payload_uses_fixed_option_ids_not_client_correct_answers(self):
        protocol=module('protocol')
        payload=protocol.answer_payload(True,[],'receipt')
        self.assertEqual(payload['selected_ids'],[1]);self.assertNotIn('correct_answers',payload)

    def test_script_commands_cannot_target_production_project(self):
        script=(ROOT/'deploy/loadtest/loadtest.sh').read_text(encoding='utf-8')
        self.assertIn('PROJECT=physics_exam_loadtest',script)
        self.assertIn('--project-name "$PROJECT"',script)
        self.assertNotIn('docker compose down',script)
        self.assertNotIn('docker system prune',script)
        self.assertNotIn('docker volume prune',script)
        self.assertNotIn('docker restart physics_web',script)

    def test_image_copy_whitelist_does_not_include_runtime_secrets(self):
        dockerfile=(ROOT/'deploy/loadtest/Dockerfile').read_text(encoding='utf-8')
        lines=[line for line in dockerfile.splitlines() if line.startswith('COPY ')]
        self.assertTrue(lines)
        self.assertFalse(any('COPY . ' in line or 'runtime' in line or '.env' in line for line in lines))
        self.assertIn('rm -f /app/.env',dockerfile)

    def test_dockerfile_has_no_embedded_carriage_return_or_broken_instruction(self):
        raw=(ROOT/'deploy/loadtest/Dockerfile').read_bytes()
        self.assertNotIn(b'\r',raw)
        for line in raw.decode().splitlines():
            if line and not line.startswith('#'):
                self.assertIn(line.split()[0],{'ARG','FROM','WORKDIR','COPY','RUN'})
