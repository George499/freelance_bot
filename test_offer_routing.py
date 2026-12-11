import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetMe, GetUpdates

from app import __main__ as service, auto_offer, parser, quota


class QuotaTests(unittest.TestCase):
    def test_midnight_moscow_refill_does_not_reset_balance_a_day_early(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(quota, "QUOTA_FILE", str(Path(directory) / "quota.json")), \
                patch.object(quota, "datetime", wraps=datetime) as clock:
            now = datetime(2026, 12, 11, 20, 59, tzinfo=timezone.utc)
            clock.now.side_effect = lambda tz=None: now.astimezone(tz) if tz else now.replace(tzinfo=None)
            quota.sync_from_api(30, 18, 1797022800)  # 12 декабря, 00:00 МСК
            state = quota.get_quota()
            self.assertEqual(state["next_refill_date"], "2026-12-12")
            self.assertEqual(state["responses_used"], 12)
            self.assertEqual(quota.get_days_until_refill(), 1)
            now += timedelta(minutes=1)
            self.assertEqual(quota.get_quota()["responses_used"], 0)


class PollingRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_network_failure_starts_kwork_once_and_preserves_commands(self):
        config = SimpleNamespace(tg_admin=1, anthropic_api_key="test")
        scheduler = Mock()
        bot = AsyncMock()
        bot.me.side_effect = [TelegramNetworkError(method=GetMe(), message="offline"),
                              SimpleNamespace(username="test")]

        async def offline(delay):
            scheduler.start.assert_called_once()
            self.assertEqual(scheduler.add_job.call_args.args[0], parser.get_kwork_projects)
            self.assertFalse(config.telegram_ready)

        with patch.object(service, "database_connection", new_callable=AsyncMock), \
                patch.object(service.asyncio, "sleep", side_effect=offline):
            await service.on_startup(bot, "", scheduler, config)

        scheduler.start.assert_called_once()
        self.assertEqual(scheduler.add_job.call_count, 2)
        bot.delete_webhook.assert_awaited_once_with(drop_pending_updates=False)
        self.assertFalse(config.telegram_ready)
        middleware = service.RetryRequestMiddleware(config, max_retries=1)
        updates = GetUpdates()
        request = AsyncMock(side_effect=[[object()], [], TelegramNetworkError(method=updates, message="offline")])
        await middleware(request, bot, updates)
        self.assertFalse(config.telegram_ready)
        await middleware(request, bot, updates)
        self.assertTrue(config.telegram_ready)
        with self.assertRaises(TelegramNetworkError):
            await middleware(request, bot, updates)
        self.assertFalse(config.telegram_ready)


class OfferRoutingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        directory = contexts.enter_context(tempfile.TemporaryDirectory())
        contexts.enter_context(patch.object(auto_offer, "STATE_FILE", Path(directory) / "auto_offer.json"))
        auto_offer.set_auto(True)
        contexts.enter_context(patch.object(parser, "is_bot_paused", return_value=False))
        contexts.enter_context(patch.object(parser, "is_farm_mode_active", return_value=False))
        self.generate = contexts.enter_context(patch.object(parser, "generate_offer_claude", new_callable=AsyncMock))
        self.generate.return_value = {"text": "Тестовый отклик", "days": 3}
        self.send = contexts.enter_context(patch.object(parser, "send_offer", new_callable=AsyncMock))
        self.send.return_value = (True, "")
        self.lookup = contexts.enter_context(patch.object(parser.Project, "objects"))
        self.cards = {}
        self.kwork = SimpleNamespace(api_request=AsyncMock(side_effect=self.read_card))
        self.bot = SimpleNamespace(send_message=AsyncMock())
        self.config = SimpleNamespace(anthropic_api_key="test", tg_group=1, tg_topic_id=2, telegram_ready=True)
        self.quota = parser.quota_status(22, 0, 4)  # 8 коннектов, 2 отправки за день.

    def add(self, number, title="Telegram-бот для записи клиентов", price=20000, offers=15):
        candidate = {
            "id": str(number), "db_id": number, "title": title, "desc": title,
            "price": price, "budget_str": f"{price} ₽", "score": 9, "offers": offers,
        }
        project = SimpleNamespace(title=title, description=title, url=f"https://kwork.ru/projects/{number}")
        self.cards[str(number)] = {
            "id": number, "title": title, "description": title, "price": price, "offers": offers,
            "date_confirm": int(datetime.now().timestamp()), "time_left": 86400,
            "status": "active", "has_offer": False, "user_projects_count": 1,
        }
        auto_offer.enqueue(candidate)
        return candidate, project

    def read_card(self, *, id, **kwargs):
        return {"success": True, "response": dict(self.cards[id])}

    async def attempt(self, candidate, project):
        return await parser._try_candidate(
            self.bot, self.config, self.kwork, "test", candidate, project, self.quota, "profile",
        )

    async def run_queue(self, projects, attempted=None):
        first = self.lookup.return_value.where.return_value.first = AsyncMock(side_effect=projects)
        await parser._process_offer_queue(self.bot, self.config, self.kwork, "test", self.quota, attempted or set())
        self.assertEqual(first.await_count, len(projects))

    async def test_two_fresh_profiles_beat_hour_old_candidate_and_share_the_daily_budget(self):
        self.add(1, title="Написать скрипт Python для Excel", price=150000)
        state = auto_offer.get_state()
        state["queue"][0]["added_at"] = (datetime.now() - timedelta(hours=2)).isoformat()
        auto_offer._save(state)
        _, bot_project = self.add(2, price=8000)
        _, api_project = self.add(3, title="Интеграция сайта и CRM через API", price=50000)

        await self.run_queue([api_project, bot_project])

        self.assertEqual([call.kwargs["project_id"] for call in self.send.await_args_list], ["3", "2"])
        state = auto_offer.get_state()
        self.assertEqual([entry["id"] for entry in state["queue"]], ["1"])
        self.assertEqual([(entry["lane"], entry["offers_before_send"]) for entry in state["log"]],
                         [("profile", 15), ("profile", 15)])
        self.assertEqual((state["sent_today"], state["small_today"], self.quota["remaining"]), (2, 0, 6))
        await self.run_queue([])

    async def test_19_to_20_during_generation_defers_expensive_profile(self):
        candidate, project = self.add(4, price=120000, offers=19)

        def finish_draft(**kwargs):
            self.cards["4"]["offers"] = 20
            return {"text": "Текст", "days": 3}

        self.generate.side_effect = finish_draft

        self.assertFalse(await self.attempt(candidate, project))

        self.generate.assert_awaited_once()
        self.send.assert_not_awaited()
        self.assertEqual(auto_offer.get_state()["queue"][0]["offers"], 20)
        self.assertEqual(auto_offer.ready_candidates(5, set()), [])
        self.assertEqual(self.quota["remaining"], 8)

    async def test_timeout_keeps_candidate_for_next_pass_without_an_hour_delay(self):
        candidate, project = self.add(5)
        self.kwork.api_request.side_effect = TimeoutError("card unavailable")
        self.assertFalse(await self.attempt(candidate, project))
        self.generate.assert_not_awaited()
        await self.run_queue([], attempted={"5"})

        self.kwork.api_request.side_effect = self.read_card
        await self.run_queue([project])

        self.send.assert_awaited_once()
        self.assertEqual(auto_offer.get_state()["queue"], [])

    async def test_pending_telegram_startup_preserves_profile_for_recheck(self):
        candidate, project = self.add(7)
        self.config.telegram_ready = False
        self.assertFalse(await self.attempt(candidate, project))
        self.generate.assert_not_awaited()
        self.send.assert_not_awaited()
        self.assertEqual(auto_offer.queue_size(), 1)

        self.config.telegram_ready = True
        await self.run_queue([project])
        self.send.assert_awaited_once()
        self.assertEqual(auto_offer.queue_size(), 0)

    async def test_disconnect_during_last_card_check_keeps_candidate(self):
        candidate, project = self.add(8)

        def read_card(**kwargs):
            if self.kwork.api_request.await_count == 2:
                self.config.telegram_ready = False
            return self.read_card(**kwargs)

        self.kwork.api_request.side_effect = read_card
        self.assertFalse(await self.attempt(candidate, project))
        self.send.assert_not_awaited()
        self.assertEqual(auto_offer.queue_size(), 1)

    async def test_no_quota_and_already_submitted_candidate_spend_nothing(self):
        candidate, project = self.add(6)
        self.quota["remaining"] = 0
        self.assertFalse(await self.attempt(candidate, project))
        self.kwork.api_request.assert_not_awaited()
        self.assertEqual(len(auto_offer.get_state()["queue"]), 1)

        self.quota["remaining"] = 8
        self.cards["6"]["has_offer"] = True
        self.assertFalse(await self.attempt(candidate, project))
        self.generate.assert_not_awaited()
        self.send.assert_not_awaited()
        self.assertEqual(auto_offer.get_state()["queue"], [])
