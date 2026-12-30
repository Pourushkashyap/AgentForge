"""Run a generated project (backend + frontend) so it can be shown in a browser."""
from __future__ import annotations

import atexit
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

Notify = Callable[[str, str, str, str], None]  # (job_id, node, message, level)
Change = Callable[[str, dict[str, Any]], None]  # (job_id, public_state)

INSTALL_TIMEOUT = 900
BACKEND_READY_SECONDS = 45
FRONTEND_READY_SECONDS = 120


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for_http(url: str, seconds: float, proc: subprocess.Popen | None = None) -> bool:
    """True as soon as the server answers at all (any status code)."""
    end = time.time() + seconds
    while time.time() < end:
        if proc is not None and proc.poll() is not None:
            return False  # the server process already exited; waiting is pointless
        try:
            urllib.request.urlopen(url, timeout=2)
            return True
        except urllib.error.HTTPError:
            return True  # it answered; 404 is fine
        except Exception:
            time.sleep(0.5)
    return False


def log_tail(path: Path, lines: int = 25) -> str:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.strip().splitlines()[-lines:])


def kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, timeout=15)
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


# Secrets that must never reach LLM-generated code running as a preview
# subprocess. The derived per-project JWT secret is added back explicitly.
_SECRET_ENV_KEYS = {
    "GROQ_API_KEY", "TAVILY_API_KEY", "GEMINI_API_KEY", "SUPABASE_SERVICE_KEY",
    "SUPABASE_URL", "AGENTFORGE_API_TOKEN", "JWT_SECRET_KEY",
}


def child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _SECRET_ENV_KEYS}
    env.update(extra or {})
    return env


def _popen(cmd: list[str], cwd: Path, log_path: Path, env: dict[str, str] | None = None):
    log = open(log_path, "ab")
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(cwd), stdout=log, stderr=subprocess.STDOUT,
            env=child_env(env), **kwargs)
    finally:
        log.close()  # child owns its dup; parent copy must not leak
    return proc


def backend_env(project_key: str = "") -> dict[str, str]:
    """Env a generated backend needs (its JWT secret), derived per project.

    Module-level on purpose: tests (and only tests) monkeypatch it to
    reproduce the old secret-less behaviour.
    """
    from core.dev_env import backend_env as _derive
    return _derive(project_key)


def failure_reason(log_path: Path) -> str:
    """Last meaningful line (usually the exception) of the newest boot
    attempt in preview.log. Attempts are delimited by '=== preview start'
    markers written at each boot."""
    try:
        text = Path(log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    sections = text.split("=== preview start")
    lines = [ln.strip() for ln in sections[-1].splitlines() if ln.strip()]
    return lines[-1] if lines else ""


class PreviewManager:
    def __init__(
        self,
        notify: Notify | None = None,
        on_change: Change | None = None,
        backend_cmd: Callable[[int], list[str]] | None = None,
        frontend_cmd: Callable[[int], list[str]] | None = None,
        install: bool = True,
    ):
        self._notify = notify or (lambda *a: None)
        self._on_change = on_change or (lambda *a: None)
        self._backend_cmd = backend_cmd or self._default_backend_cmd
        self._frontend_cmd = frontend_cmd or self._default_frontend_cmd
        self._install = install
        self._items: dict[str, dict[str, Any]] = {}
        self._procs: dict[str, dict[str, subprocess.Popen]] = {}
        self._dirs: dict[str, tuple[Path, Path]] = {}
        self._boot_gen: dict[str, int] = {}  # bumped by stop() to cancel a boot
        self._lock = threading.Lock()
        atexit.register(self.stop_all)

    # ---- default commands -------------------------------------------------
    @staticmethod
    def _default_backend_cmd(port: int) -> list[str]:
        return [sys.executable, "-m", "uvicorn", "main:app",
                "--host", "127.0.0.1", "--port", str(port)]

    @staticmethod
    def _default_frontend_cmd(port: int) -> list[str]:
        npm = shutil.which("npm") or "npm"
        return [npm, "run", "dev", "--", "--port", str(port),
                "--strictPort", "--host", "127.0.0.1"]

    # ---- state ------------------------------------------------------------
    def _set(self, job_id: str, **fields: Any) -> None:
        with self._lock:
            state = self._items.setdefault(job_id, {"status": "idle"})
            state.update(fields)
            public = dict(state)
        self._on_change(job_id, public)

    def status(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            state = self._items.get(job_id)
            return dict(state) if state else None

    # ---- lifecycle --------------------------------------------------------
    def start(self, job_id: str, backend_dir: str | Path, frontend_dir: str | Path) -> dict[str, Any]:
        if os.getenv("PREVIEW_ENABLED", "1") == "0":
            # hosted servers (e.g. Render): the preview runs on a private port the
            # browser cannot reach, so say so instead of failing in a confusing way
            self._set(job_id, status="failed", url=None,
                      error="Live preview is not available on the hosted version. "
                            "Use Download zip and run the project on your computer.")
            return self.status(job_id)
        with self._lock:  # atomic check-and-set: concurrent starts cannot both boot
            current = self._items.get(job_id)
            if current and current["status"] in ("installing", "starting", "ready"):
                return dict(current)
            gen = self._boot_gen.get(job_id, 0) + 1
            self._boot_gen[job_id] = gen
            self._dirs[job_id] = (Path(backend_dir), Path(frontend_dir))
        self._set(job_id, status="installing", url=None, error=None)
        threading.Thread(target=self._boot, args=(job_id, gen), daemon=True).start()
        return self.status(job_id)

    def _boot(self, job_id: str, gen: int = 0) -> None:
        cancelled = lambda: self._boot_gen.get(job_id, 0) != gen  # noqa: E731
        backend_dir, frontend_dir = self._dirs[job_id]
        log = frontend_dir.parent.parent / "preview.log"
        try:
            if self._install and not (frontend_dir / "node_modules").is_dir():
                self._notify(job_id, "preview", "Installing dependencies (first run takes a few minutes)", "info")
                npm = shutil.which("npm") or "npm"
                result = subprocess.run(
                    [npm, "install", "--include=dev", "--no-audit", "--no-fund"], cwd=str(frontend_dir),
                    capture_output=True, text=True, timeout=INSTALL_TIMEOUT, env=child_env())
                if result.returncode != 0:
                    raise RuntimeError("npm install failed: " + (result.stderr or result.stdout)[-800:])
            if cancelled():
                return

            # the generated backend mounts uploads/ when it starts; make sure it exists
            for name in ("uploads", "data"):
                (backend_dir / name).mkdir(exist_ok=True)

            self._set(job_id, status="starting")
            self._notify(job_id, "preview", "Starting servers", "info")
            with open(log, "ab") as fh:  # delimits attempts for failure_reason()
                fh.write(f"\n=== preview start {time.strftime('%H:%M:%S')} ===\n".encode())
            backend_port, frontend_port = free_port(), free_port()
            procs = {
                "backend": _popen(self._backend_cmd(backend_port), backend_dir, log,
                                   backend_env(job_id)),
                "frontend": _popen(
                    self._frontend_cmd(frontend_port), frontend_dir, log,
                    {"VITE_API_PROXY_TARGET": f"http://127.0.0.1:{backend_port}"}),
            }
            if cancelled():  # stop() raced the boot: tear down, stay stopped
                for proc in procs.values():
                    kill_tree(proc)
                return
            with self._lock:
                self._procs[job_id] = procs

            if not wait_for_http(f"http://127.0.0.1:{backend_port}/health",
                                 BACKEND_READY_SECONDS, procs["backend"]):
                reason = failure_reason(log)
                raise RuntimeError("Backend did not start."
                                   + (f"\n{reason}" if reason else "")
                                   + "\n" + log_tail(log))
            if not wait_for_http(f"http://127.0.0.1:{frontend_port}/",
                                 FRONTEND_READY_SECONDS, procs["frontend"]):
                raise RuntimeError("Frontend did not start.\n" + log_tail(log))

            url = f"http://127.0.0.1:{frontend_port}"
            self._set(job_id, status="ready", url=url, backend_port=backend_port,
                      frontend_port=frontend_port)
            self._notify(job_id, "preview", f"Preview ready at {url}", "info")
        except Exception as exc:
            self._kill(job_id)
            if cancelled():
                return
            self._set(job_id, status="failed", error=str(exc)[:1000])
            self._notify(job_id, "preview", f"Preview failed: {exc}"[:500], "error")

    def _kill(self, job_id: str) -> None:
        with self._lock:
            procs = self._procs.pop(job_id, {})
        for proc in procs.values():
            kill_tree(proc)

    def stop(self, job_id: str) -> dict[str, Any] | None:
        if self.status(job_id) is None:
            return None
        with self._lock:  # cancel any in-flight boot so it cannot resurrect
            self._boot_gen[job_id] = self._boot_gen.get(job_id, 0) + 1
        self._kill(job_id)
        self._set(job_id, status="stopped", url=None)
        return self.status(job_id)

    def restart_backend(self, job_id: str) -> None:
        """Reload backend code after an edit (Vite hot-reloads the frontend itself)."""
        state = self.status(job_id)
        if not state or state["status"] != "ready" or job_id not in self._dirs:
            return
        backend_dir, _ = self._dirs[job_id]
        with self._lock:
            old = self._procs.get(job_id, {}).get("backend")
        if old:
            kill_tree(old)
        port = state["backend_port"]
        proc = _popen(self._backend_cmd(port), backend_dir,
                      backend_dir.parent / "preview.log", backend_env(job_id))
        with self._lock:
            self._procs.setdefault(job_id, {})["backend"] = proc
        if not wait_for_http(f"http://127.0.0.1:{port}/health", BACKEND_READY_SECONDS):
            self._set(job_id, status="failed", url=None,
                      error="Backend did not restart after the edit. "
                            "See preview.log for details.")
            self._notify(job_id, "preview", "Backend restart after edit failed", "error")

    def stop_all(self) -> None:
        for job_id in list(self._procs):
            self._kill(job_id)
