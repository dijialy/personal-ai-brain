"""跨进程写锁、路径非链接安全校验与原子发布事务原语。

仅依赖 Python 3.11 标准库：
- Windows (NTFS/ReFS)：ctypes kernel32.LockFileEx / UnlockFileEx；propose 用 os.rename，promote 用 os.replace。
- POSIX (ext4/xfs/btrfs/APFS/tmpfs)：fcntl.flock；propose 用 os.link + os.unlink，promote 保留权限位后 os.replace。
"""

from __future__ import annotations

import errno
import os
import re
import stat
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from brainkit.mcp.validation import ValidationReport

LOCK_TIMEOUT_SECONDS = 5.0
_MAX_INODE_RETRIES = 3
_RETRY_INITIAL_S = 0.01
_RETRY_STEP_S = 0.01
_RETRY_MAX_S = 0.05

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}

if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
    _LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
    _ERROR_LOCK_VIOLATION = 33

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.LockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.LockFileEx.restype = wintypes.BOOL
    _kernel32.UnlockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.UnlockFileEx.restype = wintypes.BOOL
else:
    import fcntl


class WriteLockBusyError(RuntimeError):
    """写锁在超时窗口内持续被其他协作进程占用（F11a，可重试）。"""

    code = "write_lock_busy"

    def __init__(self, message: str = "仓库写锁正被其他写入占用，请稍后重试") -> None:
        super().__init__(message)


class WriteLockUnavailableError(RuntimeError):
    """写锁基础设施不可用（F11b，fail closed，不可重试）。"""

    code = "write_lock_unavailable"

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(f"校验不可用：仓库写锁不可用（{detail}）")


class PublishUnavailableError(RuntimeError):
    """目标路径或文件系统不支持安全原子发布（F12，fail closed）。"""

    code = "publish_unavailable"

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(f"校验不可用：目标路径或文件系统不支持安全原子发布（{detail}）")


class TargetExistsError(ValueError):
    """目标路径已存在且拒绝覆盖。"""


class RecordChangedError(ValueError):
    """锁外人工确认期间目标记录字节发生变化。"""


def is_reparse_or_symlink(path: Path) -> bool:
    """识别符号链接与 Windows 重解析点（含目录联接与失效链接）。"""
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    try:
        st = path.lstat()
    except FileNotFoundError:
        if os.name == "nt" and reparse_flag:
            try:
                with os.scandir(path.parent) as entries:
                    for entry in entries:
                        if os.path.normcase(entry.name) == os.path.normcase(path.name):
                            attrs = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0) or 0
                            return bool(attrs & reparse_flag)
            except (FileNotFoundError, NotADirectoryError, PermissionError):
                pass
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(reparse_flag and ((getattr(st, "st_file_attributes", 0) or 0) & reparse_flag))


def is_valid_relative_posix(relative: str) -> bool:
    """检查相对 POSIX 路径不含反斜杠、盘符、绝对前缀、空段或 .. / .。"""
    if not relative or "\\" in relative or relative.startswith("/") or re.match(r"^[A-Za-z]:", relative):
        return False
    return all(part not in ("", ".", "..") for part in relative.split("/"))


def check_target_boundary(root: Path, relative: str, *, create_parents: bool) -> tuple[Path, Path]:
    """校验相对路径位于 root 内且各段非链接/重解析点；按需逐层创建父目录。"""
    if not is_valid_relative_posix(relative):
        raise PublishUnavailableError(f"非法相对路径 {relative}")
    try:
        resolved_root = Path(root).resolve()
    except (OSError, RuntimeError) as exc:
        raise PublishUnavailableError("仓库根目录不可解析") from exc

    parts = relative.split("/")
    cur = resolved_root
    for part in parts[:-1]:
        cur = cur / part
        try:
            if is_reparse_or_symlink(cur):
                raise PublishUnavailableError(f"父目录 {part} 为符号链接或重解析点")
            try:
                st = cur.lstat()
            except FileNotFoundError:
                if not create_parents:
                    continue
                cur.mkdir(exist_ok=True)
                if is_reparse_or_symlink(cur):
                    raise PublishUnavailableError(f"父目录 {part} 为符号链接或重解析点")
                st = cur.lstat()
            if not stat.S_ISDIR(st.st_mode):
                raise PublishUnavailableError(f"父路径 {part} 不是目录")
            if not cur.resolve().is_relative_to(resolved_root):
                raise PublishUnavailableError(f"父目录 {part} 越出仓库根")
        except PublishUnavailableError:
            raise
        except (OSError, RuntimeError) as exc:
            raise PublishUnavailableError(f"无法校验父目录 {part}") from exc

    target_path = resolved_root.joinpath(*parts)
    try:
        if is_reparse_or_symlink(target_path):
            raise PublishUnavailableError("目标路径为符号链接或重解析点")
        if not target_path.resolve().is_relative_to(resolved_root):
            raise PublishUnavailableError("目标路径越出仓库根")
    except PublishUnavailableError:
        raise
    except (OSError, RuntimeError) as exc:
        raise PublishUnavailableError("无法校验目标路径边界") from exc
    return target_path.parent, target_path


def _thread_lock_for(resolved_root: Path) -> threading.Lock:
    key = os.path.normcase(str(resolved_root))
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


def _try_lock_fd(fd: int) -> bool:
    if os.name == "nt":
        handle = msvcrt.get_osfhandle(fd)
        overlapped = _OVERLAPPED()
        ctypes.set_last_error(0)
        locked = _kernel32.LockFileEx(
            handle,
            _LOCKFILE_EXCLUSIVE_LOCK | _LOCKFILE_FAIL_IMMEDIATELY,
            0,
            1,
            0,
            ctypes.byref(overlapped),
        )
        if locked:
            return True
        err = ctypes.get_last_error()
        if err == _ERROR_LOCK_VIOLATION:
            return False
        raise WriteLockUnavailableError(f"系统文件锁失败（Win32 错误 {err}）")

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
            return False
        raise WriteLockUnavailableError(f"系统文件锁失败（errno={exc.errno}）") from exc


def _unlock_fd(fd: int) -> None:
    if os.name == "nt":
        _kernel32.UnlockFileEx(msvcrt.get_osfhandle(fd), 0, 1, 0, ctypes.byref(_OVERLAPPED()))
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


def _open_lock_file(resolved_root: Path) -> tuple[Path, int]:
    meta_dir = resolved_root / ".brain"
    try:
        if is_reparse_or_symlink(meta_dir):
            raise WriteLockUnavailableError(".brain 为符号链接或重解析点")
        try:
            dir_st = meta_dir.lstat()
        except FileNotFoundError:
            meta_dir.mkdir(exist_ok=True)
            if is_reparse_or_symlink(meta_dir):
                raise WriteLockUnavailableError(".brain 为符号链接或重解析点")
            dir_st = meta_dir.lstat()
        if not stat.S_ISDIR(dir_st.st_mode):
            raise WriteLockUnavailableError(".brain 不是目录")
        if not meta_dir.resolve().is_relative_to(resolved_root):
            raise WriteLockUnavailableError(".brain 越出仓库根")
    except WriteLockUnavailableError:
        raise
    except (OSError, RuntimeError) as exc:
        raise WriteLockUnavailableError("无法访问 .brain 目录") from exc

    lock_path = meta_dir / "write.lock"
    try:
        if is_reparse_or_symlink(lock_path):
            raise WriteLockUnavailableError("write.lock 为符号链接或重解析点")
        try:
            pre_st = lock_path.lstat()
        except FileNotFoundError:
            pre_st = None
        if pre_st is not None:
            if not stat.S_ISREG(pre_st.st_mode):
                raise WriteLockUnavailableError("write.lock 不是普通文件")
            if not lock_path.resolve().is_relative_to(resolved_root):
                raise WriteLockUnavailableError("write.lock 越出仓库根")
    except WriteLockUnavailableError:
        raise
    except (OSError, RuntimeError) as exc:
        raise WriteLockUnavailableError("无法检查 write.lock") from exc

    flags = (
        os.O_CREAT | os.O_RDWR | os.O_BINARY
        if os.name == "nt"
        else os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        fd = os.open(lock_path, flags, 0o666)
    except OSError as exc:
        raise WriteLockUnavailableError(f"无法打开 write.lock（errno={exc.errno}）") from exc

    try:
        fd_st = os.fstat(fd)
        if not stat.S_ISREG(fd_st.st_mode):
            raise WriteLockUnavailableError("write.lock 打开后不是普通文件")
        if os.name == "nt" and (
            is_reparse_or_symlink(lock_path) or not os.path.samestat(fd_st, lock_path.lstat())
        ):
            raise WriteLockUnavailableError("write.lock 打开瞬间身份变化")
    except WriteLockUnavailableError:
        os.close(fd)
        raise
    except OSError as exc:
        os.close(fd)
        raise WriteLockUnavailableError("无法核验已打开的 write.lock") from exc
    return lock_path, fd


def _lock_same_inode(lock_path: Path, fd: int) -> bool:
    try:
        if is_reparse_or_symlink(lock_path):
            return False
        cur_st = lock_path.lstat()
        return stat.S_ISREG(cur_st.st_mode) and os.path.samestat(os.fstat(fd), cur_st)
    except OSError:
        return False


@contextmanager
def write_lock(root: Path | str, *, timeout: float = LOCK_TIMEOUT_SECONDS) -> Iterator[Path]:
    """获取仓库级跨进程+跨线程排他写锁（.brain/write.lock），释放时永不删除锁文件。"""
    try:
        resolved_root = Path(root).resolve()
        if not stat.S_ISDIR(resolved_root.stat().st_mode):
            raise WriteLockUnavailableError("仓库根目录不可用")
    except WriteLockUnavailableError:
        raise
    except (OSError, RuntimeError) as exc:
        raise WriteLockUnavailableError("仓库根目录不可用") from exc

    deadline = time.monotonic() + max(0.0, timeout)
    tlock = _thread_lock_for(resolved_root)
    acquired_thread = (
        tlock.acquire(blocking=False)
        if timeout <= 0
        else tlock.acquire(timeout=max(0.0, deadline - time.monotonic()))
    )
    if not acquired_thread:
        raise WriteLockBusyError()

    fd: int | None = None
    locked = False
    try:
        for attempt in range(_MAX_INODE_RETRIES):
            lock_path, fd = _open_lock_file(resolved_root)
            sleep_s = _RETRY_INITIAL_S
            while True:
                if _try_lock_fd(fd):
                    locked = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    os.close(fd)
                    fd = None
                    raise WriteLockBusyError()
                time.sleep(min(sleep_s, remaining))
                sleep_s = min(_RETRY_MAX_S, sleep_s + _RETRY_STEP_S)

            if _lock_same_inode(lock_path, fd):
                break
            try:
                _unlock_fd(fd)
            finally:
                locked = False
                os.close(fd)
                fd = None
            if attempt + 1 >= _MAX_INODE_RETRIES or time.monotonic() >= deadline:
                raise WriteLockUnavailableError("write.lock 游离 inode 重试超限")

        yield lock_path
    finally:
        if fd is not None:
            try:
                if locked:
                    _unlock_fd(fd)
            except OSError as exc:
                print(f"brain lock warn: unlock failed: {exc.errno}", file=sys.stderr)
            finally:
                os.close(fd)
        tlock.release()


def _unlink_temp_quietly(tmp_path: Path) -> None:
    try:
        os.unlink(tmp_path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        print(f"brain publish warn: temp cleanup failed: {tmp_path.name} ({exc.errno})", file=sys.stderr)


def _write_temp_file(parent: Path, content: bytes, *, mode: int | None = None) -> Path:
    tmp_path = parent / f".brain-tmp.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= os.O_BINARY if os.name == "nt" else getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp_path, flags, 0o666)
    except OSError as exc:
        raise PublishUnavailableError(f"无法创建同目录临时文件（errno={exc.errno}）") from exc

    try:
        try:
            stream = os.fdopen(fd, "wb")
        except Exception:
            os.close(fd)
            raise
        with stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None and os.name == "posix":
            os.chmod(tmp_path, mode)
    except OSError as exc:
        _unlink_temp_quietly(tmp_path)
        raise PublishUnavailableError(f"写入或刷盘临时文件失败（errno={exc.errno}）") from exc
    except Exception:
        _unlink_temp_quietly(tmp_path)
        raise
    return tmp_path


def _fsync_dir_posix(parent: Path) -> None:
    if os.name != "posix":
        return
    dir_fd = -1
    try:
        dir_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        os.fsync(dir_fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.EBADF, errno.EROFS):
            print(f"brain publish warn: dir fsync failed: {exc.errno}", file=sys.stderr)
    finally:
        if dir_fd >= 0:
            os.close(dir_fd)


def _ensure_target_absent(target_path: Path, relative: str) -> None:
    try:
        target_path.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise PublishUnavailableError("无法检查目标文件状态") from exc
    if is_reparse_or_symlink(target_path):
        raise PublishUnavailableError("目标路径为符号链接或重解析点")
    raise TargetExistsError(f"目标文件已存在，拒绝覆盖：{relative}")


def publish_exclusive(root: Path | str, relative: str, content: bytes) -> Path:
    """不覆盖原子发布新记录：同目录临时文件 + fsync + NTFS os.rename / POSIX os.link。"""
    parent, target_path = check_target_boundary(Path(root), relative, create_parents=True)
    _ensure_target_absent(target_path, relative)
    tmp_path = _write_temp_file(parent, content)
    if os.name == "nt":
        try:
            os.rename(tmp_path, target_path)
        except FileExistsError as exc:
            _unlink_temp_quietly(tmp_path)
            raise TargetExistsError(f"目标文件已存在，拒绝覆盖：{relative}") from exc
        except OSError as exc:
            _unlink_temp_quietly(tmp_path)
            raise PublishUnavailableError(f"原子发布失败（errno={exc.errno}）") from exc
        return target_path

    try:
        os.link(tmp_path, target_path)
    except FileExistsError as exc:
        _unlink_temp_quietly(tmp_path)
        raise TargetExistsError(f"目标文件已存在，拒绝覆盖：{relative}") from exc
    except OSError as exc:
        _unlink_temp_quietly(tmp_path)
        raise PublishUnavailableError(f"文件系统不支持原子不覆盖发布（errno={exc.errno}）") from exc

    # os.link 返回即提交点：后续清理或目录 fsync 失败不得回滚目标文件。
    _unlink_temp_quietly(tmp_path)
    _fsync_dir_posix(parent)
    return target_path


def _check_replaceable_target(target_path: Path) -> os.stat_result:
    if is_reparse_or_symlink(target_path):
        raise PublishUnavailableError("目标路径为符号链接或重解析点")
    try:
        st = target_path.lstat()
    except FileNotFoundError as exc:
        raise RecordChangedError("确认期间记录发生变化，请重新审核") from exc
    except OSError as exc:
        raise PublishUnavailableError("无法检查目标文件状态") from exc
    if not stat.S_ISREG(st.st_mode):
        raise PublishUnavailableError("目标路径不是普通文件")
    readonly_flag = getattr(stat, "FILE_ATTRIBUTE_READONLY", 0)
    if os.name == "nt" and readonly_flag and ((getattr(st, "st_file_attributes", 0) or 0) & readonly_flag):
        raise PublishUnavailableError("目标文件为只读，拒绝覆盖")
    return st


def publish_replace(
    root: Path | str,
    relative: str,
    content: bytes,
    *,
    orig_stat: os.stat_result | None = None,
) -> Path:
    """同目录原子替换已有记录：保留 POSIX 权限位 / 拒绝 Windows 只读与链接目标。"""
    parent, target_path = check_target_boundary(Path(root), relative, create_parents=False)
    st = _check_replaceable_target(target_path)
    mode = stat.S_IMODE((orig_stat or st).st_mode) if os.name == "posix" else None
    tmp_path = _write_temp_file(parent, content, mode=mode)
    try:
        os.replace(tmp_path, target_path)
    except OSError as exc:
        _unlink_temp_quietly(tmp_path)
        raise PublishUnavailableError(f"原子替换发布失败（errno={exc.errno}）") from exc
    _fsync_dir_posix(parent)
    return target_path


def _require_root_dir(root_path: Path) -> None:
    from brainkit.mcp.validation import VerificationFailure, VerificationUnavailableError

    try:
        if not stat.S_ISDIR(root_path.stat().st_mode):
            raise VerificationUnavailableError(
                VerificationFailure("root_unavailable", "校验不可用：仓库根目录不可用")
            )
    except VerificationUnavailableError:
        raise
    except OSError as exc:
        raise VerificationUnavailableError(
            VerificationFailure("root_unavailable", "校验不可用：仓库根目录不可用")
        ) from exc


def apply_locked_record_create(
    root: Path | str,
    relative: str,
    content: bytes,
    *,
    lock_timeout: float = LOCK_TIMEOUT_SECONDS,
) -> ValidationReport:
    """持写锁执行边界复核 -> 目标不存在检查 -> 候选验证 -> 不覆盖原子发布。"""
    from brainkit.mcp.validation import (
        ValidationRejectedError,
        VerificationUnavailableError,
        validate_candidate,
    )

    root_path = Path(root)
    _require_root_dir(root_path)
    with write_lock(root_path, timeout=lock_timeout):
        _, target_path = check_target_boundary(root_path, relative, create_parents=False)
        _ensure_target_absent(target_path, relative)
        report = validate_candidate(root_path, relative, content, before_bytes=None)
        if report.verification_error is not None:
            raise VerificationUnavailableError(report.verification_error)
        if not report.ok:
            raise ValidationRejectedError(report)
        publish_exclusive(root_path, relative, content)
        return report


def apply_locked_record_update(
    root: Path | str,
    relative: str,
    expected_before_bytes: bytes,
    transform_fn: Callable[[bytes], bytes],
    *,
    lock_timeout: float = LOCK_TIMEOUT_SECONDS,
    require_change: bool = False,
) -> ValidationReport:
    """可复用锁内更新事务（供 promote 与后续 review 复用）：锁 -> 边界/非链接 -> 逐字节复核 -> 变换 -> 校验 -> 原子替换。"""
    from brainkit.mcp.validation import (
        ValidationRejectedError,
        VerificationUnavailableError,
        validate_candidate,
    )

    root_path = Path(root)
    _require_root_dir(root_path)
    with write_lock(root_path, timeout=lock_timeout):
        _, target_path = check_target_boundary(root_path, relative, create_parents=False)
        st = _check_replaceable_target(target_path)
        try:
            locked_bytes = target_path.read_bytes()
        except FileNotFoundError as exc:
            raise RecordChangedError("确认期间记录发生变化，请重新审核") from exc
        except OSError as exc:
            raise PublishUnavailableError("无法重读目标文件") from exc
        if locked_bytes != expected_before_bytes:
            raise RecordChangedError("确认期间记录发生变化，请重新审核")

        after_bytes = transform_fn(locked_bytes)
        report = validate_candidate(root_path, relative, after_bytes, before_bytes=locked_bytes)
        if report.verification_error is not None:
            raise VerificationUnavailableError(report.verification_error)
        if not report.ok:
            raise ValidationRejectedError(report)
        if require_change and after_bytes == locked_bytes:
            raise ValueError("记录格式无法安全原地更新，请手工修复后再试")
        publish_replace(root_path, relative, after_bytes, orig_stat=st)
        return report
