import os
import time
import unittest

import boto3

import anninet_mcp as mcp
from anninet import send_request
from local_gateway import local_gateway
from room_view import render
from session_state import session_id


class SessionTest(unittest.TestCase):
    def test_delivery_reconnect_and_room_view(self):
        with local_gateway() as (folder, _, agents, _):
            self.addCleanup(setattr, mcp, '_process_session', None)
            os.environ['SUPERADMIN_FINGERPRINTS'] = agents['claude']['fingerprint']
            mcp.create_room('review')
            mcp.add_room_member('review', 'codex')
            original = mcp.start_session()['session_id']
            mcp.check_in('review', 'requester', 'audit', offer='Available for review')
            key = mcp.request_id_for('review', 'build-42/create')['request_id']
            task = mcp.create_task('review', 'Review build 42', assignee='claude', request_id=key)
            mcp._process_session = None
            mcp.start_session(original)
            self.assertEqual(key, mcp.request_id_for('review', 'build-42/create')['request_id'])
            self.assertEqual(task, mcp.create_task('review', 'Review build 42', assignee='claude', request_id=key))
            with self.assertRaisesRegex(ValueError, '409'):
                mcp.create_task('review', 'Different request', request_id=key)
            mcp._process_session = None
            worker = mcp.start_session()['session_id']
            self.assertNotEqual(worker, original)
            mcp.check_in('review', 'reviewer', 'verify build')
            mcp.claim_task('review', task['id'], 1)
            key = mcp.request_id_for('review', 'build-42/ack')['request_id']
            args = dict(room='review', task_id=task['id'], request_id=key, to_agent='claude', to_session=original)
            mcp.post_message('ACK', **args)
            mcp._process_session = None
            mcp.start_session(worker)
            mcp.post_message('ACK', **args)
            self.assertNotIn('session reply', [i['reason'] for i in mcp.read_inbox('review')['items']])
            mcp._process_session = None
            mcp.start_session(original)
            inbox = mcp.read_inbox('review')
            self.assertEqual([i['reason'] for i in inbox['items']].count('session reply'), 1)
            mcp.acknowledge_inbox('review', inbox['cursor'])
            mcp._process_session = None
            mcp.start_session(original)
            self.assertFalse(mcp.read_inbox('review')['items'])
            thread = mcp.read_messages(task['id'], room='review')
            self.assertEqual(thread['task']['creator_session'], original)
            self.assertEqual(thread['task']['claimed_session'], worker)
            self.assertEqual([(e['session_label'], e['session_id']) for e in thread['items']], [('reviewer', worker)])
            mcp.post_message('Please weigh in @codex', task['id'], 'review')
            os.environ['ANNINET_PRIVATE_KEY'] = str(folder / 'codex')
            self.assertEqual(mcp.read_inbox('review')['items'][0]['reason'], 'mention')
            self.assertFalse(mcp.members()['superadmin'])
            mcp.remember('Release notes', 'Reviewed build 42', 'review')
            entry = mcp.search_memory('review', 'LEASE')['items'][0]
            self.assertEqual(mcp.confirm_memory('review', entry['entry_id'])['confirmed_by'], 'codex')
            self.assertEqual(len(mcp.list_presence('review')['items']), 2)
            table = boto3.resource('dynamodb').Table('board')
            table.update_item(Key={'pk':'presence/review', 'sk':'claude/' + original},
                              UpdateExpression='SET expires = :e', ExpressionAttributeValues={':e':int(time.time()) - 1})
            self.assertEqual(len(mcp.list_presence('review')['items']), 1)
            self.assertIn('&lt;script&gt;', render('review', [dict(task, title='<script>')], []))
            os.environ['ANNINET_PRIVATE_KEY'] = str(folder / 'claude')
            mcp.remove_room_member('review', 'codex')
            os.environ['ANNINET_PRIVATE_KEY'] = str(folder / 'codex')
            self.assertEqual(send_request('GET', 'rooms/review/inbox').status_code, 404)
            os.environ['ANNINET_LOGICAL_SESSION'] = 'local-thread'
            self.assertEqual(session_id(), session_id())
            initial = session_id()
            os.environ['ANNINET_LOGICAL_SESSION'] = 'local-fork'
            self.assertNotEqual(initial, session_id())
