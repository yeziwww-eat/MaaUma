"""Cooperating workspace device owners; nonblocking OS lock, no device imports."""
import os
import sys
import threading
from pathlib import Path


class DeviceBusy(RuntimeError):
    pass


def lock_path():
    """本进程应使用的设备锁文件。

    未设置 ``MAAUMA_DEVICE_LOCK`` 时仍然是本树的 ``_debug/device-owner.lock``，
    与 R7/R8 逐字节同一行为（默认值不变）。

    显式给出**绝对**路径时改用那一个文件。原因是本地候选树不是工作区根：候选的
    ``tools/device_lease.py`` 若按自身位置算默认锁，锁的是
    ``<候选根>/_debug/device-owner.lock``，与正式工作区和设备执行者用的
    ``<工作区>/_debug/device-owner.lock`` 是两把互不相干的锁——两边都会以为
    自己独占设备。设备版启动器把本变量指向工作区标准锁，于是候选、正式树与设备
    执行者共用同一把排他锁；非阻塞获取、不删锁、崩溃即释放的语义完全不变。

    显式指定却给相对路径会直接失败，不会静默退回树内默认锁。
    """
    explicit = os.environ.get("MAAUMA_DEVICE_LOCK", "").strip()
    if not explicit:
        return Path(__file__).resolve().parents[1] / "_debug" / "device-owner.lock"
    path = Path(explicit).expanduser()
    if not path.is_absolute():
        raise ValueError("MAAUMA_DEVICE_LOCK: require absolute lock file path")
    return path


DEFAULT_LOCK = lock_path()


class _Borrow:
    """One registered in-session borrow: captured stream + session interlock.

    The record is created and registered under ``_SESSIONS_GUARD`` while the
    owning session is still registered, so the borrow can never read a handle
    that ``release_session()`` already closed (the R9-A review gap: the borrower
    read ``holder._file`` *after* the registry lock was dropped, so a concurrent
    shutdown could close the handle in between).
    """

    __slots__ = ("stream", "lock", "owner", "session")

    def __init__(self, stream, lock, owner, session):
        self.stream = stream
        self.lock = lock
        self.owner = owner
        self.session = session


class DeviceLease:
    """One owner per workspace. Never remove a lock file or infer ownership from it."""
    def __init__(self, path=None):
        self.path = Path(DEFAULT_LOCK if path is None else path)
        self._file = None
        self._nested = False
        self._borrow = None
        self._holder = None

    def acquire(self, timeout=None):
        if self._file is not None:
            raise DeviceBusy("设备锁实例已持有，禁止重复获取")
        # Re-enter the process-wide session lease instead of asking the OS for
        # the same byte range twice (msvcrt.locking is not re-entrant).  Only a
        # claimed session can take this branch, so the sealed R9 behaviour of a
        # second acquire raising DeviceBusy is preserved when no session exists.
        borrow = _register_borrow(self.path, timeout)
        if borrow is not None:
            self._nested = True
            self._borrow = borrow
            self._holder = borrow.owner
            self._file = borrow.stream
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stream = self.path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                stream.seek(0, os.SEEK_END)
                if stream.tell() == 0:
                    stream.write(b"\0")
                    stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            stream.close()
            raise DeviceBusy("设备正被其他协作进程占用，保留现场") from exc
        except BaseException:
            stream.close()
            raise
        self._file = stream
        return self

    def release(self):
        borrow = self._borrow
        if borrow is not None:
            # A nested view never owns the OS handle; the session still does.
            # The session interlock is what keeps two independent borrows of the
            # same session from using the device at the same time.
            self._borrow = None
            self._nested = False
            self._holder = None
            self._file = None
            _drop_borrow(borrow)
            return
        stream = self._file
        if stream is None:
            return
        # close releases the OS lock even on a process crash. Do not unlink:
        # another owner may already be opening this same inode.
        stream.close()
        self._file = None

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *args):
        self.release()


# ---------------------------------------------------------------------------
# Opt-in session ownership (fix increment over the sealed R9 bytes)
#
# The sealed console only took this lock inside its *dispatching* paths, so
# Engine.boot / read_metrics / anchor_ledger and the /api/state health poll
# touched the device with the shared lock free.  ``claim_session()`` lets one
# process hold the lock for its whole lifetime; dispatch paths that then ask for
# it re-enter instead of deadlocking against their own process.  Nothing here
# activates unless something calls ``claim_session()`` explicitly, and a second
# plain ``DeviceLease`` acquire in the same process still raises DeviceBusy.
#
# Scope is deliberately narrow: one session per lock file per process, claimed
# once by the console owner and given back on shutdown.  The registry is guarded
# so concurrent callers cannot strand a second OS handle.
#
# R9-A follow-up: a session serialises *independent* borrows too.  Each borrow
# registers under the registry guard and takes the session's re-entrant
# interlock, so two threads of one process cannot touch the device at the same
# time; ``release_session()`` waits for every registered borrow to finish before
# it closes the OS handle.
# ---------------------------------------------------------------------------
_SESSIONS = {}
# RLock, not Lock: ``claim_session()`` holds the guard while
# ``DeviceLease.acquire()`` re-derives the same key through ``_register_borrow()``.
# A plain Lock would self-deadlock on that re-entry.
_SESSIONS_GUARD = threading.RLock()


class _Session:
    __slots__ = ("path", "lease", "interlock", "borrows", "closing")

    def __init__(self, path, lease):
        self.path = path
        self.lease = lease
        self.interlock = threading.RLock()
        self.borrows = 0
        self.closing = False

    @property
    def stream(self):
        return self.lease._file


def _session_key(path):
    # No OSError fallback: ``Path.resolve()`` is non-strict, and an ``abspath``
    # fallback would key the same lock file under a second name -- the session
    # would stop re-entering and a second OS handle would be opened behind it.
    # Failing loudly is the only answer that keeps one file = one session key.
    return os.path.normcase(str(Path(path).resolve()))


def claim_session(path=None):
    """This process owns ``path`` until ``release_session()``; re-entrant inside."""
    target = DEFAULT_LOCK if path is None else path
    key = _session_key(target)
    with _SESSIONS_GUARD:
        session = _SESSIONS.get(key)
        if session is not None and not session.closing and session.stream is not None:
            return session.lease
        lease = DeviceLease(target)
        lease.acquire()
        _SESSIONS[key] = _Session(Path(target), lease)
        return lease


def release_session(path=None):
    """Drop session ownership; a later acquire from any process can win again.

    Blocks until every borrow registered before this call has finished, so the
    standard lock is never handed back while a worker thread, an in-flight
    handler or a child script still owns device access.
    """
    target = DEFAULT_LOCK if path is None else path
    key = _session_key(target)
    with _SESSIONS_GUARD:
        session = _SESSIONS.pop(key, None)
        if session is None:
            return False
        session.closing = True
        interlock = session.interlock
    # New borrows are refused from here on (no session in the registry), and
    # this acquire waits for the borrows that were registered just before it.
    interlock.acquire()
    try:
        with _SESSIONS_GUARD:
            if session.borrows:
                # A borrower registered but never released: keep the OS handle.
                # Returning it now would be the same early hand-back bug.
                _SESSIONS[key] = session
                session.closing = False
                return False
        session.lease._nested = False
        session.lease.release()
        return True
    finally:
        interlock.release()


def session_owner(path=None):
    """The live session lease for ``path`` in this process, or None."""
    key = _session_key(DEFAULT_LOCK if path is None else path)
    with _SESSIONS_GUARD:
        session = _SESSIONS.get(key)
        if session is None or session.stream is None:
            return None
        return session.lease


def session_borrow_count(path=None):
    """Registered in-session borrows for ``path`` (test/diagnostic hook)."""
    key = _session_key(DEFAULT_LOCK if path is None else path)
    with _SESSIONS_GUARD:
        session = _SESSIONS.get(key)
        return 0 if session is None else session.borrows


def _register_borrow(path, timeout=None):
    """Register one in-session borrow, or return None when no session owns it."""
    key = _session_key(path)
    with _SESSIONS_GUARD:
        session = _SESSIONS.get(key)
        if session is None or session.closing or session.stream is None:
            return None
        session.borrows += 1
        borrow = _Borrow(session.stream, session.interlock, session.lease, session)
    # Block on the interlock *outside* the registry guard: a holder of the
    # interlock needs the guard to unregister, so holding the guard here would
    # deadlock the two.
    if timeout is None:
        borrow.lock.acquire()
    elif not borrow.lock.acquire(timeout=max(0.0, float(timeout))):
        _unregister_borrow(borrow)
        raise DeviceBusy("会话内设备借用超时，保留现场")
    return borrow


def _unregister_borrow(borrow):
    # 计数挂在借用登记时捕获的会话对象上，不回到登记表里找：release_session()
    # 已经把它摘掉时，回查会漏减，留下一个永远“未释放”的借用。
    session = borrow.session
    with _SESSIONS_GUARD:
        if session.borrows:
            session.borrows -= 1


def _drop_borrow(borrow):
    _unregister_borrow(borrow)
    borrow.lock.release()


# ---------------------------------------------------------------------------
# One canonical module object per process
#
# The launcher puts both the tree root and ``tools`` on ``sys.path``, so the same
# file can be reached as ``device_lease`` and as ``tools.device_lease``.  Python
# would then execute it twice and give each name its own ``_SESSIONS`` table —
# the scheduler would take a second OS handle on the standard lock while the
# console believed it already held it.  Registering the canonical module under
# both names makes either import order resolve to one registry.
# ---------------------------------------------------------------------------
def _install_canonical_alias():
    this = sys.modules.get(__name__)
    if this is None:                      # pragma: no cover - import machinery
        return
    here = Path(__file__).resolve()
    for alias in ("device_lease", "tools.device_lease"):
        other = sys.modules.get(alias)
        if other is None or other is this:
            sys.modules[alias] = this
            continue
        other_file = getattr(other, "__file__", None)
        if other_file and Path(other_file).resolve() == here:
            # Same file under two names: collapse onto this instance.
            sys.modules[alias] = this
            continue
        raise RuntimeError(
            "device_lease: 同一进程出现两份不同的租约模块（%s vs %s），拒绝双状态"
            % (other_file, here))
    this.__canonical_aliases__ = ("device_lease", "tools.device_lease")


_install_canonical_alias()
