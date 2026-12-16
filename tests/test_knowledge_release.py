import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

class KnowledgeReleaseTests(unittest.TestCase):
    def test_distinct_rollback_and_all_nodes_verified(self):
        frontend=SimpleNamespace(RUNTIME=Path('/runtime'),verify_config=Mock(),
            git=Mock(return_value=SimpleNamespace(stdout=b'source bytes')),
            APPS=('grader','web1','web2','web3','web4'),run=Mock())
        spec=importlib.util.spec_from_file_location('knowledge_release',Path(__file__).parents[1]/'deploy/production/update_knowledge.py')
        module=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,update_frontend=frontend): spec.loader.exec_module(module)
        self.assertEqual(frontend.RELEASE,Path('/runtime/knowledge-release.json'))
        module.install_verification('abcdef1234567890')
        old={'services':{'grader':{'environment':{'APP_VERSION':'5abb3d9bbc78'}}}}
        frontend.verify_config(old)
        frontend.run.assert_not_called()
        current={'services':{'grader':{'environment':{'APP_VERSION':'abcdef123456'}}}}
        frontend.verify_config(current)
        self.assertEqual(frontend.run.call_count,5)
        check=frontend.run.call_args.args[0][-1]
        compile(check,'<container-check>','exec')
        self.assertIn('services/knowledge_analysis.py',check)
        frontend.run.side_effect=RuntimeError('mismatch')
        with self.assertRaises(RuntimeError): frontend.verify_config(current)

    def test_exam_detail_has_independent_rollback_and_checks_all_nodes(self):
        frontend=SimpleNamespace(RUNTIME=Path('/runtime'),verify_config=Mock(),
            git=Mock(return_value=SimpleNamespace(stdout=b'source bytes')),
            APPS=('grader','web1','web2','web3','web4'),run=Mock())
        spec=importlib.util.spec_from_file_location('detail_release',Path(__file__).parents[1]/'deploy/production/update_exam_detail.py')
        module=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,update_frontend=frontend): spec.loader.exec_module(module)
        self.assertEqual(frontend.RELEASE,Path('/runtime/exam-detail-release.json'))
        module.install_verification('abcdef1234567890')
        frontend.verify_config({'services':{'grader':{'environment':{'APP_VERSION':'abcdef123456'}}}})
        self.assertEqual(frontend.run.call_count,5)
        check=frontend.run.call_args.args[0][-1]
        compile(check,'<container-check>','exec')
        self.assertIn('routes/admin.py',check)
        self.assertIn('templates/admin_exam_detail.html',check)

    def test_knowledge_view_uses_its_own_rollback_record_and_includes_partial(self):
        frontend=SimpleNamespace(RUNTIME=Path('/runtime'),verify_config=Mock(),
            git=Mock(return_value=SimpleNamespace(stdout=b'source bytes')),
            APPS=('grader','web1','web2','web3','web4'),run=Mock())
        spec=importlib.util.spec_from_file_location('knowledge_view_release',Path(__file__).parents[1]/'deploy/production/update_knowledge_view.py')
        module=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,update_frontend=frontend): spec.loader.exec_module(module)
        self.assertEqual(frontend.RELEASE,Path('/runtime/knowledge-view-release.json'))
        module.install_verification('abcdef1234567890')
        frontend.verify_config({'services':{'grader':{'environment':{'APP_VERSION':'abcdef123456'}}}})
        self.assertEqual(frontend.run.call_count,5)
        self.assertIn('templates/_knowledge_overview.html',frontend.run.call_args.args[0][-1])
