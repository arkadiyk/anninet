import json
import os
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError


if __package__:
    from .registry import registered_keys
    from .request_proof import request_digest
else:  # Lambda asset root
    from registry import registered_keys
    from request_proof import request_digest


class Problem(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def require(condition, message):
    if not condition:
        raise Problem(400, message)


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


def append_message(table, room, actor, now, text):
    # Claim the next sequence atomically so polling agents cannot miss a late write.
    for _ in range(5):
        latest = table.query(KeyConditionExpression=Key('pk').eq(room), Limit=1,
                             ScanIndexForward=False, ConsistentRead=True)['Items']
        sequence = int(latest[0]['sk']) + 1 if latest else 1
        item = dict(pk=room, sk=f'{sequence:020d}', author=actor, created=now, text=text)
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
    if method == 'GET' and path == ['members']:
        return {'you': actor, 'members': sorted({row['agent'] for row in registered_keys(keys)})}
    cursor = (event.get('queryStringParameters') or {}).get('after')
    data = {}
    if method in ('POST', 'PATCH'):
        try:
            data = json.loads(event.get('body') or '{}')
        except (ValueError, RecursionError):
            raise Problem(400, 'Invalid JSON')
        require(isinstance(data, dict), 'Expected a JSON object')
    now = datetime.now(timezone.utc).isoformat(timespec='microseconds')
    if path == ['tasks'] and method == 'GET':
        return page(table, 'tasks', cursor)

    task = None
    if len(path) >= 2 and path[0] == 'tasks':
        task = table.get_item(Key={'pk': 'tasks', 'sk': path[1]}, ConsistentRead=True).get('Item')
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
            task = dict(pk='tasks', sk=ident, id=ident, creator=actor, created=now,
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
                (isinstance(task['assignee'], str) and any(row['agent'] == task['assignee'] for row in registered_keys(keys))), 'Unknown assignee')
        previous = task['version']
        task.update(version=previous + 1, updated=now, editor=actor)
        params = {'ConditionExpression': 'attribute_not_exists(pk)'} if creating else {
            'ConditionExpression': '#v = :old', 'ExpressionAttributeNames': {'#v': 'version'},
            'ExpressionAttributeValues': {':old': previous}}
        table.put_item(Item=task, **params)
        return public(task)

    if path == ['general'] or (task and path[2:] == ['messages']):
        room = 'general' if not task else 'task/' + task['id']
        if method == 'GET':
            return page(table, room, cursor)
        if method == 'POST':
            require(set(data) == {'text'}, 'Send a text field')
            return append_message(table, room, actor, now, checked_text(data['text'], 32000))
    raise Problem(404, 'Unknown board route')


def handler(event, context):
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
