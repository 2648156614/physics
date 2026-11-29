import itertools
import os
import random
import time
import uuid
from urllib.parse import urlparse

import gevent
from locust import HttpUser, task, between
from locust.exception import StopUser
from protocol import parse_question, answer_payload, validate_remote_host, failure_description, fetch_asset

_accounts=itertools.count(int(os.getenv('LT_USER_OFFSET','0')))


class ExamStudent(HttpUser):
    wait_time=between(0.1,0.5) if os.getenv('LT_MODE')=='burst' else between(5,15)

    def on_start(self):
        remote = os.getenv('LT_REMOTE_HOST')
        allowed = self.host == 'http://lt-web:5000'
        if remote:
            allowed = self.host == validate_remote_host(remote) and len(os.getenv('LT_REMOTE_KEY', '')) >= 32
            self.client.headers['X-Loadtest-Key'] = os.environ['LT_REMOTE_KEY']
        self.client.trust_env = False
        if not allowed or os.getenv('LT_ISOLATED')!='1':
            raise RuntimeError('Only the isolated lt-web service is allowed')
        self.number=1;self.finished=False;self.assets=set()
        self.deadline=int(os.environ['LT_DEADLINE'])
        self.clock_offset=float(os.getenv('LT_CLOCK_OFFSET', '0'))
        with self.client.get('/health',name='00 isolation check',catch_response=True) as response:
            try:
                assert response.json()['instance']=='physics-loadtest-isolated'
            except Exception:
                response.failure('Isolation check failed');raise StopUser()
        username=os.environ['LT_USER_PREFIX']+str(next(_accounts))
        with self.client.post('/login',data=dict(username=username,password=os.environ['LT_ACCOUNT_PASSWORD']),
                              name='01 login',catch_response=True) as response:
            if response.status_code!=200 or urlparse(response.url).path=='/login':
                response.failure('Login failed');raise StopUser()
        self.client.post('/select_exam',data=dict(exam_id=os.environ['LT_EXAM_ID']),name='02 select exam')

    @task
    def answer(self):
        if self.finished or time.time()+self.clock_offset>=self.deadline:
            gevent.sleep(15);return
        with self.client.get('/problem_ajax/'+str(self.number),name='03 enter/switch question',catch_response=True) as response:
            try:
                if response.status_code!=200:raise ValueError('HTTP '+str(response.status_code))
                choice,answers,assets=parse_question(response.text)
                assert choice==(self.number<=4), 'Unexpected assignment/type order'
            except Exception as error:
                response.failure(f'{error}; HTTP {response.status_code}; path={urlparse(response.url).path}');raise StopUser()
        for asset in assets:
            if asset not in self.assets:
                if not fetch_asset(self.client, asset):
                    raise StopUser()
                self.assets.add(asset)
        self.client.get('/api/user/completion_status',name='08 progress')
        if os.getenv('LT_MODE')!='burst':gevent.sleep(random.uniform(3,8))
        if time.time()+self.clock_offset>=self.deadline:return
        payload=answer_payload(choice,answers,uuid.uuid4().hex)
        with self.client.post('/api/submit/'+str(self.number),json=payload,
                              name='05 save choice' if choice else '06 submit numeric',catch_response=True) as response:
            try:
                body=response.json()
                assert response.status_code==200 and body.get('success')
                assert body.get('choice_saved') if choice else body.get('correct')
            except Exception:
                response.failure(failure_description(response, 'Answer not saved/correct'));raise StopUser()
        if self.number<10:self.number+=1
        else:
            with self.client.post('/api/exam/hand-in',name='07 hand in',catch_response=True) as response:
                try:assert response.status_code==200 and response.json()['success']
                except Exception:response.failure(failure_description(response, 'Hand-in failed'))
            self.finished=True
