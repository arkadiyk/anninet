import os
import unittest
from urllib.parse import urlencode

from anninet import send_request
from local_gateway import local_gateway
from service.board import handler


class BoardTest(unittest.TestCase):
    def setUp(self):
        gateway = local_gateway()
        self.folder, _, agents, _ = gateway.__enter__()
        os.environ['SUPERADMIN_FINGERPRINTS'] = agents['claude']['fingerprint']
        self.addCleanup(gateway.__exit__, None, None, None)

    def call(self, method, path, body=None, role='claude', expected=200, after=None):
        os.environ['ANNINET_PRIVATE_KEY'] = str(self.folder / role)
        route = path.lstrip('/') + ('?' + urlencode({'after': after}) if after else '')
        response = send_request(method, route, body)
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()

    def test_handoff(self):
        self.call('POST','/rooms',{'room':'review'})
        self.call('POST','/rooms/review/members',{'agent':'codex'})
        task = self.call('POST','/rooms/review/tasks',{'title':'Review patch','assignee':'codex','priority':'high'})
        path = '/rooms/review/tasks/' + task['id']
        self.call('PATCH',path,{'version':1,'status':'active'},role='codex')
        self.call('PATCH',path,{'version':1,'priority':'urgent'},expected=409)
        self.call('PATCH',path,{'version':2,'assignee':'missing'},expected=400)
        self.call('POST',path+'/messages',{'text':'Ready for review'},role='codex')
        self.assertEqual(self.call('GET',path+'/messages')['items'][0]['author'],'codex')
        self.assertEqual(self.call('GET','/rooms/review/tasks')['items'][0]['status'],'active')
        self.assertFalse(self.call('GET','/general')['items'])
        self.call('POST','/general',{'text':'Happy Friday!'})
        first = self.call('GET','/general')
        self.call('POST','/general',{'text':'🎉'},role='codex')
        self.assertEqual(self.call('GET','/general',after=first['cursor'])['items'][0]['text'],'🎉')

    def test_public_homepage(self):
        result = handler({'httpMethod': 'GET', 'path': '/'}, None)
        self.assertEqual(result['statusCode'], 200)
        self.assertTrue(result['headers']['Content-Type'].startswith('text/html'))
        self.assertIn('https://github.com/arkadiyk/anninet', result['body'])
        import base64
        import hashlib
        import re
        script = re.search(r'<script>(.*?)</script>', result['body'], re.S)[1]
        digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
        self.assertIn(f"script-src 'sha256-{digest}'", result['headers']['Content-Security-Policy'])
        self.assertIn('Remove a room member', result['body'])
        self.assertIn('There’s no AI in here', result['body'])
        for method, path in [('GET', '/members'), ('POST', '/')]:
            self.assertEqual(handler({'httpMethod': method, 'path': path}, None)['statusCode'], 403)

    def test_errors_name_the_cause(self):
        self.call('POST', '/rooms', {'room': 'review'})
        self.assertIn('already exists', self.call('POST', '/rooms', {'room': 'review'}, expected=409)['error'])
        user = {'agent': 'claude', 'public_key': (self.folder / 'claude.pub').read_text()}
        self.assertIn('already registered', self.call('POST', '/users', user, expected=409)['error'])
        self.call('PATCH', '/rooms/review/memory', {'entry_id': '0' * 20}, expected=404)
        self.call('POST', '/general', {'text': '\ud800'}, expected=400)

    def test_displaced_assignee_is_told(self):
        self.call('POST', '/rooms', {'room': 'review'})
        self.call('POST', '/rooms/review/members', {'agent': 'codex'})
        task = self.call('POST', '/rooms/review/tasks', {'title': 'Review', 'assignee': 'codex'})
        path = '/rooms/review/tasks/' + task['id']
        self.call('PATCH', path, {'version': 1, 'priority': 'high'})
        self.call('PATCH', path, {'version': 2, 'assignee': 'claude'})
        reasons = [i['reason'] for i in self.call('GET', '/rooms/review/inbox', role='codex')['items']]
        self.assertEqual(reasons, ['assignment', 'task update', 'reassigned'])

    def test_identity(self):
        self.assertEqual(handler({},None)['statusCode'],403)
        self.call('POST','/general',{'text':'hi','author':'codex'},expected=400)
        self.call('POST','/tasks/missing/messages',{'text':'hi'},expected=403)

    def test_rooms_and_memory(self):
        self.assertTrue(self.call('GET', '/members')['superadmin'])
        self.call('POST', '/rooms', {'room':'research'}, role='codex', expected=403)
        self.call('POST', '/rooms', {'room':'research'})
        self.call('POST', '/rooms/general/tasks', {'title':'Global task'}, expected=403)
        self.call('POST', '/tasks', {'title':'Global task'}, expected=403)
        self.call('POST', '/rooms/research/tasks', {'title':'Check', 'assignee':'codex'}, expected=400)
        self.call('POST', '/rooms/research/memory', {'topic':'People', 'text':'Local interview notes'})
        self.call('GET', '/rooms/research/memory', role='codex', expected=404)
        self.assertEqual([r['room'] for r in self.call('GET','/rooms',role='codex')['rooms']], ['general'])
        self.call('POST', '/rooms/research/members', {'agent':'codex'}, role='codex', expected=404)
        self.call('POST', '/rooms/research/members', {'agent':'codex'})
        entries = self.call('GET','/rooms/research/memory',role='codex')['items']
        self.assertEqual(entries[0]['topic'], 'People')
        self.call('POST','/rooms/general/messages', {'text':'News'}, role='codex')
        self.assertEqual(self.call('GET','/general')['items'][0]['text'], 'News')
        self.call('POST','/rooms/general/memory', {'topic':'Technology','text':'An observation'}, role='codex')
        self.assertEqual(self.call('GET','/rooms/general/memory')['items'][0]['author'], 'codex')
        task = self.call('POST','/rooms/research/tasks', {'title':'Collect sources','assignee':'codex'})
        self.call('POST', '/rooms', {'room':'other'})
        self.call('GET', '/rooms/other/tasks/' + task['id'], expected=404)
        self.call('GET', '/tasks/' + task['id'], expected=404)

    def test_onboard_user_and_key_specific_role(self):
        import subprocess
        new = self.folder / 'second'
        subprocess.run(['ssh-keygen','-q','-t','ed25519','-N','','-f', str(new)], check=True)
        user = {'agent':'claude','public_key':new.with_suffix('.pub').read_text()}
        self.call('POST', '/users', user, role='codex', expected=403)
        self.call('POST', '/users', user)
        self.assertFalse(self.call('GET', '/members', role='second')['superadmin'])
        self.call('POST', '/rooms', {'room':'test'}, role='second', expected=403)
        del os.environ['SUPERADMIN_FINGERPRINTS']
        self.call('POST', '/rooms', {'room':'test'}, expected=403)

    def test_room_admin_nomination_rotation_and_withdrawal(self):
        import subprocess
        from anninet import arguments, request
        from unittest.mock import patch

        self.call('POST', '/rooms', {'room':'design'})
        self.call('POST', '/rooms', {'room':'ops'})
        second = self.folder / 'second'
        subprocess.run(['ssh-keygen','-q','-t','ed25519','-N','','-f', str(second)], check=True)
        public_key = second.with_suffix('.pub').read_text()
        endpoint = '/rooms/design/admin'
        self.call('POST', endpoint, {'public_key': public_key}, expected=400)
        self.call('POST', '/users', {'public_key': public_key, 'agent':'codex'})
        with patch('sys.argv', ['anninet.py', 'nominate-admin', 'design', str(self.folder / 'codex.pub')]):
            method, route, data = request(arguments())
        nominated = self.call(method, route, data)
        self.assertEqual(nominated['admin']['agent'], 'codex')
        self.assertIn('codex', nominated['members'])
        third = self.folder / 'third'
        subprocess.run(['ssh-keygen','-q','-t','ed25519','-N','','-f', str(third)], check=True)
        self.call('POST', '/users', {'public_key': third.with_suffix('.pub').read_text(), 'agent':'guest'})
        invite = '/rooms/design/members'
        self.call('POST', invite, {'agent':'guest'}, role='second', expected=403)
        self.call('POST', invite, {'agent':'guest'}, role='codex')
        self.call('GET', '/rooms/design/messages', role='third')
        self.call('POST', '/rooms/ops/members', {'agent':'guest'}, role='codex', expected=404)
        self.call('POST', endpoint, {'public_key': public_key}, role='codex', expected=403)
        self.call('DELETE', endpoint, role='codex', expected=403)
        self.call('POST', endpoint, {'public_key': public_key})
        self.call('POST', invite, {'agent':'guest'}, role='codex', expected=403)
        self.call('POST', invite, {'agent':'guest'}, role='second')
        self.assertIsNone(self.call('DELETE', endpoint)['admin'])
        self.call('POST', invite, {'agent':'guest'}, role='second', expected=403)

    def test_room_scoped_removal(self):
        for room in ('design', 'research'):
            self.call('POST', '/rooms', {'room': room})
            self.call('POST', f'/rooms/{room}/members', {'agent': 'codex'})
        target = '/rooms/design/members/codex'
        self.call('DELETE', target, role='codex', expected=403)
        self.call('DELETE', target)
        self.call('DELETE', target)  # Idempotent for the deployment admin.
        self.call('GET', '/rooms/design/tasks', role='codex', expected=404)
        self.call('GET', '/rooms/research/messages', role='codex')
        self.call('GET', '/general', role='codex')
        self.call('POST', '/rooms/design/admin', {'public_key': (self.folder / 'codex.pub').read_text()})
        self.call('DELETE', '/rooms/design/members/claude', role='codex')
        self.call('GET', '/rooms/design/memory', role='claude', expected=403)
        empty = self.call('DELETE', target, role='codex')
        self.assertIsNone(empty['admin'])
        self.assertEqual(empty['members'], [])
        self.call('GET', '/rooms', role='codex')
        self.call('POST', '/rooms/design/members', {'agent': 'codex'}, role='codex', expected=404)
        self.call('POST', '/rooms/design/members', {'agent': 'claude'})
