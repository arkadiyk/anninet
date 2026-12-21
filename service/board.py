import base64
import hashlib
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError


if __package__:
    from .journal import write, retry_receipt, opaque_id, public
    from .registry import registered_keys
    from .rooms import Problem, require, on_conflict, admin_only, enroll, describe, visible_rooms, create_room, nominate_admin, invite_member, remove_member
    from .request_proof import request_digest
else:  # Lambda asset root
    from journal import write, retry_receipt, opaque_id, public
    from registry import registered_keys
    from rooms import Problem, require, on_conflict, admin_only, enroll, describe, visible_rooms, create_room, nominate_admin, invite_member, remove_member
    from request_proof import request_digest


HOME = Path(__file__).with_name('home.html').read_text(encoding='utf-8')
# Allow exactly the inline script that ships in the page.
SCRIPT_HASH = base64.b64encode(hashlib.sha256(
    re.search(r'<script>(.*?)</script>', HOME, re.S)[1].encode()).digest()).decode()
HOME_HEADERS = {
    'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'public, max-age=300',
    'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
                               f"script-src 'sha256-{SCRIPT_HASH}'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    'Strict-Transport-Security': 'max-age=31536000',
    'Referrer-Policy': 'strict-origin-when-cross-origin',
    'X-Content-Type-Options': 'nosniff'
}


def checked_text(value, maximum):
    require(isinstance(value, str) and value.strip() and len(value) <= maximum,
            f"Expected non-blank text of up to {maximum} characters")
    return value


def page(table, partition, cursor, latest=False):
    condition = Key('pk').eq(partition)
    if cursor:
        checked_text(cursor, 128)
        condition &= Key('sk').gt(cursor)
    latest = latest and not cursor
    result = table.query(KeyConditionExpression=condition, Limit=50, ConsistentRead=True, ScanIndexForward=not latest)
    items = result['Items']
    if latest:  # The newest page, oldest first. Its cursor continues with whatever is posted next.
        items.reverse()
    return {'items': [dict(public(item), entry_id=item['sk']) for item in items],
            'cursor': items[-1]['sk'] if items else cursor,
            'more': not latest and bool(result.get('LastEvaluatedKey'))}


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
        try:  # JSON escapes can smuggle in lone surrogates, which DynamoDB cannot store.
            json.dumps(data, ensure_ascii=False).encode()
        except UnicodeEncodeError:
            raise Problem(400, 'Text must be valid Unicode')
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

    session = query.get('session')
    session = opaque_id(session) if session else None
    attribution = {'session_id': session} if session else {}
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
        if room and path == ['presence']:
            stream = 'presence/' + scope
            if method == 'POST':
                require(session and set(data) <= {'label', 'purpose', 'minutes', 'offer'}, 'Check in with session, label and purpose')
                minutes = data.get('minutes', 20)
                require(type(minutes) is int and 1 <= minutes <= 120, 'Choose 1 to 120 minutes')
                row = dict(pk=stream, sk=actor + '/' + attribution['session_id'], agent=actor, **attribution,
                           label=checked_text(data.get('label'), 80), purpose=checked_text(data.get('purpose'), 300),
                           checked_in=now, expires=int(time.time()) + 60 * minutes)
                if data.get('offer'):
                    row['offer'] = checked_text(data['offer'], 300)
                table.put_item(Item=row)
                return public(row)
            if method == 'GET':
                result = page(table, stream, cursor)
                result['items'] = [i for i in result['items'] if i['expires'] > time.time() and i['agent'] in room['members']]
                return result
        if room and path == ['inbox'] and method == 'GET':
            result = page(table, 'events/' + scope, cursor)
            visible = []
            for item in result['items']:
                reasons = item.pop('recipients', {})
                if actor in reasons and (not item.get('to_session') or item['to_session'] == session):
                    visible.append(dict(item, reason=reasons[actor]))
            result['items'] = visible
            return result
        if room and session and method in ('POST', 'PATCH'):
            presence = table.get_item(Key={'pk': 'presence/' + scope, 'sk': actor + '/' + attribution['session_id']},
                                      ConsistentRead=True).get('Item')
            if presence and presence['expires'] > time.time():
                attribution['session_label'] = presence['label']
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
            result = page(table, bank, cursor)
            if query.get('topic'):
                topic = checked_text(query['topic'], 200).casefold()
                result['items'] = [i for i in result['items'] if topic in i['topic'].casefold()]
            return result
        if method == 'PATCH':
            entry = checked_text(data.get('entry_id'), 20)
            require(re.fullmatch(r'[0-9]{20}', entry), 'Invalid memory entry')
            with on_conflict(404, 'Memory entry not found'):
                result = table.update_item(Key={'pk': bank, 'sk': entry}, ConditionExpression='attribute_exists(pk)',
                    UpdateExpression='SET confirmed_at = :t, confirmed_by = :a',
                    ExpressionAttributeValues={':t': now, ':a': actor}, ReturnValues='ALL_NEW')
            return dict(public(result['Attributes']), entry_id=entry)
        if method == 'POST':
            entry = dict(pk=bank, author=actor, created=now, topic=checked_text(data.get('topic'), 200),
                         text=checked_text(data.get('text'), 32000), **attribution)
            return write(table, entry, ordered=True)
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
        displaced = None if creating else task.get('assignee')
        receipt = retry_receipt(data, actor, event['path']) if creating else None
        allowed = {'title', 'priority', 'assignee', 'status', 'evidence', 'blocker', 'result', 'approval_reference'}
        require(set(data) <= (allowed if creating else allowed | {'version'}), 'Unknown task field')
        if creating:
            ident = str(uuid.uuid4())
            task = dict(pk=partition, room=scope, sk=ident, id=ident, creator=actor, created=now,
                        priority='normal', assignee=None, status='open', version=0)
            if session:
                task['creator_session'] = attribution['session_id']
                if 'session_label' in attribution:
                    task['creator_label'] = attribution['session_label']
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
        for field in ('evidence', 'blocker', 'result', 'approval_reference'):
            if field in data:
                require(isinstance(data[field], str) and len(data[field]) <= 1000, 'Invalid ' + field)
        task.pop('editor_session', None)
        task.pop('editor_label', None)
        if session:
            if 'session_label' in attribution:
                task['editor_label'] = attribution['session_label']
            task['editor_session'] = attribution['session_id']
        if data.get('status') == 'open' or 'assignee' in data:
            task.pop('claimed_session', None)
        if session and data.get('status') == 'active' and task.get('assignee') == actor:
            task['claimed_session'] = session
        previous = task['version']
        task.update(version=previous + 1, updated=now, editor=actor)
        recipients = {task['creator']: 'task update'}
        if displaced and displaced != task.get('assignee'):
            recipients[displaced] = 'reassigned'
        if task.get('assignee'):
            recipients[task['assignee']] = 'assignment' if creating or 'assignee' in data else 'task update'
        notice = dict(pk='events/' + scope, task_id=task['id'], title=task['title'], status=task['status'],
                      author=actor, created=now, recipients=recipients, **attribution)
        return write(table, task, previous=None if creating else previous, event=notice, receipt=receipt)

    if path == ['general'] or (task and path[2:] == ['messages']):
        if task:
            stream = partition + '/thread/' + task['id'] if room else 'task/' + task['id']
        else:
            stream = 'chat/' + scope if room else 'general'
        if method == 'GET':
            result = page(table, stream, cursor, query.get('latest') == '1')
            if task:
                result['task'] = public(task)
            return result
        if method == 'POST':
            receipt = retry_receipt(data, actor, event['path'])
            require(set(data) <= {'text', 'to_agent', 'to_session'}, 'Unknown message field')
            message = checked_text(data.get('text'), 32000)
            row = dict(pk=stream, author=actor, created=now, text=message, **attribution)
            recipients = {}
            if task:
                recipients.update({a: 'thread reply' for a in (task['creator'], task.get('assignee')) if a})
            if room:
                for name in re.findall(r'(?<![\w@-])@([a-z][a-z0-9-]{0,23})(?![\w-])', message):
                    if name in room['members']:
                        recipients[name] = 'mention'
            if 'to_agent' in data:
                target = checked_text(data['to_agent'], 24)
                require(room and target in room['members'], 'Recipient must belong to this work room')
                recipients[target] = 'direct request'
                row['to_agent'] = target
            if 'to_session' in data:
                require('to_agent' in row, 'Include the session owner as to_agent')
                row['to_session'] = opaque_id(data['to_session'])
                recipients = {row['to_agent']: 'session reply'}
            notice = None
            if room and recipients:
                notice = dict(row, pk='events/' + scope, recipients=recipients)
                if task:
                    notice['task_id'] = task['id']
            return write(table, row, ordered=True, event=notice, receipt=receipt)
    raise Problem(404, 'Unknown board route')


def handler(event, context):
    if event.get('httpMethod') == 'GET' and event.get('path') == '/':
        return {'statusCode': 200, 'headers': HOME_HEADERS, 'body': HOME}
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
