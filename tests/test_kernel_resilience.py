"""The sandboxed kernel survives timeouts and is restarted when dead or stuck."""

from __future__ import annotations

import asyncio
import shutil
import signal
import tempfile
import time
import unittest

from sovereign.kernel import KernelSession, SandboxProfile, get_kernel, run_coroutine, shutdown_kernel


def _has_bwrap() -> bool:
    return shutil.which("bwrap") is not None


@unittest.skipUnless(_has_bwrap(), "bubblewrap is not installed")
class KernelResilienceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.session = KernelSession(
            SandboxProfile(workspace=self._tmp.name, use_bubblewrap=True, use_seccomp=False),
            startup_timeout=30,
        )
        await self.session.start()
        self.session.interrupt_settle = 1.0

    async def asyncTearDown(self):
        await self.session.close()
        self._tmp.cleanup()

    async def test_interrupt_mode_is_message(self):
        self.assertEqual(self.session.manager.kernel_spec.interrupt_mode, "message")

    async def test_kernel_survives_a_sleeping_cell_timeout(self):
        await self.session.execute("keep = 41", timeout=15)
        with self.assertRaises(TimeoutError):
            await self.session.execute("import time; time.sleep(60)", timeout=2)
        result = await self.session.execute("print(keep + 1)", timeout=15)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.stdout.strip(), "42")  # same kernel: state kept
        self.assertEqual(self.session.restarts, 0)

    async def test_kernel_survives_a_busy_loop_timeout(self):
        await self.session.execute("keep = 7", timeout=15)
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            await self.session.execute("while True:\n    pass", timeout=2)
        result = await self.session.execute("print(keep)", timeout=15)
        self.assertEqual(result.stdout.strip(), "7")
        self.assertEqual(self.session.restarts, 0)
        self.assertLess(time.monotonic() - started, 20)

    async def test_dead_kernel_is_restarted_on_next_execute(self):
        await self.session.execute("x = 1", timeout=15)
        await self.session.manager.signal_kernel(signal.SIGKILL)
        for _ in range(50):
            if not await self.session.is_alive():
                break
            await asyncio.sleep(0.1)
        self.assertFalse(await self.session.is_alive())
        with self.assertWarns(RuntimeWarning):
            result = await self.session.execute("print('back')", timeout=15)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.stdout.strip(), "back")
        self.assertEqual(self.session.restarts, 1)
        lost = await self.session.execute("x", timeout=15)
        self.assertEqual(lost.status, "error")  # state is lost on restart, as documented

    async def test_kernel_that_ignores_interrupts_is_restarted(self):
        code = (
            "import signal, time\n"
            "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
            "time.sleep(120)"
        )
        with self.assertWarns(RuntimeWarning):
            with self.assertRaises(TimeoutError):
                await self.session.execute(code, timeout=2)
        self.assertEqual(self.session.restarts, 1)
        result = await self.session.execute("print('fresh')", timeout=15)
        self.assertEqual(result.stdout.strip(), "fresh")

    async def test_closed_session_does_not_resurrect(self):
        await self.session.close()
        with self.assertRaises(RuntimeError):
            await self.session.execute("1", timeout=5)


@unittest.skipUnless(_has_bwrap(), "bubblewrap is not installed")
class SyncFacadeTests(unittest.TestCase):
    def tearDown(self):
        shutdown_kernel()

    def test_get_kernel_survives_a_timeout_and_a_closed_session(self):
        kernel = get_kernel()
        first = kernel.execute_code("print('one')", timeout=15)
        self.assertTrue(first["success"])
        with self.assertRaises(TimeoutError):
            kernel.execute_code("import time; time.sleep(60)", timeout=2)
        again = get_kernel().execute_code("print('two')", timeout=15)
        self.assertTrue(again["success"])
        self.assertEqual(again["stdout"], "two")

        old = kernel.session
        old._started = False  # as if closed behind our back
        self.assertTrue(get_kernel().execute_code("print('three')", timeout=15)["success"])
        self.assertIsNot(get_kernel().session, old)
        run_coroutine(old.close(), timeout=30)


if __name__ == "__main__":
    unittest.main()
