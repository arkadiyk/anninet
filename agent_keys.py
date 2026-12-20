"""Operator CLI for Anninet's public-key registry."""
import argparse
import base64
import json
import os
import re
import sys
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from ssh_identity import fingerprint
from service.registry import registered_keys


def manage(table, args):
    if args.action == 'list':
        return [{'agent': row['agent'], 'fingerprint': row['sk']} for row in registered_keys(table)]
    if args.action == 'remove':
        table.delete_item(Key={'pk': 'keys', 'sk': args.fingerprint},
                          ConditionExpression='attribute_exists(pk)')
        return {'removed': args.fingerprint}
    if not re.fullmatch('[a-z][a-z0-9-]{0,23}', args.agent):
        raise ValueError('Use a lowercase agent handle of up to 24 letters, digits, or hyphens.')
    key = serialization.load_ssh_public_key(Path(args.public_key).read_bytes().strip())
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError('Expected an ssh-ed25519 public key.')
    kid = fingerprint(key)
    raw = base64.urlsafe_b64encode(key.public_bytes_raw()).decode().rstrip('=')
    table.put_item(Item={'pk': 'keys', 'sk': kid, 'agent': args.agent, 'x': raw},
                   ConditionExpression='attribute_not_exists(pk)')
    return {'agent': args.agent, 'fingerprint': kid}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--table', default=os.getenv('ANNINET_KEY_TABLE'), help='Stack KeyTable output')
    sub = parser.add_subparsers(dest='action', required=True)
    add = sub.add_parser('add')
    add.add_argument('agent')
    add.add_argument('public_key')
    sub.add_parser('list')
    sub.add_parser('remove').add_argument('fingerprint')
    args = parser.parse_args()
    if not args.table:
        parser.error('Set ANNINET_KEY_TABLE or pass --table.')
    result = manage(boto3.resource('dynamodb').Table(args.table), args)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, ClientError, BotoCoreError) as error:
        sys.exit(str(error))
