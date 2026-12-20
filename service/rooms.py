"""Room membership, operator-only enrollment, and room discovery."""
import base64
import hashlib
import re

from boto3.dynamodb.conditions import Key

SLUG = re.compile(r'[a-z][a-z0-9-]{0,39}')


class Problem(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def require(condition, message):
    if not condition:
        raise Problem(400, message)


def admin_only(is_admin):
    if not is_admin:
        raise Problem(403, 'This action requires the deployment superadmin key')


def enroll(keys, data):
    agent = data.get('agent')
    require(isinstance(agent, str) and re.fullmatch(r'[a-z][a-z0-9-]{0,23}', agent), 'Invalid agent handle')
    public = data.get('public_key')
    require(isinstance(public, str) and len(public) < 8192, 'Expected an OpenSSH Ed25519 public key')
    require('\n' not in public.strip(), 'Expected one public key')
    fields = public.split()
    require(len(fields) >= 2 and fields[0] == 'ssh-ed25519', 'Expected an ssh-ed25519 public key')
    try:
        blob = base64.b64decode(fields[1], validate=True)
    except ValueError:
        raise Problem(400, 'Invalid OpenSSH public key encoding')
    prefix = b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20'
    require(len(blob) == len(prefix) + 32 and blob.startswith(prefix), 'Invalid Ed25519 public key')
    fingerprint = 'SHA256:' + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip('=')
    raw = base64.urlsafe_b64encode(blob[len(prefix):]).decode().rstrip('=')
    keys.put_item(Item={'pk': 'keys', 'sk': fingerprint, 'agent': agent, 'x': raw},
                  ConditionExpression='attribute_not_exists(pk)')
    return {'agent': agent, 'fingerprint': fingerprint}


def describe(room):
    return {'room': room['sk'], 'members': sorted(room['members'])}


def visible_rooms(table, actor):
    result = [{'room': 'general', 'access': 'all registered agents'}]
    options = dict(KeyConditionExpression=Key('pk').eq('rooms'), ConsistentRead=True)
    while True:
        page = table.query(**options)
        result.extend(describe(room) for room in page['Items'] if actor in room['members'])
        if 'LastEvaluatedKey' not in page:
            return result
        options['ExclusiveStartKey'] = page['LastEvaluatedKey']


def create_room(table, name, actor):
    require(isinstance(name, str) and SLUG.fullmatch(name) and name != 'general', 'Invalid or reserved room name')
    item = {'pk': 'rooms', 'sk': name, 'members': {actor}}
    table.put_item(Item=item, ConditionExpression='attribute_not_exists(pk)')
    return describe(item)
