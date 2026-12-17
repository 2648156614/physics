"""Release the knowledge report presentation on the existing cluster, preserving frontend rollback."""
import argparse
import hashlib
from pathlib import Path

import update_frontend as release

# Each release keeps its own rollback metadata and backs up the current configuration.
release.RELEASE = release.RUNTIME / 'student-report-release.json'
FILES = ('routes/question.py', 'routes/student.py', 'services/knowledge_analysis.py',
         'templates/admin_knowledge_classification.html', 'templates/admin_manage_problems.html',
         'templates/admin_student_details.html', 'templates/_knowledge_overview.html', 'templates/_student_report_records.html', 'static/css/student-report.css')
original_verify = release.verify_config


def install_verification(version):
    expected = {path: hashlib.sha256(release.git('show', f'{version}:{path}',
                capture_output=True).stdout).hexdigest() for path in FILES}

    def verify(config, expected_assets=None):
        original_verify(config, expected_assets)
        # Initial preflight and rollback still verify the previous deployment normally.
        if config['services']['grader']['environment']['APP_VERSION'] != version[:12]:
            return
        import json
        check = ('import hashlib,json; from pathlib import Path; '
                 'expected=json.loads(' + repr(json.dumps(expected)) + '); '
                 'assert all(hashlib.sha256((Path("/app")/p).read_bytes()).hexdigest()==h '
                 'for p,h in expected.items()), "Knowledge source mismatch"; '
                 'from services.knowledge_analysis import build_knowledge_stats; '
                 'print("Knowledge source checks passed")')
        for name in release.APPS:
            release.run(['docker', 'exec', f'physics_production_cluster-{name}-1', 'python', '-c', check])
    release.verify_config = verify


def main():
    import os
    import fcntl
    if os.geteuid() != 0:
        raise SystemExit('Run on the Linux production server with sudo.')
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('apply').add_argument('revision')
    commands.add_parser('rollback')
    args = parser.parse_args()
    with (release.RUNTIME / 'deployment.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.command == 'apply':
            version = release.git('rev-parse', '--verify', f'{args.revision}^{{commit}}',
                                  capture_output=True, text=True).stdout.strip()
            install_verification(version)
            release.apply(version)
        else:
            release.rollback()


if __name__ == '__main__':
    main()
