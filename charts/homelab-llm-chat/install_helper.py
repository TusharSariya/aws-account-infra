"""Install the same verified x86_64 Roles Anywhere helper as postgres-backup."""

import hashlib
import urllib.request
from pathlib import Path

url = "https://rolesanywhere.amazonaws.com/releases/1.8.5/X86_64/Linux/Amzn2023/aws_signing_helper"
with urllib.request.urlopen(url, timeout=30) as response:
    data = response.read(16 * 1024 * 1024)
if (
    hashlib.sha256(data).hexdigest()
    != "beec9ed1c492d93db809890f16713e3556353294b823c2184ad4e891f1b2b54d"
):
    raise SystemExit("Unrecognized signing helper")
target = Path("/tools/aws_signing_helper")
target.write_bytes(data)
target.chmod(0o555)
