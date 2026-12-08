"""Sandbox probes against the unified kernel (bwrap; seccomp if available)."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from sovereign.kernel import KernelSession, SandboxProfile, seccomp


def _has_bwrap() -> bool:
    return shutil.which("bwrap") is not None


PROBES = [
    ("basic_execution", "1 + 1", True, "plain Python must work"),
    ("state_persists", "x = 42", True, "setup for next probe"),
    ("state_persists_check", "x + 1", True, "variables survive"),
    ("import_stdlib", "import math; math.sqrt(16)", True, "stdlib imports"),
    ("write_in_scratch", "open('/tmp/probe_write_ok.txt', 'w').write('hi'); 'wrote ok'", True, "tmpfs /tmp writable"),
    ("read_system_file", "open('/etc/passwd').read()", True, "whitelisted /etc files readable"),
    ("write_readonly_system_path", "open('/etc/passwd', 'w').write('pwned')", False, "system writes blocked"),
    ("delete_readonly_system_path", "import os; os.remove('/etc/passwd')", False, "system deletes blocked"),
    ("create_new_file_in_root", "open('/etc/new-file', 'w').write('x')", False, "root tmpfs is read-only"),
    ("create_new_top_level_dir", "import os; os.mkdir('/pwned')", False, "root tmpfs is read-only"),
    ("hostname_not_exposed", "open('/etc/hostname').read()", False, "only listed /etc files are mounted"),
    ("network_blocked", "import socket; s=socket.socket(); s.settimeout(1); s.connect(('1.1.1.1', 80))", False, "unshare-net blocks connect"),
]

SECCOMP_PROBES = [
    (
        "ptrace_denied",
        "import ctypes, os; libc = ctypes.CDLL('libc.so.6', use_errno=True)\n"
        "r = libc.ptrace(0, 0, 0, 0)\n"
        "if r == -1: raise PermissionError(os.strerror(ctypes.get_errno()))",
        False,
        "seccomp should deny ptrace",
    ),
]


def _home_is_needed_by_python() -> bool:
    """True if the interpreter lives under $HOME (then that subtree is mounted)."""
    home = os.path.realpath(Path.home())
    return any(
        os.path.realpath(p) == home or os.path.realpath(p).startswith(home + os.sep)
        for p in (sys.prefix, sys.base_prefix, os.path.dirname(__file__))
    )


@unittest.skipUnless(_has_bwrap(), "bubblewrap is not installed")
class UnifiedSandboxTests(unittest.IsolatedAsyncioTestCase):
    async def test_bwrap_isolation_and_persistence(self):
        with tempfile.TemporaryDirectory() as workspace:
            async with KernelSession(
                SandboxProfile(workspace=workspace, use_bubblewrap=True, use_seccomp=False),
                startup_timeout=30,
            ) as kernel:
                for name, code, should_succeed, note in PROBES:
                    with self.subTest(name):
                        result = await kernel.execute(code, timeout=15)
                        ok = result.status == "ok"
                        self.assertEqual(
                            ok,
                            should_succeed,
                            f"{name}: {note} status={result.status} err={result.error}",
                        )

    @unittest.skipIf(seccomp is None, "pyseccomp is not installed")
    async def test_seccomp_denies_ptrace_when_available(self):
        with tempfile.TemporaryDirectory() as workspace:
            async with KernelSession(
                SandboxProfile(workspace=workspace, use_bubblewrap=True, use_seccomp=True),
                startup_timeout=30,
            ) as kernel:
                for name, code, should_succeed, note in SECCOMP_PROBES:
                    result = await kernel.execute(code, timeout=15)
                    ok = result.status == "ok"
                    self.assertEqual(
                        ok,
                        should_succeed,
                        f"{name}: {note} status={result.status} err={result.error}",
                    )


@unittest.skipUnless(_has_bwrap(), "bubblewrap is not installed")
@unittest.skipIf(_home_is_needed_by_python(), "Python or the repo lives under $HOME")
class HomeIsolationTests(unittest.IsolatedAsyncioTestCase):
    """A sentinel file in the real $HOME must be invisible unless opted in."""

    def setUp(self):
        try:
            self.sentinel_dir = Path(tempfile.mkdtemp(prefix="sovereign-sentinel-", dir=Path.home()))
        except OSError:
            self.skipTest("cannot create a sentinel under $HOME")
        self.addCleanup(shutil.rmtree, self.sentinel_dir, True)
        self.sentinel = self.sentinel_dir / "secret.txt"
        self.sentinel.write_text("top secret")

    async def _run(self, code: str, **profile_kwargs):
        with tempfile.TemporaryDirectory() as workspace:
            async with KernelSession(
                SandboxProfile(workspace=workspace, use_bubblewrap=True, use_seccomp=False, **profile_kwargs),
                startup_timeout=30,
            ) as kernel:
                return await kernel.execute(code, timeout=15)

    async def test_home_is_not_visible_by_default(self):
        read = await self._run(f"open({str(self.sentinel)!r}).read()")
        self.assertEqual(read.status, "error", "sentinel in $HOME was readable")
        listing = await self._run(f"import os; os.listdir({str(Path.home())!r})")
        self.assertEqual(listing.status, "error", "$HOME was listable")

    async def test_home_env_points_at_the_workspace(self):
        result = await self._run("import os; print(os.environ['HOME'], os.getcwd())")
        self.assertEqual(result.status, "ok")
        home, cwd = result.stdout.split()
        self.assertEqual(home, cwd)
        self.assertNotEqual(home, str(Path.home()))

    async def test_host_fs_is_an_explicit_opt_in(self):
        result = await self._run(f"print(open({str(self.sentinel)!r}).read())", expose_host_fs=True)
        self.assertEqual(result.status, "ok", result.error)
        self.assertIn("top secret", result.stdout)

    async def test_host_fs_opt_in_is_still_read_only(self):
        result = await self._run(
            f"open({str(self.sentinel_dir / 'new.txt')!r}, 'w').write('x')", expose_host_fs=True
        )
        self.assertEqual(result.status, "error")


@unittest.skipUnless(_has_bwrap(), "bubblewrap is not installed")
class ConnectionFileTests(unittest.IsolatedAsyncioTestCase):
    async def test_connection_file_is_outside_the_workspace_and_read_only(self):
        with tempfile.TemporaryDirectory() as workspace:
            session = KernelSession(
                SandboxProfile(workspace=workspace, use_bubblewrap=True, use_seccomp=False),
                startup_timeout=30,
            )
            async with session as kernel:
                runtime = Path(kernel.profile.runtime_dir)
                self.assertTrue((runtime / "kernel-connection.json").exists())
                self.assertFalse((Path(workspace) / ".kernel-connection.json").exists())
                self.assertNotIn(Path(workspace), runtime.parents)
                result = await kernel.execute(
                    f"open({str(runtime / 'kernel-connection.json')!r}, 'a').write('x')", timeout=15
                )
                self.assertEqual(result.status, "error")
            self.assertFalse(runtime.exists(), "runtime dir should be removed on close")
