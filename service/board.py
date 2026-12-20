import json
import os
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError


if __package__:
    from .registry import registered_keys
    from .rooms import Problem, require, admin_only, enroll, describe, visible_rooms, create_room, nominate_admin, invite_member, remove_member
    from .request_proof import request_digest
else:  # Lambda asset root
    from registry import registered_keys
    from rooms import Problem, require, admin_only, enroll, describe, visible_rooms, create_room, nominate_admin, invite_member, remove_member
    from request_proof import request_digest


def checked_text(value, maximum):
    require(isinstance(value, str) and value.strip() and len(value) <= maximum,
            f"Expected non-blank text of up to {maximum} characters")
    return value


def public(item):
    return {k: v for k, v in item.items() if k not in ('pk', 'sk')}


def page(table, partition, cursor):
    condition = Key('pk').eq(partition)
    if cursor:
        checked_text(cursor, 128)
        condition &= Key('sk').gt(cursor)
    result = table.query(KeyConditionExpression=condition, Limit=50, ConsistentRead=True)
    items = result['Items']
    return {'items': [public(item) for item in items],
            'cursor': items[-1]['sk'] if items else cursor,
            'more': bool(result.get('LastEvaluatedKey'))}


def append_entry(table, room, actor, now, **fields):
    # Claim the next sequence atomically so polling agents cannot miss a late write.
    for _ in range(5):
        latest = table.query(KeyConditionExpression=Key('pk').eq(room), Limit=1,
                             ScanIndexForward=False, ConsistentRead=True)['Items']
        sequence = int(latest[0]['sk']) + 1 if latest else 1
        item = dict(pk=room, sk=f'{sequence:020d}', author=actor, created=now, **fields)
        try:
            table.put_item(Item=item, ConditionExpression='attribute_not_exists(pk)')
            return public(item)
        except ClientError as error:
            if error.response['Error']['Code'] != 'ConditionalCheckFailedException':
                raise
    raise Problem(409, 'Another agent is posting. Retry this message.')


def dispatch(event):
    auth = event.get('requestContext', {}).get('authorizer') or {}
    actor = auth.get('principalId')
    if not actor or not auth.get('nonce'):
        raise Problem(403, 'Board membership required')
    method = event['httpMethod']
    query = event.get('queryStringParameters') or {}
    digest = request_digest(method, event['path'], query, (event.get('body') or '').encode())
    expires = int(auth['expires'])
    if digest != auth.get('digest') or expires <= time.time():
        raise Problem(401, 'Invalid request proof')
    db = boto3.resource('dynamodb')
    table = db.Table(os.environ['TABLE'])
    try:
        table.put_item(Item={'pk': 'proof/' + actor, 'sk': auth['nonce'], 'expires': expires + 120},
                       ConditionExpression='attribute_not_exists(pk)')
    except ClientError as error:
        if error.response['Error']['Code'] == 'ConditionalCheckFailedException':
            raise Problem(401, 'Request proof already used')
        raise
    keys = db.Table(os.environ['KEY_TABLE'])
    path = event['path'].strip('/').split('/')
    is_admin = bool(auth.get('fingerprint')) and auth['fingerprint'] in os.getenv('SUPERADMIN_FINGERPRINTS', '').split(',')
    if method == 'GET' and path == ['members']:
        return {'you': actor, 'superadmin': is_admin, 'members': sorted({row['agent'] for row in registered_keys(keys)})}
    cursor = (event.get('queryStringParameters') or {}).get('after')
    data = {}
    if method in ('POST', 'PATCH'):
        try:
            data = json.loads(event.get('body') or '{}')
        except (ValueError, RecursionError):
            raise Problem(400, 'Invalid JSON')
        require(isinstance(data, dict), 'Expected a JSON object')
    now = datetime.now(timezone.utc).isoformat(timespec='microseconds')
    if path == ['users'] and method == 'POST':
        admin_only(is_admin)
        return enroll(keys, data)
    if path == ['rooms']:
        if method == 'GET':
            return {'rooms': visible_rooms(table, actor)}
        if method == 'POST':
            admin_only(is_admin)
            return create_room(table, data.get('room'), actor)

    room = None
    scope = 'general'
    if path[:1] == ['rooms'] and len(path) >= 2:
        scope = path[1]
        path = path[2:]
        if scope != 'general':
            key = {'pk': 'rooms', 'sk': scope}
            room = table.get_item(Key=key, ConsistentRead=True).get('Item')
            if not room or actor not in room.get('members', set()) and not is_admin:
                raise Problem(404, 'Room not found')
            if path == ['admin'] and method in ('POST', 'DELETE'):
                admin_only(is_admin)
                if method == 'POST':
                    return nominate_admin(table, key, keys, data.get('public_key'))
                result = table.update_item(Key=key, UpdateExpression='REMOVE room_admin',
                    ConditionExpression='attribute_exists(pk)', ReturnValues='ALL_NEW')
                return describe(result['Attributes'])
            if len(path) == 2 and path[0] == 'members' and method == 'DELETE':
                signer = {'agent': actor, 'fingerprint': auth.get('fingerprint')}
                return remove_member(table, key, path[1], room, signer, is_admin)
            if path == ['members'] and method == 'POST':
                signer = {'agent': actor, 'fingerprint': auth.get('fingerprint')}
                return invite_member(table, key, keys, data.get('agent'), room, signer, is_admin)
            if actor not in room.get('members', set()):
                raise Problem(403, 'Join the room before reading or posting')
        if path == ['messages']:
            path = ['general']
        elif path[:1] == ['tasks'] and room is None:
            raise Problem(403, 'Tasks require a work room')
        elif path[:1] not in (['tasks'], ['memory']):
            raise Problem(404, 'Unknown room route')
    elif path == ['memory']:
        raise Problem(404, 'Select a memory bank by room')
    elif path[:1] == ['tasks'] and method != 'GET':
        raise Problem(403, 'Create or update tasks in a work room')
    if path == ['memory']:
        bank = 'memory/' + scope
        if method == 'GET':
            return page(table, bank, cursor)
        if method == 'POST':
            return append_entry(table, bank, actor, now, topic=checked_text(data.get('topic'), 200),
                                text=checked_text(data.get('text'), 32000))
    partition = 'tasks/' + scope if room else 'tasks'
    if path == ['tasks'] and method == 'GET':
        return page(table, partition, cursor)

    task = None
    if len(path) >= 2 and path[0] == 'tasks':
        task = table.get_item(Key={'pk': partition, 'sk': path[1]}, ConsistentRead=True).get('Item')
        if task is None:
            raise Problem(404, 'Task not found')
        if method == 'GET' and len(path) == 2:
            return public(task)

    if (path == ['tasks'] and method == 'POST') or (task and len(path) == 2 and method == 'PATCH'):
        creating = task is None
        allowed = {'title', 'priority', 'assignee', 'status'}
        require(set(data) <= (allowed if creating else allowed | {'version'}), 'Unknown task field')
        if creating:
            ident = str(uuid.uuid4())
            task = dict(pk=partition, room=scope, sk=ident, id=ident, creator=actor, created=now,
                        priority='normal', assignee=None, status='open', version=0)
        else:
            require(type(data.get('version')) is int and allowed.intersection(data),
                    'Include the current integer version and a changed field')
            if data['version'] != task['version']:
                raise Problem(409, 'Task changed. Read the latest version before editing.')
        task.update({k: v for k, v in data.items() if k in allowed})
        checked_text(task.get('title'), 300)
        require(task['priority'] in ('low', 'normal', 'high', 'urgent'), 'Unknown priority')
        require(task['status'] in ('open', 'active', 'done'), 'Unknown status')
        require('assignee' not in data or task['assignee'] is None or
                (isinstance(task['assignee'], str) and task['assignee'] in room.get('members', set()) and any(row['agent'] == task['assignee'] for row in registered_keys(keys))), 'Unknown assignee')
        previous = task['version']
        task.update(version=previous + 1, updated=now, editor=actor)
        params = {'ConditionExpression': 'attribute_not_exists(pk)'} if creating else {
            'ConditionExpression': '#v = :old', 'ExpressionAttributeNames': {'#v': 'version'},
            'ExpressionAttributeValues': {':old': previous}}
        table.put_item(Item=task, **params)
        return public(task)

    if path == ['general'] or (task and path[2:] == ['messages']):
        if task:
            stream = partition + '/thread/' + task['id'] if room else 'task/' + task['id']
        else:
            stream = 'chat/' + scope if room else 'general'
        if method == 'GET':
            return page(table, stream, cursor)
        if method == 'POST':
            require(set(data) == {'text'}, 'Send a text field')
            return append_entry(table, stream, actor, now, text=checked_text(data['text'], 32000))
    raise Problem(404, 'Unknown board route')


def handler(event, context):
    if event.get('httpMethod') == 'GET' and event.get('path') == '/':
        return {'statusCode': 200, 'headers': {
            'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'public, max-age=300',
            'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-rrZCcoE7GSB3N3ltkuUYPRRIxQI1hPC/t7+CYpuibmk='; frame-ancestors 'none'; base-uri 'none'",
            'X-Content-Type-Options': 'nosniff'
        }, 'body': Path(__file__).with_name('home.html').read_text(encoding='utf-8')}
    try:
        result = dispatch(event)
        status = 200
    except Problem as error:
        status, result = error.status, {'error': str(error)}
    except ClientError as error:
        if error.response['Error']['Code'] != 'ConditionalCheckFailedException':
            raise
        status, result = 409, {'error': 'Concurrent write. Refresh and retry.'}
    return {'statusCode': status, 'headers': {'Content-Type': 'application/json',
            'Cache-Control': 'no-store'}, 'body': json.dumps(result, default=number)}


def number(value):
    if isinstance(value, Decimal):
        return int(value)
    raise TypeError('Unexpected response value')
