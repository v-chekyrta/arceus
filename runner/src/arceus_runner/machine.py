"""This machine's own processes and folders, as cleanup reads and removes them (Docker and git have their own).

A removal acts on exactly what was checked: a process through a pidfd taken after its start time was compared, a
folder through descriptors opened without following links, never by a name something could be put in place of
meanwhile. Which process or folder goes is decided in cleanup.py; the pass's time is checked as each one goes.
"""

from __future__ import annotations

import os
import re
import signal
import stat
import sys
import time
from collections.abc import Callable
import dataclasses
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from arceus_runner.cleanup import Item

SESSION_COMMS = ("tmux", "claude", "codex")  # a process below one of these belongs to a live session
OUT_OF_TIME = "out of time"


def inside(path: str | None, roots: tuple[str, ...]) -> bool:
    if not path:
        return False
    p = os.path.normpath(path)
    return any(p == r or p.startswith(r + os.sep) for r in roots)


def _entries(path: Path, out_of_time: Callable[[], bool] = lambda: False):
    """Every entry below `path`, links not followed, as os.DirEntry; the pass's time is checked as it goes, not
    only between folders, so a folder of a million files cannot hold the tick."""
    todo, n = [str(path)], 0
    while todo:
        try:
            with os.scandir(todo.pop()) as it:
                for e in it:
                    n += 1
                    if n % 256 == 0 and out_of_time():
                        raise TimeoutError(f"{path}: {OUT_OF_TIME}")
                    if e.is_dir(follow_symlinks=False):
                        todo.append(e.path)
                    yield e
        except (FileNotFoundError, PermissionError, NotADirectoryError):
            continue
    if out_of_time():
        raise TimeoutError(f"{path}: {OUT_OF_TIME}")


def tree_size(path: Path, out_of_time: Callable[[], bool] = lambda: False) -> int:
    total = 0
    for e in _entries(path, out_of_time):
        if not e.is_dir(follow_symlinks=False):
            try:
                total += e.stat(follow_symlinks=False).st_size
            except OSError:
                pass
    return total


@dataclass(frozen=True)
class TreeStats:
    bytes: int
    changed: float       # the newest modification time of the folder or anything below it (epoch seconds)
    foreign: int         # folders below it this user does not own: what a container running as root made


def tree_stats(path: Path, out_of_time: Callable[[], bool] = lambda: False) -> TreeStats:
    st = path.lstat()
    total, newest, foreign, me = 0, st.st_mtime, 0, os.getuid()
    for e in _entries(path, out_of_time):
        try:
            s = e.stat(follow_symlinks=False)
        except OSError:
            continue
        newest = max(newest, s.st_mtime)
        if e.is_dir(follow_symlinks=False):
            foreign += s.st_uid != me
        else:
            total += s.st_size
    return TreeStats(total, newest, foreign)


# -- processes -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Proc:
    pid: int
    ticks: int           # start time in clock ticks after boot: with the pid, which process this is
    started: datetime
    cwd: str
    cmd: str
    session: bool        # below a tmux, claude or codex process (or the runner): a live session's own


def _stat(pid: int, proc: Path) -> tuple[int, str, int] | None:
    """(parent pid, command name, start ticks) from /proc/<pid>/stat."""
    try:
        text = (proc / str(pid) / "stat").read_text()
    except OSError:
        return None
    comm = text[text.index("(") + 1:text.rindex(")")]
    rest = text[text.rindex(")") + 2:].split()
    return int(rest[1]), comm, int(rest[19])


def scan_processes(roots: tuple[str, ...], proc: Path = Path("/proc"),
                   out_of_time: Callable[[], bool] = lambda: False) -> list[Proc]:
    """This user's processes whose working folder is in the workspace (Linux; elsewhere none). The pass's time
    is checked as it goes."""
    def check(n: int) -> None:
        if n % 128 == 0 and out_of_time():
            raise TimeoutError(f"processes: {OUT_OF_TIME}")
    try:
        btime = int(next(line.split()[1] for line in (proc / "stat").read_text().splitlines()
                         if line.startswith("btime")))
    except (OSError, StopIteration, ValueError):
        return []
    hz = os.sysconf("SC_CLK_TCK")
    me, mine = os.getuid(), os.getpid()
    info = {}
    for n, d in enumerate(proc.iterdir(), 1):
        check(n)
        if d.name.isdigit() and (s := _stat(int(d.name), proc)):
            info[int(d.name)] = s
    out, steps = [], 0
    for n, (pid, (ppid, comm, ticks)) in enumerate(info.items(), 1):
        check(n)
        if pid == mine:
            continue
        try:
            if (proc / str(pid)).stat().st_uid != me:
                continue
            cwd = os.readlink(proc / str(pid) / "cwd")
            cmd = (proc / str(pid) / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:
            continue
        if not inside(cwd, roots):
            continue
        session, seen, p = comm.startswith(SESSION_COMMS), set(), ppid
        while not session and p > 1 and p in info and p not in seen:
            steps += 1
            check(steps)
            seen.add(p)
            session = p == mine or info[p][1].startswith(SESSION_COMMS)
            p = info[p][0]
        out.append(Proc(pid, ticks, datetime.fromtimestamp(btime + ticks / hz, UTC), cwd, cmd or comm, session))
    return out


CODEX_SANDBOX = "codex-linux-sandbox"  # what Codex runs each command it is given under, in a session of its own


@dataclass(frozen=True)
class Stray:
    """A command Codex started and left running when it ended: the sandbox launcher's session, which nothing reads
    or writes any more. Codex is its launcher's parent for as long as it lives, so a launcher whose parent is not
    Codex is one whose Codex is gone."""
    leader: Proc                 # the launcher, the session's leader
    members: tuple[Proc, ...]    # every process of its session, the newest first, the leader last
    rss: int                     # bytes the session holds in memory


def _stat_fields(pid: int, proc: Path) -> tuple[str, list[str]] | None:
    """(command name, the fields after it) from /proc/<pid>/stat: [1] parent, [3] session, [19] start ticks,
    [21] resident pages."""
    try:
        text = (proc / str(pid)).joinpath("stat").read_text()
    except OSError:
        return None
    return text[text.index("(") + 1:text.rindex(")")], text[text.rindex(")") + 2:].split()


def codex_strays(proc: Path = Path("/proc"), out_of_time: Callable[[], bool] = lambda: False) -> list[Stray]:
    """This user's sessions led by Codex's sandbox launcher whose parent is no longer a `codex` process (Linux;
    elsewhere none). A launcher that is not its session's leader is left alone: its session may hold others."""
    try:
        btime = int(next(line.split()[1] for line in (proc / "stat").read_text().splitlines()
                         if line.startswith("btime")))
    except (OSError, StopIteration, ValueError):
        return []
    hz, me, page = os.sysconf("SC_CLK_TCK"), os.getuid(), os.sysconf("SC_PAGE_SIZE")
    info: dict[int, tuple[str, list[str]]] = {}
    mine: set[int] = set()
    for n, d in enumerate(proc.iterdir(), 1):
        if n % 128 == 0 and out_of_time():
            raise TimeoutError(f"processes: {OUT_OF_TIME}")
        if d.name.isdigit() and (s := _stat_fields(int(d.name), proc)):
            info[int(d.name)] = s
            try:
                if d.stat().st_uid == me:
                    mine.add(int(d.name))
            except OSError:
                pass

    def as_proc(pid: int) -> Proc | None:
        try:
            cwd = os.readlink(proc / str(pid) / "cwd")
            cmd = (proc / str(pid) / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:
            cwd, cmd = "", ""
        if not cmd and _stat_fields(pid, proc) is None:
            return None  # it ended
        ticks = int(info[pid][1][19])
        return Proc(pid, ticks, datetime.fromtimestamp(btime + ticks / hz, UTC), cwd, cmd or info[pid][0], False)

    out = []
    for pid in sorted(mine):
        comm, f = info[pid]
        if int(f[3]) != pid or not comm.startswith("codex"):
            continue
        try:
            argv0 = (proc / str(pid) / "cmdline").read_bytes().split(b"\0", 1)[0].decode(errors="replace")
        except OSError:
            continue
        if os.path.basename(argv0) != CODEX_SANDBOX:
            continue
        parent = info.get(int(f[1]))
        if parent and parent[0].startswith("codex"):
            continue  # its Codex still runs
        session = [p for p in mine if p != pid and int(info[p][1][3]) == pid]
        members = [m for p in sorted(session, key=lambda p: -int(info[p][1][19])) + [pid] if (m := as_proc(p))]
        if not members or members[-1].pid != pid:
            continue
        rss = sum(int(info[p][1][21]) for p in session + [pid]) * page
        out.append(Stray(members[-1], tuple(members), rss))
    return out


@dataclass(frozen=True)
class Running:
    """One of this user's processes, anywhere: what may still use a folder in the temporary folder."""
    comm: str
    started: datetime
    cwd: str
    cmd: str
    files: tuple[str, ...] = ()  # what its open descriptors point to
    readable: bool = True  # False: alive, but some of its folder, command line or descriptors could not be read
    # Hidden because it changed to this user from root, as the user's systemd manager or an sshd session does: its
    # parent is another user's, or such a process itself. What an agent starts is not.
    from_root: bool = False


def own_processes(proc: Path = Path("/proc"), out_of_time: Callable[[], bool] = lambda: False) -> list[Running] | None:
    """Every process of this user, with when it started, where it works, its command line and open files, each
    read on its own: what could be read is kept, and a process missing any of it is `readable=False`. None without
    /proc (not Linux). A process that ended meanwhile is left out."""
    try:
        btime = int(next(line.split()[1] for line in (proc / "stat").read_text().splitlines()
                         if line.startswith("btime")))
    except (OSError, StopIteration, ValueError):
        return None
    hz, me = os.sysconf("SC_CLK_TCK"), os.getuid()
    found: dict[int, tuple[int, Running]] = {}
    for n, d in enumerate(proc.iterdir(), 1):
        if n % 128 == 0 and out_of_time():
            raise TimeoutError(f"processes: {OUT_OF_TIME}")
        if not d.name.isdigit():
            continue
        try:
            if d.stat().st_uid != me:
                continue
        except OSError:
            continue
        s = _stat(int(d.name), proc)
        if s is None:
            continue  # it ended
        gone, hidden, cwd, cmd, files = False, False, "", "", []
        try:
            cwd = os.readlink(d / "cwd")
        except FileNotFoundError:
            gone = True
        except OSError:
            hidden = True
        try:
            cmd = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
        except FileNotFoundError:
            gone = True
        except OSError:
            hidden = True
        try:
            for f in os.scandir(d / "fd"):
                try:
                    files.append(os.readlink(f.path))
                except FileNotFoundError:
                    continue  # closed meanwhile
                except OSError:
                    hidden = True
        except FileNotFoundError:
            gone = True
        except OSError:
            hidden = True
        if gone and _stat(int(d.name), proc) is None:
            continue  # it ended while it was read
        hidden = hidden or gone
        found[int(d.name)] = (s[0], Running(s[1], datetime.fromtimestamp(btime + s[2] / hz, UTC), cwd, cmd,
                                            tuple(files), readable=not hidden))

    def from_root(pid: int, seen: frozenset = frozenset()) -> bool:
        ppid, r = found[pid]
        if r.readable or pid in seen:
            return False
        if ppid not in found:
            return ppid > 0 and _owner(proc / str(ppid)) not in (None, me)
        return from_root(ppid, seen | {pid})
    return [dataclasses.replace(r, from_root=from_root(pid)) if not r.readable else r for pid, (_, r) in found.items()]


def _owner(path: Path) -> int | None:
    try:
        return path.stat().st_uid
    except OSError:
        return None


def kill_process(p: Proc, wait: float = 10, proc: Path = Path("/proc")) -> str:
    """SIGTERM, then SIGKILL, to exactly this process: a pid handle taken after checking its start time, so a
    pid reused by another process is never signalled."""
    def same() -> bool:
        s = _stat(p.pid, proc)
        return s is not None and s[2] == p.ticks
    if not hasattr(os, "pidfd_open"):
        return "kept"  # no race-free handle on this system: never signal by pid alone
    try:
        fd = os.pidfd_open(p.pid)
    except ProcessLookupError:
        return "gone"
    try:
        if not same():
            return "gone"
        signal.pidfd_send_signal(fd, signal.SIGTERM)
        deadline = time.monotonic() + wait
        while same() and time.monotonic() < deadline:
            time.sleep(0.2)
        if same():
            signal.pidfd_send_signal(fd, signal.SIGKILL)
    except ProcessLookupError:
        pass
    finally:
        os.close(fd)
    return "done"


# -- folders ---------------------------------------------------------------------------------------


def mount_points(mountinfo: Path = Path("/proc/self/mountinfo")) -> list[str] | None:
    """Every mount point (Linux). A bind mount of the same file system has the same st_dev, so only this list
    shows it. None on Linux when it cannot be read: then nothing is deleted. Elsewhere: none, and the st_dev
    walk below is the check."""
    try:
        lines = mountinfo.read_text().splitlines()
    except OSError:
        return None if sys.platform.startswith("linux") else []
    def unescape(p: str) -> str:
        return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), p)
    return [unescape(line.split()[4]) for line in lines if len(line.split()) > 4]


def remove_tree(path: Path, parent: Path, it: Item | None = None, *,
                out_of_time: Callable[[], bool] = lambda: False) -> str:
    """Delete a folder that is really where it was planned: not a symbolic link, its parent the expected one,
    no other file system mounted inside. The folder checked is the one deleted: it is opened, compared with what
    was checked, and emptied through that descriptor, each folder below opened the same way, never by a path that
    something could be put in place of meanwhile. Links are removed, never followed; another file system inside
    stops it. The pass's time is checked at every entry: what is left of a cut folder stays under its own name,
    for the next pass."""
    def kept(why: str) -> str:
        if it:
            it.detail["kept"] = why
        return "kept"
    try:
        st = path.lstat()
    except FileNotFoundError:
        return "gone"
    if not stat.S_ISDIR(st.st_mode):
        return kept("not a plain folder")
    if os.path.realpath(path.parent) != os.path.normpath(parent):
        return kept("its parent is not the folder it was planned in")
    try:
        parent_st = os.stat(parent)
    except FileNotFoundError:
        return "gone"
    if st.st_dev != parent_st.st_dev:
        return kept("a file system is mounted on it")
    target = os.path.realpath(path)
    mounts = mount_points()
    if mounts is None:
        return kept("the mount table could not be read")
    if any(inside(m, (target,)) for m in mounts):
        return kept("a file system is mounted on or inside it")
    for e in _entries(path, out_of_time):
        if e.is_dir(follow_symlinks=False) and e.stat(follow_symlinks=False).st_dev != st.st_dev:
            return kept("another file system is mounted inside")
    # The parent is held open from here: a link put in place of it, or of a folder above it, after the checks
    # cannot send the removal elsewhere.
    pfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        held = os.fstat(pfd)
        if (held.st_dev, held.st_ino) != (parent_st.st_dev, parent_st.st_ino):
            return kept("its parent changed while it was checked")
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=pfd)
        except FileNotFoundError:
            return "gone"
        except NotADirectoryError:
            return kept("another folder took its place while it was checked")
        try:
            if not _same(os.fstat(fd), st):
                return kept("another folder took its place while it was checked")
            _empty(fd, (st.st_dev, _mount_id(fd)), str(path), out_of_time)
        finally:
            os.close(fd)
        # Now an empty folder; it goes only while its name still means the folder emptied above. (Between this
        # look and rmdir only an empty folder could take its place, and rmdir takes nothing else.)
        try:
            if not _same(os.stat(path.name, dir_fd=pfd, follow_symlinks=False), st):
                return kept("emptied, but another folder took its place meanwhile")
            os.rmdir(path.name, dir_fd=pfd)
        except FileNotFoundError:
            pass
    finally:
        os.close(pfd)
    return "done"


def _same(a: os.stat_result, b: os.stat_result) -> bool:
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def _mount_id(fd: int) -> int | None:
    """Which mount an open folder is on (Linux: /proc/self/fdinfo), read from the descriptor itself, so a bind
    mount of the same file system put inside after the mount table was read still shows. None elsewhere."""
    if not sys.platform.startswith("linux"):
        return None
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():  # unreadable: OSError, nothing goes
        if line.startswith("mnt_id:"):
            return int(line.split()[1])
    raise OSError("fdinfo has no mnt_id")


def _empty(fd: int, mount: tuple[int, int | None], where: str, out_of_time: Callable[[], bool]) -> None:
    """Everything in the open folder `fd`, through descriptors only: each folder below is opened without following
    a link, checked to be the entry just listed and on the same mount (`mount`: st_dev and mount id) before it is
    emptied."""
    with os.scandir(fd) as it:
        entries = [(e.name, e.stat(follow_symlinks=False)) for e in it]
    for name, est in entries:
        if out_of_time():
            raise TimeoutError(f"{where}: {OUT_OF_TIME}, partly removed")
        if stat.S_ISDIR(est.st_mode):
            if est.st_dev != mount[0]:
                raise OSError(f"{where}/{name}: another file system is mounted here; left as it is")
            try:
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                continue
            try:
                if not _same(os.fstat(child), est):
                    raise OSError(f"{where}/{name}: changed while it was removed; left as it is")
                if _mount_id(child) != mount[1]:
                    raise OSError(f"{where}/{name}: something is mounted here; left as it is")
                _empty(child, mount, f"{where}/{name}", out_of_time)
            finally:
                os.close(child)
            os.rmdir(name, dir_fd=fd)
        else:
            try:
                os.unlink(name, dir_fd=fd)
            except FileNotFoundError:
                pass
    if out_of_time():
        raise TimeoutError(f"{where}: {OUT_OF_TIME}, partly removed")
