"""Local-only Git integration: preserve runtime and ZIP-installed source backups."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).parents[1]


def module():
    spec=importlib.util.spec_from_file_location('source_sync_under_test',ROOT/'deploy/production/sync_from_github.py')
    value=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


class ServerSourceSyncTests(unittest.TestCase):
    def test_protected_paths_are_rejected(self):
        value=module()
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder).resolve()
            for relative in ('.env','deploy/production/runtime/nginx.conf','../other.py','outputs/grades.xlsx'):
                with self.assertRaises(RuntimeError):
                    value.source_path(root,relative)
            self.assertEqual(value.source_path(root,'deploy/production/server.py'),root/'deploy/production/server.py')

    @unittest.skipUnless(shutil.which('git'),'Git executable required')
    def test_fast_forward_backs_up_source_without_touching_runtime_or_environment(self):
        # Fixture Git repositories must not inherit tool-injected Git config,
        # credentials, index paths, or environment mutations from other tests.
        clean_env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        environment = patch.dict(os.environ, clean_env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        git=shutil.which('git')
        def command(repo,*args):
            result = subprocess.run([git,'-c','user.name=Fixture','-c','user.email=fixture@example.invalid',
                '-c','commit.gpgsign=false','-C',str(repo),*args],capture_output=True)
            if result.returncode:
                self.fail('Local Git fixture failed: '+result.stderr.decode(errors='replace'))
            return result
        with tempfile.TemporaryDirectory() as folder:
            parent=Path(folder)
            upstream=parent/'upstream';upstream.mkdir()
            command(upstream,'init','-b','main')
            (upstream/'.gitignore').write_text('.env\ndeploy/production/runtime/\n')
            (upstream/'published.py').write_text('original upstream')
            command(upstream,'add','.');command(upstream,'commit','-m','initial')
            server=parent/'server'
            subprocess.run([git,'clone',str(upstream),str(server)],check=True,capture_output=True)
            runtime=server/'deploy/production/runtime';runtime.mkdir(parents=True)
            conf=runtime/'nginx.conf';conf.write_text('active bind-mounted config')
            before_inode=conf.stat().st_ino
            (server/'.env').write_text('SECRET_KEY=fixture-only')
            (server/'published.py').write_text('local server modification')
            helper=server/'deploy/production/helper.py';helper.write_text('old ZIP-installed helper')
            (server/'keep.txt').write_text('unrelated local file')
            (upstream/'published.py').write_text('updated upstream')
            (upstream/'deploy/production').mkdir(parents=True)
            (upstream/'deploy/production/helper.py').write_text('new committed helper')
            command(upstream,'add','.');command(upstream,'commit','-m','update')
            command(server,'fetch','origin','main')
            module().sync(server)
            self.assertEqual((server/'published.py').read_text(),'updated upstream')
            self.assertEqual(helper.read_text(),'new committed helper')
            self.assertEqual(conf.read_text(),'active bind-mounted config')
            self.assertEqual(conf.stat().st_ino,before_inode)
            self.assertEqual((server/'.env').read_text(),'SECRET_KEY=fixture-only')
            self.assertEqual((server/'keep.txt').read_text(),'unrelated local file')
            backup=next((parent/'physics_source_backups').iterdir())
            self.assertEqual((backup/'source/published.py').read_text(),'local server modification')
            self.assertEqual((backup/'source/deploy/production/helper.py').read_text(),'old ZIP-installed helper')


if __name__=='__main__':
    unittest.main()
