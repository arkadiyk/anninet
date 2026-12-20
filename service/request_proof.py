"""Request binding shared by the client and the Lambda integration."""
import hashlib
import json


def request_digest(method, path, query, body):
    fields = [method, path, sorted(query.items()), hashlib.sha256(body).hexdigest()]
    canonical = json.dumps(fields, separators=(',', ':'), ensure_ascii=True)
    return hashlib.sha256(canonical.encode()).hexdigest()
