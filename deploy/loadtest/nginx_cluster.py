"""Build a four-Web isolated topology using the already installed app image."""
import copy
from pathlib import Path

NGINX_IMAGE = 'nginx:loadtest-20261127'
WEB_NAMES = ('lt-web', 'lt-web2', 'lt-web3', 'lt-web4')


def nginx_config(client_ip, key):
    import ipaddress
    import re
    client_ip = str(ipaddress.IPv4Address(client_ip))
    if not re.fullmatch(r'[0-9a-f]{64}', key):
        raise ValueError('Invalid test key')
    upstream = '\n'.join('        server ' + name + ':5000;' for name in WEB_NAMES)
    return '''user nginx;
worker_processes 4;
error_log /dev/stderr info;
pid /var/run/nginx.pid;
events { worker_connections 4096; }
http {
    map_hash_bucket_size 128;
    include /etc/nginx/mime.types;
    default_type application/octet-stream;
    sendfile on;
    gzip on;
    gzip_vary on;
    gzip_min_length 1024;
    gzip_comp_level 4;
    gzip_types text/css text/javascript application/javascript application/json image/svg+xml;
    keepalive_timeout 30;
    client_max_body_size 20m;
    log_format timed '$time_iso8601 status=$status method=$request_method uri=$uri '
                     'rt=$request_time upstream=$upstream_addr urt=$upstream_response_time '
                     'bytes=$body_bytes_sent complete="$request_completion" gzip=$gzip_ratio '
                     'conn=$connection creq=$connection_requests';
    access_log /dev/stdout timed;
    map $remote_addr $allowed_peer {
        default 0;
        127.0.0.1 1;
        CLIENT_IP 1;
    }
    map $http_x_loadtest_key $allowed_key {
        default 0;
        "TEST_KEY" 1;
    }
    upstream exam_web {
        least_conn;
UPSTREAM
        keepalive 32;
    }
    upstream exam_control { server lt-grader:5000; keepalive 4; }
    server {
        listen 80;
        server_name _;
        if ($allowed_peer = 0) { return 403; }
        if ($allowed_key = 0) { return 403; }
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-Host $http_host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_connect_timeout 5s;
        proxy_read_timeout 120s;
        proxy_send_timeout 120s;
        # Do not automatically replay an answer POST to another replica.
        proxy_next_upstream off;
        location = /health { proxy_pass http://exam_control; }
        location ^~ /__loadtest__/ { proxy_pass http://exam_control; }
        location /static/ { alias /srv/static/; }
        location /problem_image/ { alias /srv/static/images/; }
        location / { proxy_pass http://exam_web; }
    }
}
'''.replace('CLIENT_IP', client_ip).replace('TEST_KEY', key).replace('UPSTREAM', upstream)


def make_cluster_config(base, runtime, client_ip, key):
    cfg = copy.deepcopy(base)
    services = cfg['services']
    if set(services) != {'lt-db', 'lt-redis', 'lt-web'}:
        raise ValueError('请从已配置好的单Web远程测试模式升级')
    original = copy.deepcopy(services['lt-web'])
    env = original['environment']
    if env.get('MYSQL_HOST') != 'lt-db' or env.get('MYSQL_DATABASE') != 'physics_loadtest':
        raise ValueError('拒绝修改非隔离站点')
    ports = original.pop('ports')
    for port in ports:
        port['target'] = 80
    original['networks'] = {'isolated': None}
    original['environment'].update(TRUST_PROXY_HEADERS='false', PREWARM_ON_START='0')
    original.setdefault('volumes', []).append(dict(type='volume', source='remote_static', target='/app/static'))
    # All five app nodes use the same image, signing secret, Redis and static volume.
    control = copy.deepcopy(original)
    control['environment'].update(LT_ROLE='grader', LT_WORKER_NAME='grader', WAITRESS_THREADS='2', DB_POOL_SIZE='4', RUN_DB_MIGRATIONS='true')
    services['lt-grader'] = control
    for name in WEB_NAMES:
        web = copy.deepcopy(original)
        web['environment'].update(LT_ROLE='web', LT_WORKER_NAME=name, WAITRESS_THREADS='16', DB_POOL_SIZE='16', RUN_DB_MIGRATIONS='false')
        web.setdefault('depends_on', {})['lt-grader'] = dict(condition='service_healthy', required=True)
        services[name] = web
    cfg.setdefault('volumes', {})['remote_static'] = dict(name='physics_exam_loadtest_remote_static')
    services['lt-nginx'] = dict(
        image=NGINX_IMAGE, ports=ports, networks={'isolated': None, 'ingress': None},
        environment=dict(LT_REMOTE_KEY=key),
        volumes=[dict(type='bind', source=str(Path(runtime) / 'nginx/nginx.conf'), target='/etc/nginx/nginx.conf', read_only=True),
                 dict(type='volume', source='remote_static', target='/srv/static', read_only=True, volume=dict(nocopy=True))],
        depends_on={name: dict(condition='service_healthy', required=True) for name in (*WEB_NAMES, 'lt-grader')},
        healthcheck=dict(test=['CMD-SHELL', 'wget -q -O /dev/null --header="X-Loadtest-Key:$$LT_REMOTE_KEY" http://127.0.0.1/health'],
                         interval='5s', timeout='5s', retries=40, start_period='30s'),
        logging=dict(driver='json-file', options={'max-size': '20m', 'max-file': '2'}),
    )
    return cfg
