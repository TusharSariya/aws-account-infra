"""Isolated pyghmi operation: no reset, boot, off, or arbitrary raw commands."""

import json
import re
import sys
from pathlib import Path

from pyghmi.exceptions import IpmiException
from pyghmi.ipmi.command import Command

TRANSIENT_IPMI_CODES = frozenset({0xC0, 0xC3, 0xC4, 0xCE, 0xCF, 0xD5})
TRANSIENT_IPMI_RE = re.compile(
    r"timeout|timed out|session no longer connected|session closed|"
    r"session terminated|unable to reach|unreachable|no route to host|"
    r"node busy|bmc is busy|connection reset|connection refused|"
    r"broken pipe|temporary failure|try again|no response|cannot establish",
    re.IGNORECASE,
)


def error_category(exc):
    if isinstance(exc, IpmiException):
        code = getattr(exc, "ipmicode", 0)
        if code in TRANSIENT_IPMI_CODES or TRANSIENT_IPMI_RE.search(str(exc)):
            return "IpmiTransientError"
    return type(exc).__name__


def execute(config_path, target, action):
    if action not in ("status", "on"):
        raise ValueError("Operation not allowed")
    cfg = json.loads(Path(config_path).read_text())
    host = cfg["hosts"][target]
    secret_path = Path(host["password_file"]).expanduser()
    if secret_path.stat().st_mode & 0o077:
        raise PermissionError(
            "Credential file must not be accessible to group or others"
        )
    secret = json.loads(secret_path.read_text())
    conn = Command(
        bmc=host["address"],
        userid=host["username"],
        password=secret["password"],
        privlevel=3,
        keepalive=False,
    )
    try:
        return (
            conn.get_power() if action == "status" else conn.set_power("on", wait=False)
        )
    finally:
        conn.ipmi_session.logout()


if __name__ == "__main__":
    try:
        print(json.dumps(execute(*sys.argv[1:])))
    except Exception as exc:
        print(json.dumps({"error": error_category(exc)}))
        sys.exit(1)
