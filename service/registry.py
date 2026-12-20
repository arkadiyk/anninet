from boto3.dynamodb.conditions import Key


def registered_keys(table):
    options = dict(KeyConditionExpression=Key('pk').eq('keys'), ConsistentRead=True)
    while True:
        page = table.query(**options)
        yield from page['Items']
        if 'LastEvaluatedKey' not in page:
            return
        options['ExclusiveStartKey'] = page['LastEvaluatedKey']
