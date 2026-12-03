"""Reuse existing production data; never import the synthetic load-test database."""
import copy
from datetime import datetime

NGINX_IMAGE = 'nginx:loadtest-20261127'
PROJECT = 'physics_production_cluster'


def nginx_config():
    upstream = '\n'.join('        server web%d:5000;' % i for i in range(1, 5))
    return '''user nginx;
worker_processes 4;
error_log /dev/stderr warn;
events { worker_connections 4096; }
http {
    include /etc/nginx/mime.types;
    default_type application/octet-stream;
    sendfile on;
    gzip on;
    gzip_vary on;
    gzip_min_length 1024;
    gzip_comp_level 4;
    gzip_types text/css text/javascript application/javascript application/json image/svg+xml;
    client_max_body_size 20m;
    keepalive_timeout 30;
    log_format timed '$time_iso8601 status=$status method=$request_method uri=$uri '
                     'rt=$request_time upstream=$upstream_addr urt=$upstream_response_time '
                     'bytes=$body_bytes_sent complete="$request_completion" gzip=$gzip_ratio';
    access_log /dev/stdout timed;
    upstream answers {
        least_conn;
UPSTREAM
        keepalive 32;
    }
    upstream management { server grader:5000; keepalive 8; }
    server {
        listen 80;
        server_name _;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-Host $http_host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_connect_timeout 5s;
        proxy_read_timeout 120s;
        proxy_send_timeout 120s;
        proxy_next_upstream off;
        location ^~ /__loadtest__/ { return 404; }
        location = /health { proxy_pass http://management; }
        location = /favicon.ico { access_log off; return 204; }
        # Keep schedule changes and the deadline Event in the same process.
        location = /admin { proxy_pass http://management; }
        location ^~ /admin/ { proxy_pass http://management; }
        location /static/images/ { alias /srv/images/; }
        location /static/avatars/ { alias /srv/avatars/; }
        location /problem_image/ { alias /srv/images/; add_header Cache-Control "no-cache"; }
        location /static/ { alias /srv/static/; }
        location / { proxy_pass http://answers; }
    }
}
'''.replace('UPSTREAM', upstream)


def env_dict(container):
    return dict(item.split('=', 1) for item in container['Config']['Env'] if '=' in item)


def mount_at(container, target):
    found = [m for m in container['Mounts'] if m['Destination'] == target]
    if len(found) != 1 or found[0]['Type'] != 'volume':
        raise ValueError('Expected exactly one existing named production volume at ' + target)
    return found[0]['Name']


def make_config(web, db, redis, image, runtime, port=18081):
    if not 1 <= port <= 65535:
        raise ValueError('Invalid port')
    env = env_dict(web)
    if not env.get('SECRET_KEY') or not env.get('MYSQL_DATABASE'):
        raise ValueError('Original production SECRET_KEY/database is missing')
    if (env['MYSQL_DATABASE'] == 'physics_loadtest' or
            any(key.startswith('LT_') for key in env)):
        raise ValueError('Refusing test environment')
    if env['MYSQL_DATABASE'] != env_dict(db).get('MYSQL_DATABASE'):
        raise ValueError('Production database names differ; inspect manually before deployment')
    networks = set(web['NetworkSettings']['Networks']) & set(db['NetworkSettings']['Networks']) & set(redis['NetworkSettings']['Networks'])
    if len(networks) != 1:
        raise ValueError('Cannot identify the single original production Docker network')
    network = networks.pop()
    if 'loadtest' in network:
        raise ValueError('Refusing test network')
    images = mount_at(web, '/app/static/images')
    avatars = mount_at(web, '/app/static/avatars')
    for name, expected in (('UPLOAD_FOLDER', 'static/images'), ('AVATAR_FOLDER', 'static/avatars')):
        if env.get(name, expected) not in (expected, '/app/' + expected):
            raise ValueError('Custom upload path requires manual adaptation: ' + name)
    env.update(MYSQL_HOST='physics_mysql', MYSQL_USE_PURE='true', REQUIRE_REDIS='true',
               TRUST_PROXY_HEADERS='false', RUN_DB_MIGRATIONS='false', PREWARM_ON_START='0',
               TZ='Asia/Shanghai', AUTO_GRADING_PAUSE_MS='250',
               APP_VERSION=image.split(':')[-1], APP_BUILD_TIME=datetime.now().isoformat(timespec='seconds'),
               UPLOAD_FOLDER='static/images', AVATAR_FOLDER='static/avatars')
    # Preserve the production Redis password, DB index and other URL components.
    from urllib.parse import urlsplit, urlunsplit
    url = urlsplit(env.get('REDIS_URL', 'redis://redis:6379/0'))
    if url.scheme != 'redis' or url.hostname not in ('redis', 'physics_redis'):
        raise ValueError('Unexpected production Redis endpoint')
    auth = url.netloc.rpartition('@')[0] + '@' if '@' in url.netloc else ''
    env['REDIS_URL'] = urlunsplit((url.scheme, auth + 'physics_redis:' + str(url.port or 6379), url.path, url.query, url.fragment))
    volumes = [dict(type='volume', source='assets', target='/app/static'),
               dict(type='volume', source='images', target='/app/static/images'),
               dict(type='volume', source='avatars', target='/app/static/avatars')]
    health = dict(test=['CMD', 'python', '-c',
                      "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/health',timeout=4)"],
                  interval='5s', timeout='5s', retries=40, start_period='60s')
    logging = dict(driver='json-file', options={'max-size': '20m', 'max-file': '3'})
    base = dict(image=image, restart='unless-stopped', networks=['production'],
                environment=env, volumes=volumes, healthcheck=health, logging=logging)
    services = {}
    for name in ('grader', 'web1', 'web2', 'web3', 'web4'):
        node = copy.deepcopy(base)
        is_grader = name == 'grader'
        node['environment'].update(PRODUCTION_ROLE='grader' if is_grader else 'web',
                                   INSTANCE_ID='production-' + name,
                                   WAITRESS_THREADS='2' if is_grader else '16',
                                   DB_POOL_SIZE='4' if is_grader else '16')
        if not is_grader:
            node['depends_on'] = {'grader': dict(condition='service_healthy')}
        services[name] = node
    services['nginx'] = dict(image=NGINX_IMAGE, restart='unless-stopped',
        networks=['production'], ports=[dict(target=80, published=str(port),
            host_ip='127.0.0.1' if port != 80 else '0.0.0.0', protocol='tcp')],
        volumes=[dict(type='bind', source=str(runtime / 'nginx.conf'), target='/etc/nginx/nginx.conf', read_only=True),
                 dict(type='volume', source='assets', target='/srv/static', read_only=True, volume=dict(nocopy=True)),
                 dict(type='volume', source='images', target='/srv/images', read_only=True, volume=dict(nocopy=True)),
                 dict(type='volume', source='avatars', target='/srv/avatars', read_only=True, volume=dict(nocopy=True))],
        depends_on={name: dict(condition='service_healthy') for name in services}, logging=logging,
        healthcheck=dict(test=['CMD-SHELL', 'wget -q -O /dev/null http://127.0.0.1/health'],
                         interval='5s', timeout='5s', retries=20, start_period='30s'))
    return dict(services=services, networks=dict(production=dict(external=True, name=network)),
                volumes=dict(images=dict(external=True, name=images), avatars=dict(external=True, name=avatars),
                             assets=dict(name=PROJECT + '_assets')))
