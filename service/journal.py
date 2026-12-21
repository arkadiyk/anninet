"""Commit a board change, ordered inbox event and optional retry receipt together."""
import hashlib
import json
import random
import time
import uuid

import boto3
from boto3.dynamodb.conditions import Key
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

if __package__:
    from .rooms import Problem
else:
    from rooms import Problem


def opaque_id(value):
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise Problem(400, 'Expected a UUID')


def public(item):
    return {k: v for k, v in item.items() if k not in ('pk', 'sk')}


def sequence(table, stream):
    rows = table.query(KeyConditionExpression=Key('pk').eq(stream), Limit=1,
                       ScanIndexForward=False, ConsistentRead=True, ProjectionExpression='sk')['Items']
    return f"{int(rows[0]['sk']) + 1 if rows else 1:020d}"


def write(table, item, *, ordered=False, previous=None, event=None, receipt=None):
    serializer = TypeSerializer()
    client = boto3.client('dynamodb')

    def put(row, version=None):
        params = dict(TableName=table.name, Item={k: serializer.serialize(v) for k, v in row.items()},
                      ConditionExpression='attribute_not_exists(pk)')
        if version is not None:
            params.update(ConditionExpression='#v = :v', ExpressionAttributeNames={'#v': 'version'},
                          ExpressionAttributeValues={':v': serializer.serialize(version)})
        return {'Put': params}

    for attempt in range(5):
        if attempt:  # Spread out writers racing for the same sequence number.
            time.sleep(random.uniform(0, 0.05 * 2 ** attempt))
        if receipt:
            key, signature = receipt
            saved = table.get_item(Key=key, ConsistentRead=True).get('Item')
            if saved:
                if saved['signature'] != signature:
                    raise Problem(409, 'Request ID already used for different content')
                return saved['result']
        if ordered:
            item['sk'] = sequence(table, item['pk'])
        result = public(item)
        ops = [put(item, previous)]
        if event:
            ops.append(put(dict(event, sk=sequence(table, event['pk']), reference=item['sk'])))
        if receipt:
            ops.append(put(dict(key, signature=signature, result=result)))
        try:
            client.transact_write_items(TransactItems=ops)
            return result
        except ClientError as exc:
            if exc.response['Error']['Code'] != 'TransactionCanceledException':
                raise
            reasons = exc.response.get('CancellationReasons', [])
            if any(r.get('Code') not in (None, 'None', 'ConditionalCheckFailed', 'TransactionConflict') for r in reasons):
                raise
            if previous is not None and reasons and reasons[0].get('Code') == 'ConditionalCheckFailed':
                raise Problem(409, 'Task changed. Refresh and retry.')
    raise Problem(409, 'Concurrent write. Retry with the same request ID.')


def retry_receipt(data, actor, path):
    ident = data.pop('request_id', None)
    if ident is None:
        return None
    signature = hashlib.sha256(json.dumps([path, data], sort_keys=True).encode()).hexdigest()
    return {'pk': 'receipts/' + actor, 'sk': opaque_id(ident)}, signature
