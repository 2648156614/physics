"""Pure helpers used by the load runner and its offline tests."""
import json
import re
import ipaddress
from urllib.parse import urlsplit


def validate_remote_host(host):
    url = urlsplit(host)
    if (url.scheme != 'http' or url.port != 18080 or url.path not in ('', '/')
            or url.username or url.password or url.query or url.fragment):
        raise ValueError('远程压测只允许 http://服务器IPv4:18080')
    address = ipaddress.IPv4Address(url.hostname)
    if address.is_loopback or address.is_unspecified or address.is_multicast:
        raise ValueError('请输入Linux服务器校园网IPv4地址')
    return 'http://' + str(address) + ':18080'


def failure_description(response, label):
    try:
        body = response.json()
        message = str(body.get('message') or body.get('error') or '')[:180]
    except (ValueError, AttributeError):
        message = '响应不是JSON'
    return f'{label}: HTTP {response.status_code}; {message}'


def fetch_asset(client, asset):
    name = '04 MathJax' if '/mathjax-' in asset else '04 static/image'
    # Requests timeouts bound connection establishment and an idle socket read;
    # they are not a total request-duration limit. Preserve all failures in Locust.
    with client.get(asset, name=name, catch_response=True, timeout=(10, 60)) as response:
        if response.status_code != 200:
            error = getattr(response, 'error', None)
            detail = str(error)[:180] if error else ''
            response.failure(f'Asset download failed: {asset}; HTTP {response.status_code}; {detail}')
            return False
    return True


def parse_question(text):
    if 'id="answer-form"' not in text:
        raise ValueError('Not an exam answer page (login, redirect or server error)')
    match=re.search(r'const isChoiceQuestion = (true|false);',text)
    if not match:
        raise ValueError('Missing question type')
    choice=match.group(1)=='true'
    answers=[]
    if not choice:
        match=re.search(r'let currentCorrectAnswers = (\[[^\n]*\]);',text)
        if not match:raise ValueError('Missing numeric fixture answers')
        answers=json.loads(match.group(1))
        if not answers:raise ValueError('Empty numeric answers')
    assets=list(dict.fromkeys(re.findall(r'(?:src|href)=["\'](/(?:static|problem_image)/[^"\']+)',text)))
    return choice,answers,assets


def answer_payload(choice, answers, submission_id):
    payload=dict(time_taken=30,submission_id=submission_id)
    if choice:payload['selected_ids']=[1]  # A is the synthetic fixture's correct key.
    else:
        for i,value in enumerate(answers):payload['answer' if len(answers)==1 else 'answer'+str(i+1)]=value
    return payload
