"""Exercise Windows file locks with independent spawned processes."""

import multiprocessing
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import reserve_segments as runner


DAY = "2026-11-05"
WAIT_SECONDS = 15


def _mark_account(config, account, start, ready):
    ready.set()
    if not start.wait(WAIT_SECONDS):
        raise RuntimeError("The parent did not release the start gate")
    runner.mark_scheduled_run(config, DAY, account, "started")
    runner.mark_scheduled_run(config, DAY, account, "finished")


def _contend_for_winner(config, report):
    import msvcrt

    original_locking = msvcrt.locking
    probed = False

    def observe_lock(fd, mode, length):
        nonlocal probed
        if mode == msvcrt.LK_LOCK and not probed:
            probed = True
            # Sample the real OS lock while the parent still owns it.
            try:
                original_locking(fd, msvcrt.LK_NBLCK, length)
            except OSError:
                report.send("contended")
            else:
                original_locking(fd, msvcrt.LK_UNLCK, length)
                report.send("unexpectedly free")
        return original_locking(fd, mode, length)

    with report, mock.patch.object(msvcrt, "locking", side_effect=observe_lock):
        with runner.scheduled_account_guard(config, DAY, "second") as (claimed, _):
            report.send(claimed)


def _claim_winner(config):
    with runner.scheduled_account_guard(config, DAY, "separate") as (claimed, mark):
        if claimed:
            raise AssertionError("Different configs shared a winner")
        mark()


@unittest.skipUnless(sys.platform == "win32", "requires the Windows msvcrt file lock")
class ScheduledContentionTests(unittest.TestCase):
    """Check both serialization and isolation under controlled contention."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.context = multiprocessing.get_context("spawn")

    def start_process(self, target, *args):
        process = self.context.Process(target=target, args=args)
        process.start()
        self.addCleanup(self.clean_process, process)
        return process

    @staticmethod
    def clean_process(process):
        if process.is_alive():
            process.kill()
        process.join(WAIT_SECONDS)
        process.close()

    def assert_finished(self, process):
        process.join(WAIT_SECONDS)
        self.assertEqual(process.exitcode, 0, "child hung or exited with an error")

    def test_concurrent_state_writers_preserve_every_account(self):
        config = self.root / "config.json"
        start = self.context.Event()
        accounts = range(1, 7)
        ready = [self.context.Event() for _ in accounts]
        workers = [
            self.start_process(_mark_account, config, account, start, signal)
            for account, signal in zip(accounts, ready)
        ]
        for signal in ready:
            self.assertTrue(signal.wait(WAIT_SECONDS), "child did not reach the start gate")
        start.set()
        for process in workers:
            self.assert_finished(process)
        state = runner.scheduled_run_state(config, DAY)
        self.assertEqual(state["started"], list(accounts))
        self.assertEqual(state["finished"], list(accounts))
        self.assertEqual(state["pids"], {
            account: process.pid for account, process in zip(accounts, workers)
        })

    def test_competing_winner_waits_but_another_config_can_progress(self):
        config = self.root / "config.json"
        separate = self.root / "separate"
        separate.mkdir()
        receiver, sender = self.context.Pipe(duplex=False)

        with receiver, sender:
            with runner.scheduled_account_guard(config, DAY, "first") as (claimed, mark):
                self.assertFalse(claimed)
                competitor = self.start_process(_contend_for_winner, config, sender)
                self.assertTrue(receiver.poll(WAIT_SECONDS), "child did not probe the lock")
                self.assertEqual(receiver.recv(), "contended")

                other = self.start_process(_claim_winner, separate / config.name)
                self.assert_finished(other)
                mark()

            self.assertTrue(receiver.poll(WAIT_SECONDS), "child did not acquire the released lock")
            self.assertIs(receiver.recv(), True)
        self.assert_finished(competitor)
