#!/usr/bin/env python3
"""
ClusterPilot Zero-Dependency Persistent PTY Daemon.
Uses only Python 3 standard library (pty, socket, select, termios, fcntl) —
no tmux, no screen, no root, no internet required.

Modes:
  pty_daemon.py attach <session_key> [cols] [rows]
  pty_daemon.py kill <session_key>
"""
from __future__ import annotations

import errno
import fcntl
import os
import pty
import select
import signal
import socket
import struct
import sys
import termios
import time
import tty

SOCK_DIR = os.path.expanduser("~/.clusterpilot_pty")
IDLE_TTL_SECONDS = 12 * 3600  # auto-clean detached sessions after 12h
MAX_MISSED_BYTES = 65536


def _safe_key(raw: str) -> str:
    cleaned = "".join(ch for ch in raw if ch.isalnum() or ch in ("-", "_"))
    return (cleaned or "default")[:48]


def _sock_path(key: str) -> str:
    os.makedirs(SOCK_DIR, mode=0o700, exist_ok=True)
    return os.path.join(SOCK_DIR, f"{key}.sock")


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    try:
        rows = max(10, min(int(rows), 200))
        cols = max(40, min(int(cols), 400))
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except Exception:
        pass


def _get_winsize(fd: int, default_rows: int = 32, default_cols: int = 120):
    try:
        data = fcntl.ioctl(fd, termios.TIOCGWINSZ, struct.pack("HHHH", 0, 0, 0, 0))
        rows, cols, _, _ = struct.unpack("HHHH", data)
        if rows > 0 and cols > 0:
            return rows, cols
    except Exception:
        pass
    return default_rows, default_cols


def _connect_daemon(path: str, timeout: float = 0.5):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        s.settimeout(None)
        return s
    except Exception:
        try:
            s.close()
        except Exception:
            pass
        return None


def _run_daemon(key: str, cols: int, rows: int) -> None:
    path = _sock_path(key)
    try:
        if os.path.exists(path):
            os.unlink(path)
    except OSError:
        pass

    server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server_sock.bind(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    server_sock.listen(4)
    server_sock.setblocking(False)

    master_fd, slave_fd = pty.openpty()
    _set_winsize(slave_fd, rows, cols)

    shell = os.environ.get("SHELL") or "/bin/bash"
    if not os.path.exists(shell):
        shell = "/bin/sh"

    child_pid = os.fork()
    if child_pid == 0:
        # Child: become session leader with slave PTY as controlling terminal
        try:
            server_sock.close()
            os.close(master_fd)
        except Exception:
            pass
        os.setsid()
        try:
            fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
        except Exception:
            pass
        os.dup2(slave_fd, 0)
        os.dup2(slave_fd, 1)
        os.dup2(slave_fd, 2)
        if slave_fd > 2:
            os.close(slave_fd)
        os.environ["TERM"] = "xterm-256color"
        os.environ["COLORTERM"] = "truecolor"
        try:
            os.chdir(os.path.expanduser("~"))
        except Exception:
            pass
        try:
            os.execv(shell, [shell, "-l"])
        except Exception:
            os.execv("/bin/sh", ["/bin/sh"])
        os._exit(127)

    os.close(slave_fd)
    fcntl.fcntl(master_fd, fcntl.F_SETFL, fcntl.fcntl(master_fd, fcntl.F_GETFL) | os.O_NONBLOCK)

    client_sock = None
    client_rx = bytearray()
    missed_buf = bytearray()
    detached_since = time.time()
    kill_requested = False

    def _drop_client():
        nonlocal client_sock, detached_since
        if client_sock is not None:
            try:
                client_sock.close()
            except Exception:
                pass
            client_sock = None
            client_rx.clear()
            detached_since = time.time()

    try:
        while not kill_requested:
            # Check if shell exited
            try:
                wpid, _ = os.waitpid(child_pid, os.WNOHANG)
                if wpid == child_pid:
                    break
            except ChildProcessError:
                break

            if client_sock is None and (time.time() - detached_since) > IDLE_TTL_SECONDS:
                break

            rlist = [server_sock, master_fd]
            if client_sock is not None:
                rlist.append(client_sock)

            try:
                readable, _, _ = select.select(rlist, [], [], 1.0)
            except (select.error, InterruptedError):
                continue

            if server_sock in readable:
                try:
                    conn, _ = server_sock.accept()
                    conn.setblocking(False)
                    _drop_client()
                    client_sock = conn
                    detached_since = time.time()
                    if missed_buf:
                        try:
                            client_sock.setblocking(True)
                            client_sock.sendall(bytes(missed_buf))
                            client_sock.setblocking(False)
                        except Exception:
                            _drop_client()
                        missed_buf.clear()
                except Exception:
                    pass

            if master_fd in readable:
                try:
                    data = os.read(master_fd, 8192)
                except OSError as e:
                    if e.errno in (errno.EIO, errno.EBADF):
                        break
                    data = b""
                if not data:
                    break
                if client_sock is not None:
                    try:
                        client_sock.setblocking(True)
                        client_sock.sendall(data)
                        client_sock.setblocking(False)
                    except Exception:
                        _drop_client()
                        missed_buf.extend(data)
                else:
                    missed_buf.extend(data)
                if len(missed_buf) > MAX_MISSED_BYTES:
                    del missed_buf[:-MAX_MISSED_BYTES]

            if client_sock is not None and client_sock in readable:
                try:
                    chunk = client_sock.recv(8192)
                except OSError:
                    chunk = b""
                if not chunk:
                    _drop_client()
                else:
                    client_rx.extend(chunk)
                    while len(client_rx) >= 1:
                        cmd = client_rx[0:1]
                        if cmd == b"D":
                            if len(client_rx) < 5:
                                break
                            plen = struct.unpack("!I", client_rx[1:5])[0]
                            if len(client_rx) < 5 + plen:
                                break
                            payload = bytes(client_rx[5 : 5 + plen])
                            del client_rx[: 5 + plen]
                            if payload:
                                try:
                                    os.write(master_fd, payload)
                                except OSError:
                                    pass
                        elif cmd == b"R":
                            if len(client_rx) < 5:
                                break
                            r, c = struct.unpack("!HH", client_rx[1:5])
                            del client_rx[:5]
                            _set_winsize(master_fd, r, c)
                            try:
                                os.killpg(child_pid, signal.SIGWINCH)
                            except Exception:
                                pass
                        elif cmd == b"K":
                            del client_rx[:1]
                            kill_requested = True
                            break
                        else:
                            del client_rx[:1]
    finally:
        _drop_client()
        try:
            os.killpg(child_pid, signal.SIGHUP)
        except Exception:
            pass
        try:
            os.killpg(child_pid, signal.SIGTERM)
        except Exception:
            pass
        try:
            os.close(master_fd)
        except Exception:
            pass
        try:
            server_sock.close()
        except Exception:
            pass
        try:
            if os.path.exists(path):
                os.unlink(path)
        except Exception:
            pass


def _spawn_daemon(key: str, cols: int, rows: int) -> None:
    pid = os.fork()
    if pid > 0:
        os.waitpid(pid, 0)
        return
    # Intermediate child: detach completely and double-fork so daemon is reparented to init
    os.setsid()
    pid2 = os.fork()
    if pid2 > 0:
        os._exit(0)
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 0)
    os.dup2(devnull, 1)
    os.dup2(devnull, 2)
    if devnull > 2:
        os.close(devnull)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    _run_daemon(key, cols, rows)
    os._exit(0)


def _send_frame(sock: socket.socket, cmd: bytes, payload: bytes = b"") -> None:
    if cmd == b"D":
        sock.sendall(b"D" + struct.pack("!I", len(payload)) + payload)
    elif cmd == b"R":
        sock.sendall(b"R" + payload)
    elif cmd == b"K":
        sock.sendall(b"K")


def _attach(key: str, cols: int, rows: int) -> int:
    path = _sock_path(key)
    sock = _connect_daemon(path)
    if sock is None:
        _spawn_daemon(key, cols, rows)
        for _ in range(40):
            time.sleep(0.05)
            sock = _connect_daemon(path)
            if sock is not None:
                break
    if sock is None:
        sys.stderr.write("Failed to start persistent PTY daemon\r\n")
        return 1

    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    old_tcattr = None
    if os.isatty(stdin_fd):
        old_tcattr = termios.tcgetattr(stdin_fd)
        tty.setraw(stdin_fd)

    winch_flag = [True]

    def _on_winch(_signum, _frame):
        winch_flag[0] = True

    signal.signal(signal.SIGWINCH, _on_winch)
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)

    try:
        while True:
            if winch_flag[0]:
                winch_flag[0] = False
                r, c = _get_winsize(stdin_fd, rows, cols)
                try:
                    _send_frame(sock, b"R", struct.pack("!HH", r, c))
                except Exception:
                    break

            try:
                readable, _, _ = select.select([stdin_fd, sock], [], [], 0.25)
            except (select.error, InterruptedError):
                continue

            if stdin_fd in readable:
                try:
                    data = os.read(stdin_fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                try:
                    _send_frame(sock, b"D", data)
                except Exception:
                    break

            if sock in readable:
                try:
                    data = sock.recv(8192)
                except OSError:
                    break
                if not data:
                    break
                try:
                    os.write(stdout_fd, data)
                except OSError:
                    break
    finally:
        if old_tcattr is not None:
            try:
                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_tcattr)
            except Exception:
                pass
        try:
            sock.close()
        except Exception:
            pass
    return 0


def _kill(key: str) -> int:
    path = _sock_path(key)
    sock = _connect_daemon(path)
    if sock is not None:
        try:
            _send_frame(sock, b"K")
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass
    return 0


def main() -> int:
    if len(sys.argv) < 3:
        return 2
    action = sys.argv[1]
    key = _safe_key(sys.argv[2])
    if action == "attach":
        cols = int(sys.argv[3]) if len(sys.argv) > 3 else 120
        rows = int(sys.argv[4]) if len(sys.argv) > 4 else 32
        return _attach(key, cols, rows)
    if action == "kill":
        return _kill(key)
    return 2


if __name__ == "__main__":
    sys.exit(main())
