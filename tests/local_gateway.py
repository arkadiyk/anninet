"""Connect the real client, JS verifier, and board to Moto for integration tests."""
import json
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import boto3
import httpx
from moto import mock_aws

from agent_keys import manage
from service.board import handler

VERIFY = """
import {authorize} from './auth/authorizer.mjs';
import {readFileSync} from 'node:fs';
const {rows, authorizationToken} = JSON.parse(readFileSync(0,'utf8'));
try {
  const result = await authorize({
    authorizationToken, methodArn:'arn:aws:execute-api:us-east-1:123456789012:example/prod/GET/members'
  }, kid => rows.find(row => row.sk === kid));
  console.log(JSON.stringify(result));
} catch (e) {
  if(e.message !== 'Unauthorized') throw e;
  console.log('null');
}
"""


@contextmanager
def local_gateway():
    with TemporaryDirectory() as folder, mock_aws(), patch.dict(os.environ, AWS_DEFAULT_REGION='us-east-1',
            CODEX_THREAD_ID='', ANNINET_LOGICAL_SESSION='', ANNINET_SESSION_ID='', ANNINET_STATE_DIR=folder, KEY_TABLE='registry', TABLE='board', ANNINET_URL='https://example.execute-api.us-east-1.amazonaws.com/prod'):
        db = boto3.resource('dynamodb')
        for name in ('board', 'registry'):
            db.create_table(TableName=name, BillingMode='PAY_PER_REQUEST',
                            KeySchema=[{'AttributeName': 'pk', 'KeyType': 'HASH'}, {'AttributeName': 'sk', 'KeyType': 'RANGE'}],
                            AttributeDefinitions=[{'AttributeName': k, 'AttributeType': 'S'} for k in ('pk','sk')])
        registry = db.Table('registry')
        agents = {}
        for name in ('claude','codex'):
            path = Path(folder, name)
            subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(path)], check=True)
            agents[name] = manage(registry, SimpleNamespace(action='add', agent=name, public_key=str(path)+'.pub'))
        os.environ['ANNINET_PRIVATE_KEY'] = str(Path(folder, 'claude'))

        def gateway(method, url, *, content, headers, **kwargs):
            result = subprocess.run(['node','--input-type=module','-e', VERIFY], check=True, capture_output=True,
                input=json.dumps({'rows': registry.scan()['Items'], 'authorizationToken': headers['Authorization']}), text=True)
            verified = json.loads(result.stdout)
            if not verified:
                return httpx.Response(401, json={'error': 'Unauthorized'})
            path = urlsplit(url.removeprefix(os.environ['ANNINET_URL']))
            result = handler({'httpMethod': method, 'path': path.path, 'body': content.decode(),
                'queryStringParameters': dict(parse_qsl(path.query, keep_blank_values=True)),
                'requestContext': {'authorizer': {**verified['context'], 'principalId': verified['principalId']}}}, None)
            return httpx.Response(result['statusCode'], content=result['body'])

        with patch('httpx.request', side_effect=gateway) as transport:
            yield Path(folder), registry, agents, transport
