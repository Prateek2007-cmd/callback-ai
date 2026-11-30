"""Listener registration tests. No network, account, or wall-clock delays."""
import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from baresip import UserAgent
from sip_bot import REGISTRATION_SECONDS, SipBot


class RegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_waits_for_startup_and_for_registrar_confirmation(self):
        bot = SipBot(Mock(), None)
        conn = Mock()
        conn._ua = Mock(spec=UserAgent)
        sent = asyncio.Event()
        confirmed = asyncio.Event()

        async def register(*, timeout):
            sent.set()
            await confirmed.wait()

        conn._ua.register.side_effect = register
        # Keep a real yield while advancing the renewal timer by hand.
        yield_to_task = asyncio.sleep
        with patch("sip_bot.asyncio.sleep", new_callable=AsyncMock) as sleep, \
             patch("sip_bot.logger") as log:
            sleep.side_effect = [None, asyncio.CancelledError()]
            task = asyncio.create_task(bot._renew_registration(conn))
            await yield_to_task(0)
            sleep.assert_not_awaited()
            conn._ua.register.assert_not_awaited()
            bot._registered.set()
            await asyncio.wait_for(sent.wait(), 1)
            log.info.assert_not_called()
            confirmed.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            conn._ua.register.assert_awaited_once_with(timeout=10)
            log.info.assert_called_once_with("Linphone re-registration confirmed by registrar")
            self.assertEqual(sleep.await_args_list, [call(180), call(180)])
            self.assertLess(180 + 10, REGISTRATION_SECONDS)

    async def test_retries_each_failure_then_resumes_normal_schedule(self):
        bot = SipBot(Mock(), None)
        bot._registered.set()
        conn = Mock()
        conn._ua = Mock(spec=UserAgent)
        conn._ua.register.side_effect = [TimeoutError("no response"),
                                         OSError("unreachable"), None, None]
        with patch("sip_bot.asyncio.sleep", new_callable=AsyncMock) as sleep, \
             patch("sip_bot.logger") as log:
            sleep.side_effect = [None] * 4 + [asyncio.CancelledError()]
            with self.assertRaises(asyncio.CancelledError):
                await bot._renew_registration(conn)
            self.assertEqual(sleep.await_args_list,
                             [call(180), call(30), call(30), call(180), call(180)])
            self.assertEqual(log.warning.call_args_list, [
                call("Linphone re-registration failed (no response); retrying in 30s"),
                call("Linphone re-registration failed (unreachable); retrying in 30s"),
            ])
            self.assertEqual(log.info.call_count, 2)

    async def test_run_owns_one_renewal_task_only_in_listen_mode(self):
        for target in (None, "outbound"):
            with self.subTest(target=target), patch("sip_bot.WorkerRunner") as runner:
                bot = SipBot(Mock(), target)
                bot._warmup = AsyncMock(return_value=True)
                bot._build_connection = Mock()
                bot._build_pipeline = Mock()
                bot._run_dial = AsyncMock()
                stopped = asyncio.Event()

                async def renew(connection):
                    try:
                        await asyncio.Event().wait()
                    finally:
                        stopped.set()

                bot._renew_registration = AsyncMock(side_effect=renew)
                runner.return_value.add_workers = AsyncMock()
                async def finish():
                    await asyncio.sleep(0)  # Let background tasks start.
                runner.return_value.run = AsyncMock(side_effect=finish)
                await bot.run()
                if target is None:
                    bot._renew_registration.assert_awaited_once_with(bot._build_connection.return_value)
                    self.assertTrue(stopped.is_set())
                else:
                    bot._renew_registration.assert_not_called()
