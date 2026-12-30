"""Environment a generated backend needs to start on this machine (preview + validation).

The generated backend refuses to start without JWT_SECRET_KEY (a hard-coded default would be
insecure). Nothing used to provide it, so every preview died at import time, and the auto-fixer
"repaired" the project by hard-coding a dev secret into main.py. The secret is now supplied
through the process environment and never written into the generated project.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import stat
import tempfile
import threading
from pathlib import Path

_KEY_FILE = Path(__file__).resolve().parents[1] / ".dev_secret"
_cached: str | None = None
_lock = threading.Lock()


def _server_secret() -> str:
    """One random secret per AgentForge install, created on first use.

    Thread-safe, written atomically (tempfile + os.replace) with owner-only
    permissions where the platform supports them. A previously committed
    copy of this file must be treated as compromised: rotate by deleting
    the file (a fresh secret is generated) and purging it from git history.
    """
    global _cached
    if _cached:
        return _cached
    with _lock:
        if _cached:
            return _cached
        value = ""
        try:
            if _KEY_FILE.is_file():
                value = _KEY_FILE.read_text(encoding="utf-8").strip()
            if len(value) < 32:
                value = secrets.token_urlsafe(48)
                fd, tmp = tempfile.mkstemp(dir=str(_KEY_FILE.parent), prefix=".dev_secret.")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(value)
                    os.replace(tmp, _KEY_FILE)
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
                try:  # best effort on POSIX; a no-op on Windows
                    os.chmod(_KEY_FILE, stat.S_IRUSR | stat.S_IWUSR)
                except OSError:
                    pass
        except OSError:
            value = value if len(value) >= 32 else secrets.token_urlsafe(48)
        _cached = value
        return value


def backend_env(project_key: str = "") -> dict[str, str]:
    """Variables for the backend process. A JWT_SECRET_KEY set by the user always wins.

    The value is derived per project, so a project keeps the same secret across preview
    restarts (logged-in sessions survive) while projects never share one."""
    if os.environ.get("JWT_SECRET_KEY"):
        return {}
    digest = hmac.new(_server_secret().encode(), str(project_key).encode(), hashlib.sha256)
    return {"JWT_SECRET_KEY": digest.hexdigest()}
