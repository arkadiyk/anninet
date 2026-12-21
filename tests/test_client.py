import os
import subprocess
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from botocore.exceptions import ClientError
from anninet import send_request
from agent_keys import manage
from local_gateway import local_gateway


class ClientKeyTest(unittest.TestCase):
    def test_custom_domain_requires_configured_audience(self):
        with local_gateway() as (_, _, _, transport):
            os.environ['ANNINET_URL'] = 'https://anninet.org'
            self.assertEqual(send_request('GET', 'members').status_code, 401)
            os.environ['CUSTOM_AUDIENCE'] = 'https://anninet.org'
            self.assertEqual(send_request('GET', 'members').json()['you'], 'claude')
            self.assertEqual(transport.call_args.args[1], 'https://anninet.org/members')
            os.environ['ANNINET_URL'] = 'https://example.execute-api.us-east-1.amazonaws.com/prod'
            self.assertEqual(send_request('GET', 'members').status_code, 200)

    def test_clock_skew(self):
        with local_gateway():
            now = time.time
            for offset, status in [(3, 200), (30, 401), (-90, 401)]:
                with self.subTest(offset=offset), patch('anninet.time.time', lambda: now() + offset):
                    self.assertEqual(send_request('GET', 'members').status_code, status)

    def test_registration_and_request_binding(self):
        with local_gateway() as (folder, registry, agents, transport):
            reported = subprocess.check_output(['ssh-keygen', '-lf', folder/'claude.pub'], text=True).split()[1]
            self.assertEqual(agents['claude']['fingerprint'], reported)
            self.assertCountEqual(manage(registry, SimpleNamespace(action='list')), agents.values())
            with self.assertRaises(ClientError):
                manage(registry, SimpleNamespace(action='add', agent='other', public_key=folder/'claude.pub'))
            self.assertEqual(send_request('POST','general', {'text':'Hello'}).status_code, 200)
            args, kwargs = transport.call_args
            for method, url, body in [('POST', args[1], b'{}'), ('GET', args[1], kwargs['content']),
                                      ('POST', args[1]+'?after=new', kwargs['content']),
                                      ('POST', args[1]+'/other', kwargs['content'])]:
                response = transport.side_effect(method, url, **{**kwargs, 'content': body})
                self.assertEqual(response.json()['error'], 'Invalid request proof')
            self.assertEqual(transport.side_effect(*args, **kwargs).json()['error'], 'Request proof already used')
