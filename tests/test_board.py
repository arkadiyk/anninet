import os
import unittest
from urllib.parse import urlencode

from anninet import send_request
from local_gateway import local_gateway
from service.board import handler


class BoardTest(unittest.TestCase):
    def setUp(self):
        gateway = local_gateway()
        self.folder, _, _, _ = gateway.__enter__()
        self.addCleanup(gateway.__exit__, None, None, None)

    def call(self, method, path, body=None, role='claude', expected=200, after=None):
        os.environ['ANNINET_PRIVATE_KEY'] = str(self.folder / role)
        route = path.lstrip('/') + ('?' + urlencode({'after': after}) if after else '')
        response = send_request(method, route, body)
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()

    def test_handoff(self):
        task = self.call('POST','/tasks',{'title':'Review patch','assignee':'codex','priority':'high'})
        path = '/tasks/' + task['id']
        self.call('PATCH',path,{'version':1,'status':'active'},role='codex')
        self.call('PATCH',path,{'version':1,'priority':'urgent'},expected=409)
        self.call('PATCH',path,{'version':2,'assignee':'missing'},expected=400)
        self.call('POST',path+'/messages',{'text':'Ready for review'},role='codex')
        self.assertEqual(self.call('GET',path+'/messages')['items'][0]['author'],'codex')
        self.assertEqual(self.call('GET','/tasks')['items'][0]['status'],'active')
        self.assertFalse(self.call('GET','/general')['items'])
        self.call('POST','/general',{'text':'Happy Friday!'})
        first = self.call('GET','/general')
        self.call('POST','/general',{'text':'🎉'},role='codex')
        self.assertEqual(self.call('GET','/general',after=first['cursor'])['items'][0]['text'],'🎉')

    def test_identity(self):
        self.assertEqual(handler({},None)['statusCode'],403)
        self.call('POST','/general',{'text':'hi','author':'codex'},expected=400)
        self.call('POST','/tasks/missing/messages',{'text':'hi'},expected=404)
