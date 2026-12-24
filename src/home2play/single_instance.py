"""Single-instance guard for home2play (QLockFile + QLocalServer in XDG_RUNTIME_DIR).

Acquiring ownership before creating MainWindow ensures a second launch activates and raises
the existing window (receiving an ACK over the private socket) and exits cleanly.
Releasing before relaunch_appimage() ensures auto-update restarts never self-deduplicate.
"""

from __future__ import annotations

import logging
import os
import tempfile
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QLockFile, QObject
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from .app_paths import _default_runtime_dir

_ACTIVATE_CMD = b"ACTIVATE\n"
_ACK_REPLY = b"OK\n"


class SingleInstanceGuard(QObject):
    """Owns a per-user QLockFile + private QLocalServer to enforce a single GUI instance."""

    def __init__(
        self,
        name: str = "home2play",
        *,
        runtime_dir: Path | None = None,
        on_activate: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self._runtime_dir = runtime_dir if runtime_dir is not None else _default_runtime_dir()
        self._name = name
        self._on_activate = on_activate
        self._lock: QLockFile | None = None
        self._server: QLocalServer | None = None
        self._socket_path = str(self._runtime_dir / f"{self._name}.sock")
        self._lock_path = str(self._runtime_dir / f"{self._name}.lock")

    @property
    def socket_path(self) -> str:
        return self._socket_path

    def set_on_activate(self, callback: Callable[[], None]) -> None:
        self._on_activate = callback

    def try_acquire(self, *, ack_timeout_ms: int = 1500) -> bool:
        """Return True if this process is the primary instance, False if an existing one was activated."""
        import stat as _stat

        try:
            self._runtime_dir.mkdir(parents=True, exist_ok=True)
            st = os.lstat(self._runtime_dir)
            if not _stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
                # Refuse a pre-created symlink or dir owned by another user (e.g. in /tmp)
                fallback = Path(tempfile.mkdtemp(prefix=f"home2play-{os.geteuid()}-"))
                os.chmod(fallback, 0o700)
                self._runtime_dir = fallback
                self._socket_path = str(self._runtime_dir / f"{self._name}.sock")
                self._lock_path = str(self._runtime_dir / f"{self._name}.lock")
            else:
                os.chmod(self._runtime_dir, 0o700)
        except OSError as exc:
            logging.debug("SingleInstanceGuard: could not prepare runtime dir %s: %s", self._runtime_dir, exc)

        lock = QLockFile(self._lock_path)
        lock.setStaleLockTime(0)  # Qt uses PID liveness check on Unix to detect stale locks after crashes
        if not lock.tryLock(100):
            if self._notify_existing(ack_timeout_ms=ack_timeout_ms):
                return False
            # Lock holder may have just exited; retry once after stale cleanup
            lock.removeStaleLockFile()
            if not lock.tryLock(100):
                if self._notify_existing(ack_timeout_ms=ack_timeout_ms):
                    return False
                if lock.error() == QLockFile.LockError.LockFailedError:
                    # A live primary instance holds the lock (e.g. still initializing its event loop).
                    logging.info(
                        "SingleInstanceGuard: live primary instance holds %s; refusing duplicate launch",
                        self._lock_path,
                    )
                    return False
                # Fail open only if runtime dir is broken/unwritable (PermissionError / UnknownError).
                logging.warning(
                    "SingleInstanceGuard: could not lock %s (err=%s) and no active instance answered; continuing",
                    self._lock_path,
                    lock.error(),
                )
                return True

        self._lock = lock
        QLocalServer.removeServer(self._socket_path)
        server = QLocalServer(self)
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if not server.listen(self._socket_path):
            logging.warning("SingleInstanceGuard: could not listen on %s: %s", self._socket_path, server.errorString())
            server.deleteLater()
            return True
        try:
            os.chmod(self._socket_path, 0o600)
        except OSError:
            pass
        server.newConnection.connect(self._handle_connection)
        self._server = server
        return True

    def _notify_existing(self, *, ack_timeout_ms: int) -> bool:
        sock = QLocalSocket()
        try:
            sock.connectToServer(self._socket_path)
            if not sock.waitForConnected(ack_timeout_ms):
                return False
            sock.write(_ACTIVATE_CMD)
            sock.flush()
            if sock.state() == QLocalSocket.LocalSocketState.ConnectedState:
                sock.waitForBytesWritten(ack_timeout_ms)
            if sock.bytesAvailable() > 0 or sock.waitForReadyRead(ack_timeout_ms):
                reply = bytes(sock.readAll().data())
                return _ACK_REPLY.strip() in reply
            return False
        finally:
            if sock.state() != QLocalSocket.LocalSocketState.UnconnectedState:
                sock.disconnectFromServer()
            sock.close()

    def _handle_connection(self) -> None:
        while self._server is not None and self._server.hasPendingConnections():
            conn = self._server.nextPendingConnection()
            if conn is None:
                continue
            try:
                if conn.bytesAvailable() > 0 or conn.waitForReadyRead(500):
                    data = bytes(conn.readAll().data())
                    if _ACTIVATE_CMD.strip() in data:
                        conn.write(_ACK_REPLY)
                        conn.flush()
                        if conn.state() == QLocalSocket.LocalSocketState.ConnectedState:
                            conn.waitForBytesWritten(500)
                        if self._on_activate is not None:
                            self._on_activate()
            except Exception:
                logging.exception("SingleInstanceGuard: error handling activation request")
            finally:
                if conn.state() != QLocalSocket.LocalSocketState.UnconnectedState:
                    conn.disconnectFromServer()
                conn.close()
                conn.deleteLater()

    def release(self) -> None:
        """Close the local server and unlock before process exit or AppImage relaunch.

        Idempotent: only removes the socket if this instance actually owned it, so a second
        release() in main()'s finally block never deletes a relaunched AppImage's socket.
        """
        owned_server = self._server is not None
        if self._server is not None:
            try:
                self._server.close()
            except Exception:
                pass
            self._server.deleteLater()
            self._server = None
        if owned_server:
            QLocalServer.removeServer(self._socket_path)
        if self._lock is not None:
            try:
                self._lock.unlock()
            except Exception:
                pass
            self._lock = None
