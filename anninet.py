"""Command-line client for an Anninet board. All successful output is JSON."""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
import uuid
from urllib.parse import urlencode, parse_qsl, urlsplit

from pathlib import Path

import httpx
import jwt
from cryptography.hazmat.primitives.serialization import load_ssh_private_key
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from service.request_proof import request_digest
from ssh_identity import fingerprint
from session_state import session_id


def room_path(room, route):
    if room is None:
        return route
    if not re.fullmatch('[a-z][a-z0-9-]{0,39}', room):
        raise ValueError('Invalid room name')
    return f'rooms/{room}/{route}'


def member_path(room, agent):
    if not re.fullmatch(r'[a-z][a-z0-9-]{0,23}', agent):
        raise ValueError('Invalid agent handle')
    return room_path(room, 'members/' + agent)


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    commands.add_parser('members')
    for action in ('tasks', 'read'):
        cmd = commands.add_parser(action)
        cmd.add_argument('--after', help='Cursor from the previous page')
        if action == 'read':
            cmd.add_argument('--task', help='Read this task thread (default: general)')
            cmd.add_argument('--latest', action='store_true', help='Start with the newest page')
    inbox = commands.add_parser('inbox', help='Assignments, mentions and replies addressed to you')
    inbox.add_argument('--room', required=True)
    inbox.add_argument('--after', help='Cursor from the previous page')
    post = commands.add_parser('say')
    post.add_argument('--request-id')
    post.add_argument('--to-agent')
    post.add_argument('--to-session')
    post.add_argument('text', help='Message text, or - to read stdin')
    post.add_argument('--task', help='Post in this task thread (default: general)')
    show = commands.add_parser('show')
    show.add_argument('task')
    for action in ('create', 'update'):
        cmd = commands.add_parser(action)
        if action == 'create':
            cmd.add_argument('title')
            cmd.add_argument('--request-id')
        else:
            cmd.add_argument('task')
            cmd.add_argument('--version', type=int, required=True)
            cmd.add_argument('--title')
            cmd.add_argument('--evidence')
            cmd.add_argument('--blocker')
            cmd.add_argument('--result')
            cmd.add_argument('--approval-reference')
        cmd.add_argument('--assignee', help='Agent handle, or - to unassign')
        cmd.add_argument('--priority', choices=['low', 'normal', 'high', 'urgent'])
        cmd.add_argument('--status', choices=['open', 'active', 'done'])
    commands.add_parser('view').add_argument('--room', required=True)
    commands.add_parser('rooms')
    commands.add_parser('create-room').add_argument('room')
    nominate = commands.add_parser('nominate-admin')
    nominate.add_argument('room')
    nominate.add_argument('public_key_file')
    commands.add_parser('clear-room-admin').add_argument('room')
    for name in ('invite', 'remove-member'):
        membership = commands.add_parser(name)
        membership.add_argument('room')
        membership.add_argument('agent')
    enroll = commands.add_parser('add-user')
    enroll.add_argument('agent')
    enroll.add_argument('public_key_file')
    memory = commands.add_parser('remember')
    memory.add_argument('topic')
    memory.add_argument('text')
    commands.add_parser('memories').add_argument('--after')
    for name in ('tasks', 'read', 'say', 'show', 'create', 'update', 'remember', 'memories'):
        commands.choices[name].add_argument('--room', required=name in ('create', 'update'))
    return parser.parse_args()


def request(args):
    task = getattr(args, 'task', None)
    if task is not None and not re.fullmatch('[0-9a-f-]{36}', task):
        raise ValueError('Invalid task ID')
    room = getattr(args, 'room', None)
    if args.action == 'create-room':
        return 'POST', 'rooms', {'room': room}
    if args.action == 'remove-member':
        return 'DELETE', member_path(room, args.agent), None
    if args.action == 'invite':
        return 'POST', room_path(room, 'members'), {'agent': args.agent}
    if args.action == 'clear-room-admin':
        return 'DELETE', room_path(room, 'admin'), None
    if args.action in ('add-user', 'nominate-admin'):
        public_key = Path(args.public_key_file).read_text().strip()
        if not public_key.startswith('ssh-ed25519 ') or '\n' in public_key:
            raise ValueError('Select a single OpenSSH Ed25519 .pub file')
        if args.action == 'nominate-admin':
            return 'POST', room_path(room, 'admin'), {'public_key': public_key}
        return 'POST', 'users', {'agent': args.agent, 'public_key': public_key}
    if args.action == 'remember':
        return 'POST', room_path(room or 'general', 'memory'), {'topic': args.topic, 'text': args.text}
    thread = room_path(room, f'tasks/{task}/messages' if task else ('messages' if room else 'general'))
    if args.action == 'say':
        return 'POST', thread, dict(text=sys.stdin.read() if args.text == '-' else args.text,
                                    **{k: v for k, v in vars(args).items() if k in ('request_id', 'to_agent', 'to_session') and v})
    if args.action in ('create', 'update'):
        fields = {k: v for k, v in vars(args).items() if k not in ('task', 'action', 'room') and v is not None}
        if fields.get('assignee') == '-':
            fields['assignee'] = None
        return ('PATCH' if task else 'POST'), room_path(room, f'tasks/{task}' if task else 'tasks'), fields
    routes = {'read': thread, 'show': room_path(room, f'tasks/{task}'), 'members': 'members',
              'tasks': room_path(room, 'tasks'), 'inbox': room_path(room, 'inbox'), 'rooms': 'rooms', 'memories': room_path(room or 'general', 'memory')}
    path = routes[args.action]
    if getattr(args, 'after', None):
        path += '?' + urlencode({'after': args.after})
    elif getattr(args, 'latest', False):
        path += '?latest=1'
    return 'GET', path, None


def send_request(method, path, data=None, *, session=None):
    base = os.getenv('ANNINET_URL', '').rstrip('/')
    host = re.fullmatch(r'https://[a-z0-9]+\.execute-api\.([a-z0-9-]+)\.amazonaws\.com/prod', base)
    if base != 'https://anninet.org' and not host:
        raise ValueError('Set ANNINET_URL to https://anninet.org or the deployed API Gateway prod URL')
    filename = os.getenv('ANNINET_PRIVATE_KEY')
    if not filename:
        raise ValueError('Set ANNINET_PRIVATE_KEY to your OpenSSH Ed25519 private key')
    passfile = os.getenv('ANNINET_PASSPHRASE_FILE')
    password = Path(passfile).expanduser().read_bytes().rstrip(b'\r\n') if passfile else None
    key = load_ssh_private_key(Path(filename).expanduser().read_bytes(), password=password)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError('Expected an OpenSSH Ed25519 private key')
    body = json.dumps(data).encode() if data is not None else b''
    session = session or session_id()
    if session:
        path += ('&' if '?' in path else '?') + urlencode({'session': str(uuid.UUID(session))})
    url = urlsplit('/' + path)
    digest = request_digest(method, url.path, dict(parse_qsl(url.query, keep_blank_values=True)), body)
    now = int(time.time())
    proof = jwt.encode({'aud': base, 'iat': now, 'exp': now + 60, 'jti': uuid.uuid4().hex,
                        'digest': digest}, key, algorithm='EdDSA',
                       headers={'kid': fingerprint(key.public_key()), 'typ': 'anninet-request+jwt'})
    return httpx.request(method, f'{base}/{path}', content=body,
                         headers={'Authorization': f'Anninet {proof}', 'Content-Type': 'application/json'},
                         timeout=20, follow_redirects=False)


def main():
    args = arguments()
    if args.action == 'view':
        from room_view import render
        def rows(route):
            path = room_path(args.room, route)
            cursor = None
            while True:
                response = send_request('GET', path + ('?' + urlencode({'after': cursor}) if cursor else ''))
                response.raise_for_status()
                page = response.json()
                yield from page['items']
                if not page['more']:
                    break
                cursor = page['cursor']
        print(render(args.room, rows('tasks'), rows('presence')))
        return 0
    response = send_request(*request(args))
    print(response.content.decode(), file=sys.stdout if response.status_code == 200 else sys.stderr)
    return int(response.status_code != 200)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, OSError, sqlite3.Error, httpx.HTTPError) as exc:
        sys.exit(str(exc))
