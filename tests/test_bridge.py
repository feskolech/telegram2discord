import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from app import config
from app.bridge import (
    DISCORD_CONTENT_LIMIT,
    Bridge,
    NO_MENTIONS,
    normalize_username,
    split_text,
)


def test_split_text_respects_limit():
    text = ("word " * 1000).strip()
    chunks = split_text(text, DISCORD_CONTENT_LIMIT)
    assert len(chunks) > 1
    assert all(len(c) <= DISCORD_CONTENT_LIMIT for c in chunks)
    assert " ".join(chunks).split() == text.split()


def test_split_text_hard_cut():
    chunks = split_text("x" * 4500, 2000)
    assert [len(c) for c in chunks] == [2000, 2000, 500]


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("@test_chan", "test_chan"),
        ("https://t.me/test_chan", "test_chan"),
        ("t.me/test_chan/", "test_chan"),
        ("bad](https://evil.example)", None),
        ("a b", None),
        ("", None),
    ],
)
def test_normalize_username(raw, expected):
    assert normalize_username(raw) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [("0x5865F2", 0x5865F2), ("#5865F2", 0x5865F2), ("5865F2", 0x5865F2),
     ("0xZZ", 1), ("0x1000000", 1), (None, 1)],
)
def test_parse_color(raw, expected):
    assert config._parse_color(raw, 1) == expected


def _make_bridge(use_embeds: bool):
    channel = MagicMock(spec=discord.TextChannel)
    channel.send = AsyncMock()
    dc = MagicMock()
    dc.wait_until_ready = AsyncMock()
    dc.get_channel.return_value = channel
    bridge = Bridge(MagicMock(), dc, {-100: 42}, [0], {}, use_embeds, 0x123456)
    return bridge, channel


def _msg(text):
    chat = SimpleNamespace(id=-100, username=None)
    return SimpleNamespace(chat=chat, media_group_id=None, text=text, caption=None, photo=None)


def test_everyone_is_not_pinged_and_long_text_split():
    bridge, channel = _make_bridge(use_embeds=False)
    asyncio.run(bridge.handle_channel_post(_msg("@everyone " + "a" * 3000)))
    assert channel.send.await_count == 2
    for call in channel.send.await_args_list:
        assert call.kwargs["allowed_mentions"] is NO_MENTIONS
        assert len(call.kwargs["content"]) <= DISCORD_CONTENT_LIMIT


def test_unmapped_chat_is_ignored():
    bridge, channel = _make_bridge(use_embeds=True)
    msg = _msg("hi")
    msg.chat.id = -999
    asyncio.run(bridge.handle_channel_post(msg))
    channel.send.assert_not_awaited()


def test_permanent_error_not_retried():
    bridge, channel = _make_bridge(use_embeds=True)
    resp = SimpleNamespace(status=403, reason="Forbidden")
    channel.send.side_effect = discord.Forbidden(resp, "Missing Access")
    bridge.retry_delays = [0, 0, 0]
    asyncio.run(bridge.handle_channel_post(_msg("hi")))
    assert channel.send.await_count == 1
