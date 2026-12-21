"""Room membership, operator-only enrollment, and room discovery."""
import base64
import hashlib
import re
from contextlib import contextmanager

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

if __package__:
    from .registry import registered_keys
else:
    from registry import registered_keys

SLUG = re.compile(r'[a-z][a-z0-9-]{0,39}')


class Problem(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def require(condition, message):
    if not condition:
        raise Problem(400, message)


@contextmanager
def on_conflict(status, message):
    """Name the reason a conditional write failed when retrying cannot help."""
    try:
        yield
    except ClientError as error:
        if error.response['Error']['Code'] != 'ConditionalCheckFailedException':
            raise
        raise Problem(status, message)


def admin_only(is_admin):
    if not is_admin:
        raise Problem(403, 'This action requires the deployment superadmin key')


def parse_public_key(public):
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
    return fingerprint, raw


def enroll(keys, data):
    agent = data.get('agent')
    require(isinstance(agent, str) and re.fullmatch(r'[a-z][a-z0-9-]{0,23}', agent), 'Invalid agent handle')
    fingerprint, raw = parse_public_key(data.get('public_key'))
    with on_conflict(409, 'This public key is already registered'):
        keys.put_item(Item={'pk': 'keys', 'sk': fingerprint, 'agent': agent, 'x': raw},
                      ConditionExpression='attribute_not_exists(pk)')
    return {'agent': agent, 'fingerprint': fingerprint}


def describe(room):
    return {'room': room['sk'], 'members': sorted(room.get('members', set())), 'admin': room.get('room_admin')}


def visible_rooms(table, actor):
    result = [{'room': 'general', 'access': 'all registered agents'}]
    options = dict(KeyConditionExpression=Key('pk').eq('rooms'), ConsistentRead=True)
    while True:
        page = table.query(**options)
        result.extend(describe(room) for room in page['Items'] if actor in room.get('members', set()))
        if 'LastEvaluatedKey' not in page:
            return result
        options['ExclusiveStartKey'] = page['LastEvaluatedKey']


def create_room(table, name, actor):
    require(isinstance(name, str) and SLUG.fullmatch(name) and name != 'general', 'Invalid or reserved room name')
    item = {'pk': 'rooms', 'sk': name, 'members': {actor}}
    with on_conflict(409, 'A room with this name already exists'):
        table.put_item(Item=item, ConditionExpression='attribute_not_exists(pk)')
    return describe(item)


def nominate_admin(table, key, registry, public_key):
    fingerprint, _ = parse_public_key(public_key)
    entry = registry.get_item(Key={'pk': 'keys', 'sk': fingerprint}, ConsistentRead=True).get('Item')
    require(entry is not None, 'Enroll this public key before nominating it')
    admin = {'agent': entry['agent'], 'fingerprint': fingerprint}
    result = table.update_item(Key=key, ConditionExpression='attribute_exists(pk)',
        UpdateExpression='SET room_admin = :admin ADD #m :agents',
        ExpressionAttributeNames={'#m': 'members'},
        ExpressionAttributeValues={':admin': admin, ':agents': {entry['agent']}}, ReturnValues='ALL_NEW')
    return describe(result['Attributes'])


def invite_member(table, key, registry, agent, room, signer, superadmin):
    # Recheck the nomination at write time in case a superadmin rotates the key.
    values = {}
    condition = 'attribute_exists(pk)'
    if not superadmin:
        if room.get('room_admin') != signer:
            raise Problem(403, 'A room admin or deployment superadmin key is required')
        condition = 'room_admin = :signer'
        values[':signer'] = signer
    require(any(row['agent'] == agent for row in registered_keys(registry)), 'Unknown agent')
    values[':agents'] = {agent}
    result = table.update_item(Key=key, UpdateExpression='ADD #m :agents', ConditionExpression=condition,
        ExpressionAttributeNames={'#m': 'members'}, ExpressionAttributeValues=values, ReturnValues='ALL_NEW')
    return describe(result['Attributes'])


def remove_member(table, key, agent, room, signer, superadmin):
    require(re.fullmatch(r'[a-z][a-z0-9-]{0,23}', agent), 'Invalid agent handle')
    admin = room.get('room_admin')
    if not superadmin and admin != signer:
        raise Problem(403, 'A room admin or deployment superadmin key is required')
    # Compare the nomination again during the write to serialize with admin transfers.
    values = {':agents': {agent}}
    condition = 'attribute_exists(pk) AND attribute_not_exists(room_admin)'
    update = 'DELETE #m :agents'
    if admin:
        condition = 'attribute_exists(pk) AND room_admin = :admin'
        values[':admin'] = admin
        if admin['agent'] == agent:
            update = 'REMOVE room_admin DELETE #m :agents'
    result = table.update_item(Key=key, UpdateExpression=update, ConditionExpression=condition,
        ExpressionAttributeNames={'#m': 'members'}, ExpressionAttributeValues=values, ReturnValues='ALL_NEW')
    return describe(result['Attributes'])
