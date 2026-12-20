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
