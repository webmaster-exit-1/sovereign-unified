"""bwrap + rlimit + optional seccomp launcher for the unified kernel.

Invoked as:
    python -m sovereign.sandbox_launch --workspace DIR [--allow-network 0|1]
        [--ro-bind PATH ...] [--host-fs 0|1] [--seccomp-bpf FILE] -- <kernel cmd>

This process is short-lived and single-threaded: it applies the official
SE2 rlimits, then execs bwrap. Seccomp is used only when a BPF file is
provided (pyseccomp was available at session start).

Filesystem view: by default the sandbox gets a tmpfs root with only the
system directories (/usr, /bin, /lib*, a short list of /etc files), the
running Python's prefix, and any --ro-bind paths, all read-only, plus the
writable workspace. $HOME and the rest of the host are NOT visible.
--host-fs 1 restores the old behaviour (`--ro-bind / /`, whole host
readable) and is an explicit opt-in.
"""

from __future__ import annotations

import argparse
import os
import resource
import shutil
import sys
from pathlib import Path

# Official SE2 kernel_2.py rlimits — not loosened.
RLIMIT_VMEM = 1 * 1024 ** 3   # 1 GB virtual memory
RLIMIT_CPU_S = 30             # 30 s CPU time (process lifetime; see README)
RLIMIT_NOFILE = 256
RLIMIT_NPROC = 64

# Read-only system locations a Python kernel needs. Symlinks (merged /usr)
# are recreated as symlinks; missing paths are skipped.
SYSTEM_RO_DIRS = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32")
ETC_FILES = (
    "ld.so.cache", "ld.so.conf", "ld.so.conf.d",
    "passwd", "group", "nsswitch.conf", "localtime", "timezone",
)
ETC_NETWORK_FILES = (
    "resolv.conf", "hosts", "ssl", "ca-certificates", "pki",
)


def _nproc_count() -> int | None:
    """Best-effort count of tasks for this real UID (RLIMIT_NPROC domain)."""
    try:
        import os
        uid = os.getuid()
        proc = Path("/proc")
        count = 0
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                status = (entry / "status").read_text()
            except OSError:
                continue
            for line in status.splitlines():
                if line.startswith("Uid:"):
                    if int(line.split()[1]) == uid:
                        count += 1
                    break
        return count
    except OSError:
        return None


def apply_rlimits() -> None:
    limits = [
        (resource.RLIMIT_AS, (RLIMIT_VMEM, RLIMIT_VMEM)),
        (resource.RLIMIT_CPU, (RLIMIT_CPU_S, RLIMIT_CPU_S)),
        (resource.RLIMIT_NOFILE, (RLIMIT_NOFILE, RLIMIT_NOFILE)),
    ]
    # Official SE2 cap is 64 processes. RLIMIT_NPROC is per-UID, not per
    # sandbox. If this user already has >= 64 tasks, applying 64 would
    # make bwrap fail to fork (EAGAIN). We do not raise the cap; we skip
    # it and warn.
    nproc = _nproc_count()
    if nproc is not None and nproc >= RLIMIT_NPROC:
        print(
            f"sandbox_launch: skipping RLIMIT_NPROC={RLIMIT_NPROC} because "
            f"this UID already has {nproc} tasks; applying it would prevent "
            "the kernel from starting. The official cap is unchanged.",
            file=sys.stderr,
        )
    else:
        limits.append((resource.RLIMIT_NPROC, (RLIMIT_NPROC, RLIMIT_NPROC)))
    for res, limit in limits:
        try:
            resource.setrlimit(res, limit)
        except (resource.error, ValueError, OSError):
            pass


def cgroup_namespace_available() -> bool:
    return Path("/proc/self/ns/cgroup").exists()


def python_prefixes() -> list[str]:
    """Prefixes of the running interpreter that live outside the system dirs."""
    found: list[str] = []
    for prefix in (sys.prefix, sys.exec_prefix, sys.base_prefix, sys.base_exec_prefix):
        real = os.path.realpath(prefix)
        covered = any(
            real == d or real.startswith(d + os.sep)
            for d in (os.path.realpath(p) for p in SYSTEM_RO_DIRS)
        )
        if not covered and real not in found:
            found.append(real)
    return found


def _system_binds(allow_network: bool) -> list[str]:
    args: list[str] = []
    for path in SYSTEM_RO_DIRS:
        if os.path.islink(path):
            args += ["--symlink", os.readlink(path), path]
        elif os.path.exists(path):
            args += ["--ro-bind", path, path]
    etc = list(ETC_FILES) + (list(ETC_NETWORK_FILES) if allow_network else [])
    for name in etc:
        args += ["--ro-bind-try", f"/etc/{name}", f"/etc/{name}"]
    return args


def build_bwrap_cmd(
    workspace: Path,
    kernel_cmd: list[str],
    *,
    allow_network: bool,
    seccomp_fd: int | None,
    ro_binds: list[str] | tuple[str, ...] = (),
    host_fs: bool = False,
) -> list[str]:
    bwrap = shutil.which("bwrap") or "bwrap"
    cmd = [bwrap]
    if host_fs:
        cmd += ["--ro-bind", "/", "/"]
    else:
        cmd += _system_binds(allow_network)
    cmd += [
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
    ]
    # After --tmpfs /tmp so a venv or runtime dir under /tmp still shows up.
    for path in ([] if host_fs else python_prefixes()) + list(ro_binds):
        cmd += ["--ro-bind", path, path]
    cmd += ["--bind", str(workspace), str(workspace)]
    if not host_fs:
        # The root is a tmpfs; keep it read-only so code cannot fill it with
        # files at paths like /etc or /home. /tmp, /dev and the workspace stay
        # writable mounts of their own.
        cmd += ["--remount-ro", "/"]
    cmd += [
        "--chdir", str(workspace),
        "--unshare-pid",
        "--unshare-uts",
        "--unshare-ipc",
        "--die-with-parent",
        "--new-session",
    ]
    if cgroup_namespace_available():
        cmd.append("--unshare-cgroup")
    if not allow_network:
        cmd += ["--unshare-net"]
    if seccomp_fd is not None:
        cmd += ["--seccomp", str(seccomp_fd)]
    cmd += ["--", *kernel_cmd]
    return cmd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sovereign.sandbox_launch")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--allow-network", choices=("0", "1"), default="0")
    parser.add_argument("--ro-bind", action="append", default=[], metavar="PATH",
                        help="extra path to expose read-only (same path inside)")
    parser.add_argument("--host-fs", choices=("0", "1"), default="0",
                        help="1 = expose the whole host read-only (opt-in, weaker)")
    parser.add_argument("--seccomp-bpf", default=None)
    parser.add_argument("kernel_cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    kernel_cmd = list(args.kernel_cmd)
    if kernel_cmd and kernel_cmd[0] == "--":
        kernel_cmd = kernel_cmd[1:]
    if not kernel_cmd:
        print("sandbox_launch: missing kernel command", file=sys.stderr)
        return 2

    apply_rlimits()
    workspace = Path(args.workspace).resolve()
    # Jupyter sets JPY_PARENT_PID so ipykernel can exit when the manager
    # dies. That PID is not visible inside --unshare-pid, so the poller
    # would immediately shut the kernel down. --die-with-parent already
    # covers manager death; drop the host PID watch inside the sandbox.
    os.environ.pop("JPY_PARENT_PID", None)
    bpf_fd = None
    if args.seccomp_bpf:
        bpf_fd = os.open(args.seccomp_bpf, os.O_RDONLY)
        try:
            os.set_inheritable(bpf_fd, True)
        except AttributeError:
            pass
    try:
        cmd = build_bwrap_cmd(
            workspace,
            kernel_cmd,
            allow_network=args.allow_network == "1",
            seccomp_fd=bpf_fd,
            ro_binds=args.ro_bind,
            host_fs=args.host_fs == "1",
        )
        os.execvp(cmd[0], cmd)
    finally:
        # execvp does not return on success
        if bpf_fd is not None:
            os.close(bpf_fd)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
