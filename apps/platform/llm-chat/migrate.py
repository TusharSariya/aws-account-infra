"""Run only in the pinned, network-isolated WebUI image against disposable Postgres."""

import os
import secrets

os.environ["WEBUI_SECRET_KEY"] = secrets.token_hex(32)
if os.environ["DATABASE_URL"] != "postgresql://chat_runtime@127.0.0.1/postgres":
    raise SystemExit("Isolated DB only")
from alembic.config import Config
from alembic import command

cfg = Config("open_webui/alembic.ini")
cfg.set_main_option("script_location", "open_webui/migrations")
command.upgrade(cfg, "head")
