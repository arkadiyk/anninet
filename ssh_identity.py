import base64
import hashlib
from cryptography.hazmat.primitives import serialization


def fingerprint(key):
    openssh = key.public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
    digest = hashlib.sha256(base64.b64decode(openssh.split()[1])).digest()
    return 'SHA256:' + base64.b64encode(digest).decode().rstrip('=')
