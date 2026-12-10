from __future__ import annotations

import io
import os
import shlex
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, Optional, Tuple

import paramiko

from app.ssh_manager import ssh_manager

_PTY_DAEMON_LOCAL = Path(__file__).resolve().parent / "scripts" / "pty_daemon.py"


def _safe_session_key(raw: str) -> str:
    cleaned = "".join(ch for ch in (raw or "") if ch.isalnum() or ch in ("-", "_"))
    return cleaned[:48]


def _ensure_remote_pty_daemon(client: paramiko.SSHClient) -> bool:
    """Upload pty_daemon.py to ~/.clusterpilot_pty/pty_daemon.py via SFTP if missing or changed."""
    if not _PTY_DAEMON_LOCAL.exists():
        return False
    raw_bytes = _PTY_DAEMON_LOCAL.read_bytes().replace(b"\r\n", b"\n")
    local_size = len(raw_bytes)
    sftp = None
    try:
        sftp = client.open_sftp()
        try:
            home = sftp.normalize(".")
        except Exception:
            home = "."
        remote_dir = f"{home}/.clusterpilot_pty"
        remote_path = f"{remote_dir}/pty_daemon.py"
        try:
            sftp.mkdir(remote_dir, mode=0o700)
        except IOError:
            pass
        need_upload = True
        try:
            st = sftp.stat(remote_path)
            if st.st_size == local_size:
                need_upload = False
        except IOError:
            pass
        if need_upload:
            tmp_path = f"{remote_path}.tmp.{os.getpid()}.{int(time.time() * 1000)}"
            sftp.putfo(io.BytesIO(raw_bytes), tmp_path)
            try:
                sftp.chmod(tmp_path, 0o700)
            except IOError:
                pass
            try:
                sftp.posix_rename(tmp_path, remote_path)
            except Exception:
                try:
                    sftp.remove(remote_path)
                except IOError:
                    pass
                sftp.rename(tmp_path, remote_path)
        return True
    except Exception:
        return False
    finally:
        if sftp is not None:
            try:
                sftp.close()
            except Exception:
                pass


def open_persistent_shell(
    client: paramiko.SSHClient,
    session_key: str = "",
    cols: int = 120,
    rows: int = 32,
) -> Tuple[paramiko.Channel, bool]:
    """Open an interactive PTY channel; attaches to persistent pty_daemon when session_key is set."""
    w = max(40, min(int(cols), 300))
    h = max(10, min(int(rows), 120))
    transport = client.get_transport()
    if transport:
        try:
            transport.set_keepalive(15)
        except Exception:
            pass

    key = _safe_session_key(session_key)
    if key and _ensure_remote_pty_daemon(client):
        chan = transport.open_session()
        chan.get_pty(term="xterm-256color", width=w, height=h)
        qkey = shlex.quote(key)
        cmd = (
            'PY=$(command -v python3 || command -v python || true); '
            'if [ -n "$PY" ] && [ -f "$HOME/.clusterpilot_pty/pty_daemon.py" ]; then '
            f'exec "$PY" "$HOME/.clusterpilot_pty/pty_daemon.py" attach {qkey} {w} {h}; '
            'else exec "${SHELL:-/bin/bash}" -l; fi'
        )
        chan.exec_command(cmd)
        chan.settimeout(0.1)
        return chan, True

    chan = client.invoke_shell(term="xterm-256color", width=w, height=h)
    chan.settimeout(0.1)
    return chan, False


def kill_persistent_shell(server: Dict[str, Any], session_key: str) -> None:
    """Terminate the remote persistent PTY daemon for a tab when explicitly closed by user."""
    key = _safe_session_key(session_key)
    if not key:
        return
    qkey = shlex.quote(key)
    cmd = (
        'PY=$(command -v python3 || command -v python || true); '
        '[ -n "$PY" ] && [ -f "$HOME/.clusterpilot_pty/pty_daemon.py" ] && '
        f'"$PY" "$HOME/.clusterpilot_pty/pty_daemon.py" kill {qkey} >/dev/null 2>&1 || true'
    )
    try:
        ssh_manager.exec_command(server, cmd, timeout=6)
    except Exception:
        pass


class RemotePtySession:
    def __init__(
        self,
        session_id: str,
        server: Dict[str, Any],
        user_id: int,
        cols: int = 120,
        rows: int = 32,
        session_key: str = "",
    ) -> None:
        self.id = session_id
        self.server_id = int(server["id"])
        self.server_name = server["name"]
        self.user_id = int(user_id)
        self.session_key = _safe_session_key(session_key)
        self.created_at = time.time()
        self.last_active = self.created_at
        self.closed = False
        self.error = ""
        self._lock = threading.Lock()
        self._chunks: Deque[str] = deque(maxlen=500)
        self._cond = threading.Condition(self._lock)

        self.client = ssh_manager._connect(server)
        self.channel, self.persistent = open_persistent_shell(
            self.client,
            session_key=self.session_key,
            cols=cols,
            rows=rows,
        )
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        try:
            while not self.closed:
                if self.channel.closed or self.channel.exit_status_ready():
                    break
                if self.channel.recv_ready():
                    data = self.channel.recv(4096)
                    if not data:
                        break
                    text = data.decode("utf-8", errors="replace")
                    with self._cond:
                        self._chunks.append(text)
                        self.last_active = time.time()
                        self._cond.notify_all()
                else:
                    time.sleep(0.03)
        except Exception as exc:
            self.error = str(exc)
        finally:
            self.closed = True
            with self._cond:
                self._cond.notify_all()
            self._cleanup()

    def write(self, data: str) -> None:
        if self.closed:
            raise RuntimeError("SSH 会话已关闭")
        self.last_active = time.time()
        self.channel.send(data)

    def resize(self, cols: int, rows: int) -> None:
        if not self.closed:
            try:
                self.channel.resize_pty(max(40, min(cols, 300)), max(10, min(rows, 120)))
            except Exception:
                pass

    def poll(self, timeout: float = 1.5) -> Tuple[str, bool, str]:
        """Drain buffered PTY output, waiting up to `timeout` seconds if currently empty."""
        self.last_active = time.time()
        with self._cond:
            if not self._chunks and not self.closed:
                self._cond.wait(timeout=timeout)
            out = "".join(self._chunks)
            self._chunks.clear()
            return out, self.closed, self.error

    def _cleanup(self) -> None:
        try:
            self.channel.close()
        except Exception:
            pass
        try:
            self.client.close()
        except Exception:
            pass

    def close(self) -> None:
        self.closed = True
        with self._cond:
            self._cond.notify_all()
        self._cleanup()


class HttpSshSessionManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: Dict[str, RemotePtySession] = {}

    def _gc_locked(self) -> None:
        now = time.time()
        stale = [sid for sid, s in self._sessions.items() if s.closed or (now - s.last_active) > 1800]
        for sid in stale:
            sess = self._sessions.pop(sid, None)
            if sess:
                sess.close()

    def create(
        self,
        server: Dict[str, Any],
        user_id: int,
        cols: int = 120,
        rows: int = 32,
        session_key: str = "",
    ) -> RemotePtySession:
        sid = uuid.uuid4().hex
        sess = RemotePtySession(sid, server, user_id, cols=cols, rows=rows, session_key=session_key)
        with self._lock:
            self._gc_locked()
            self._sessions[sid] = sess
        return sess

    def get(self, session_id: str, user_id: int) -> Optional[RemotePtySession]:
        with self._lock:
            sess = self._sessions.get(session_id)
            if not sess or sess.user_id != int(user_id):
                return None
            return sess

    def close(self, session_id: str, user_id: int) -> None:
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess and sess.user_id == int(user_id):
                self._sessions.pop(session_id, None)
                sess.close()

    def close_all(self) -> None:
        with self._lock:
            items = list(self._sessions.values())
            self._sessions.clear()
        for sess in items:
            sess.close()


http_ssh_mgr = HttpSshSessionManager()
