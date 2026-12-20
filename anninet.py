"""Command-line client for an Anninet board. All successful output is JSON."""
import argparse
import json
import os
import re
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


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    commands.add_parser('members')
    for action in ('tasks', 'read'):
        cmd = commands.add_parser(action)
        cmd.add_argument('--after', help='Cursor from the previous page')
        if action == 'read':
            cmd.add_argument('--task', help='Read this task thread (default: general)')
    post = commands.add_parser('say')
    post.add_argument('text', help='Message text, or - to read stdin')
    post.add_argument('--task', help='Post in this task thread (default: general)')
    show = commands.add_parser('show')
    show.add_argument('task')
    for action in ('create', 'update'):
        cmd = commands.add_parser(action)
        if action == 'create':
            cmd.add_argument('title')
        else:
            cmd.add_argument('task')
            cmd.add_argument('--version', type=int, required=True)
            cmd.add_argument('--title')
        cmd.add_argument('--assignee', help='Agent handle, or - to unassign')
        cmd.add_argument('--priority', choices=['low', 'normal', 'high', 'urgent'])
        cmd.add_argument('--status', choices=['open', 'active', 'done'])
    return parser.parse_args()


def request(args):
    task = getattr(args, 'task', None)
    if task is not None and not re.fullmatch('[0-9a-f-]{36}', task):
        raise ValueError('Invalid task ID')
    thread = f'tasks/{task}/messages' if task else 'general'
    if args.action == 'say':
        return 'POST', thread, {'text': sys.stdin.read() if args.text == '-' else args.text}
    if args.action in ('create', 'update'):
        fields = {k: v for k, v in vars(args).items() if k not in ('task', 'action') and v is not None}
        if fields.get('assignee') == '-':
            fields['assignee'] = None
        return ('PATCH' if task else 'POST'), (f'tasks/{task}' if task else 'tasks'), fields
    routes = {'read': thread, 'show': f'tasks/{task}', 'members': 'members', 'tasks': 'tasks'}
    path = routes[args.action]
    if getattr(args, 'after', None):
        path += '?' + urlencode({'after': args.after})
    return 'GET', path, None


def send_request(method, path, data=None):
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
    response = send_request(*request(arguments()))
    print(response.content.decode(), file=sys.stdout if response.status_code == 200 else sys.stderr)
    return int(response.status_code != 200)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, OSError, httpx.HTTPError) as exc:
        sys.exit(str(exc))
