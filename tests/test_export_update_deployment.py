"""Check application upgrade/rollback boundaries without Docker or a database."""
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

DIR = Path(__file__).parents[1] / 'deploy/production'


def load(name):
    spec = importlib.util.spec_from_file_location('export_update_test_' + name, DIR / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def updater():
    cluster = load('cluster')
    with patch.dict(sys.modules, {'cluster': cluster}):
        manage = load('manage')
    with patch.dict(sys.modules, {'manage': manage}):
        return load('update_exam_exports')


class ExportUpdateDeploymentTests(unittest.TestCase):
    def config(self):
        services = {name: dict(image='old', environment={}) for name in ('web1','web2','web3','web4','nginx','grader')}
        services['grader']['environment'] = dict(MYSQL_DATABASE='physics_new3', SECRET_KEY='preserved', PRODUCTION_ROLE='grader')
        return dict(services=services, networks={'production': {'external': True}}, volumes={'images': {'external': True}})

    def test_update_changes_app_images_but_preserves_nginx_secrets_and_volumes(self):
        module = updater()
        original = self.config()
        changed = module.updated_config(original, 'physics-web:new', 'now')
        self.assertEqual(original['services']['grader']['image'], 'old')
        for name in module.APPS:
            self.assertEqual(changed['services'][name]['image'], 'physics-web:new')
        self.assertEqual(changed['services']['nginx'], original['services']['nginx'])
        self.assertEqual(changed['networks'], original['networks'])
        self.assertEqual(changed['volumes'], original['volumes'])
        self.assertEqual(changed['services']['grader']['environment']['SECRET_KEY'], 'preserved')

    def test_active_exam_check_blocks_before_any_deployment_commands(self):
        module = updater()
        for active in ([],[dict(exam_id=8,batch_id=7,batch_name='第一批次')]):
            with patch.object(module,'run',return_value=Mock(stdout='ACTIVE_EXAMS='+json.dumps(active))) as run:
                if active:
                    with self.assertRaisesRegex(RuntimeError,'仍有处于考试时间'):
                        module.no_active_exam()
                else:
                    module.no_active_exam()
                self.assertEqual(run.call_count,1)
                self.assertEqual(run.call_args.args[0][:3],['docker','exec',module.GRADER])

    def test_explicit_override_allows_active_windows_but_not_a_failed_database_check(self):
        module = updater()
        active = [dict(exam_id=5,batch_id=5,batch_name='默认批次')]
        with patch.object(module,'run',return_value=Mock(stdout='ACTIVE_EXAMS='+json.dumps(active))):
            module.no_active_exam(allow_active_exams=True)
        with patch.object(module,'run',return_value=Mock(stdout='missing database result')):
            with self.assertRaisesRegex(RuntimeError,'无法核对考试时间'):
                module.no_active_exam(allow_active_exams=True)

    def test_rollback_preserves_current_nginx_and_other_services_and_does_not_restore_sql(self):
        module = updater()
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            backup = runtime / 'backup'
            backup.mkdir()
            old = self.config()
            current = module.updated_config(old, 'physics-web:new', 'now')
            current['services']['nginx']['keep_this_later_change'] = True
            config, state, meta = (runtime / name for name in ('compose.json','state.json','update.json'))
            for target, value in ((config,current),(state,dict(phase='deployed',admin_exports_image='new')),
                                  (meta,dict(phase='applied',image='physics-web:new',backup=str(backup),apps=list(module.APPS))),
                                  (backup/'compose.json',old),(backup/'state.json',dict(phase='deployed'))):
                target.write_text(json.dumps(value))
            nginx = runtime/'nginx.conf'
            nginx.write_text('keep visibility patch')
            with patch.multiple(module, CONFIG=config, STATE=state, META=meta,
                                start_apps=Mock(), run=Mock()):
                module.rollback()
                module.start_apps.assert_called_once_with(list(module.APPS))
                module.run.assert_not_called()
            restored=json.loads(config.read_text())
            self.assertEqual(restored['services']['grader'],old['services']['grader'])
            for name in module.APPS:
                self.assertEqual(restored['services'][name],old['services'][name])
            self.assertEqual(restored['services']['nginx'],current['services']['nginx'])
            self.assertEqual(nginx.read_text(),'keep visibility patch')
            self.assertEqual(json.loads(meta.read_text())['phase'],'rolled-back')

    def test_failed_upgrade_restores_grader_configuration(self):
        module=updater()
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            runtime=root/'runtime'
            runtime.mkdir()
            for relative in module.FILES:
                source=root/relative
                source.parent.mkdir(parents=True,exist_ok=True)
                source.write_text('fixture')
            config,state,meta=(runtime/name for name in ('compose.json','state.json','update.json'))
            original=self.config()
            config.write_text(json.dumps(original))
            state.write_text(json.dumps(dict(phase='deployed')))
            (runtime/'nginx.conf').write_text('unchanged nginx')
            def fake_run(args,**kwargs):
                if kwargs.get('stdout') is not None:
                    kwargs['stdout'].write(b'-- nonempty database backup\n'*20)
                return Mock(stdout='')
            with patch.multiple(module,ROOT=root,RUNTIME=runtime,CONFIG=config,STATE=state,META=meta,
                                inspect=Mock(return_value=dict(Image='sha256:abc')),
                                no_active_exam=Mock(),protected_snapshot=Mock(return_value={}),
                                data_counts=Mock(return_value={'users':10}),run=Mock(side_effect=fake_run),
                                start_apps=Mock(side_effect=[RuntimeError('health failed'),None])):
                with self.assertRaisesRegex(RuntimeError,'health failed'):
                    module.apply()
            self.assertEqual(json.loads(config.read_text()),original)
            self.assertEqual((runtime/'nginx.conf').read_text(),'unchanged nginx')
            self.assertEqual(json.loads(meta.read_text())['phase'],'rolled-back')


if __name__=='__main__':
    unittest.main()
