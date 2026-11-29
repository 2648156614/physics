"""Production roles: one scheduler/admin node and four private answer nodes."""
import os
from pathlib import Path
import shutil


def main():
    if any(name.startswith('LT_') for name in os.environ):
        raise RuntimeError('Test environment variables are forbidden in production')
    role = os.environ['PRODUCTION_ROLE']
    if role not in ('web', 'grader') or os.getenv('MYSQL_DATABASE') == 'physics_loadtest':
        raise RuntimeError('Invalid production role or database')
    os.chdir('/app')
    import sys
    sys.path.insert(0, '/app')
    from app import (app, initialize_database, ensure_user_columns, create_admin_user,
                     repair_database, ensure_performance_indexes, get_db_connection,
                     update_user_completion_status)
    from start_server import setup_logging
    from extensions import redis_client
    setup_logging(5000)
    redis_client.ping()  # Never silently operate replicas with process-local cache.
    if role == 'grader':
        for source, target in (('/opt/default_images', '/app/static/images'),
                               ('/opt/default_avatars', '/app/static/avatars')):
            if Path(source).is_dir():
                for path in Path(source).rglob('*'):
                    dest = Path(target) / path.relative_to(source)
                    if path.is_dir():
                        dest.mkdir(parents=True, exist_ok=True)
                    elif not dest.exists():
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(path, dest)
        initialize_database()
        ensure_user_columns()
        create_admin_user()
        repair_database()
        ensure_performance_indexes()
        from services.exam_auto_submit_service import start_worker
        start_worker(get_db_connection,
                     lambda user, exam: update_user_completion_status(user, exam),
                     pause_seconds=0.25)
    from waitress import serve
    print('Production node ready: ' + os.environ['INSTANCE_ID'], flush=True)
    serve(app, host='0.0.0.0', port=5000,
          threads=int(os.environ['WAITRESS_THREADS']), connection_limit=2000,
          channel_timeout=120, asyncore_use_poll=True,
          trusted_proxy='*', trusted_proxy_count=1,
          trusted_proxy_headers={'x-forwarded-for', 'x-forwarded-proto', 'x-forwarded-host'})


if __name__ == '__main__':
    main()
