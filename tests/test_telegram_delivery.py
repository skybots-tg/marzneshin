"""An alarm that speaks once per outage must know whether it was heard."""

from __future__ import annotations

import asyncio
import logging

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError

from app.notification import telegram as t


@pytest.fixture
def bot(monkeypatch):
    class Bot:
        def __init__(self):
            self.script: dict[int, list] = {}
            self.got: list[int] = []

        async def send_message(self, chat, text, parse_mode=None):
            step = self.script.get(chat, [])
            error = step.pop(0) if step else None
            if error:
                raise error
            self.got.append(chat)

    fake = Bot()

    async def instance():
        return fake

    async def no_wait(_):
        return None

    monkeypatch.setattr(t.BotManager, "get_instance", instance)
    monkeypatch.setattr(t.asyncio, "sleep", no_wait)
    monkeypatch.setattr(t, "TELEGRAM_ADMIN_ID", [])
    monkeypatch.setattr(t, "TELEGRAM_LOGGER_CHANNEL_ID", -100)
    return fake


def reset():
    return TelegramNetworkError(method=None, message="Connection reset by peer")


def test_a_reset_connection_is_tried_again(bot):
    bot.script[-100] = [reset()]
    assert asyncio.run(t.send_message("x")) is True
    assert bot.got == [-100]


def test_a_dead_network_is_reported_to_the_caller(bot):
    bot.script[-100] = [reset() for _ in range(5)]
    assert asyncio.run(t.send_message("x")) is False
    assert bot.got == []


def test_one_of_two_is_enough(bot, monkeypatch):
    """Otherwise an admin who blocked the bot turns every alarm into a loop."""
    monkeypatch.setattr(t, "TELEGRAM_ADMIN_ID", [7])
    bot.script[7] = [TelegramBadRequest(method=None, message="chat not found")]
    assert asyncio.run(t.send_message("x")) is True
    assert bot.got == [-100]


def test_what_was_sent_is_in_the_log(bot, caplog):
    with caplog.at_level(logging.INFO, logger=t.logger.name):
        asyncio.run(t.send_message("🚨 <b>#NodeUnhealthy</b>\nподробности"))
    assert "telegram: 🚨 <b>#NodeUnhealthy</b>" in caplog.text
    assert "подробности" not in caplog.text
