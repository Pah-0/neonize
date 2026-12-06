import asyncio
import os

os.environ.setdefault("SPHINX", "1")

import pytest

from neonize.aioze.client import NewAClient
from neonize.client import NewClient
from neonize.proto.Neonize_pb2 import JID, SendMessageReturnFunction


def _jid(user: str) -> JID:
    return JID(User=user, RawAgent=0, Device=0, Integrator=0, Server="c.us")


class _FakeBinder:
    """Records PinMessage calls instead of going through the native library."""

    def __init__(self):
        self.calls = []

    def PinMessage(self, *args):
        self.calls.append(args)
        return SendMessageReturnFunction().SerializeToString()


class _FakeAsyncBinder:
    def __init__(self):
        self.calls = []

    async def PinMessage(self, *args):
        self.calls.append(args)
        return SendMessageReturnFunction().SerializeToString()


def _sync_client() -> NewClient:
    client = object.__new__(NewClient)
    client.uuid = "test-uuid"
    client._NewClient__client = _FakeBinder()
    return client


def _async_client() -> NewAClient:
    client = object.__new__(NewAClient)
    client.uuid = "test-uuid"
    client._NewAClient__client = _FakeAsyncBinder()
    return client


def _last_duration(client, fake_attr: str) -> int:
    return getattr(client, fake_attr).calls[-1][-1]


def test_pin_message_none_pins_forever():
    client = _sync_client()
    client.pin_message(_jid("111"), _jid("222"), "MSGID")
    assert _last_duration(client, "_NewClient__client") == 0


def test_pin_message_explicit_none_and_zero_pin_forever():
    client = _sync_client()
    client.pin_message(_jid("111"), _jid("222"), "MSGID", seconds=None)
    client.pin_message(_jid("111"), _jid("222"), "MSGID", seconds=0)
    assert _last_duration(client, "_NewClient__client") == 0


def test_pin_message_timed_durations_pass_through():
    client = _sync_client()
    client.pin_message(_jid("111"), _jid("222"), "MSGID", seconds=1)
    assert _last_duration(client, "_NewClient__client") == 1
    client.pin_message(_jid("111"), _jid("222"), "MSGID", seconds=604800)
    assert _last_duration(client, "_NewClient__client") == 604800


def test_pin_message_negative_seconds_rejected():
    client = _sync_client()
    with pytest.raises(ValueError, match="seconds must be >= 0"):
        client.pin_message(_jid("111"), _jid("222"), "MSGID", seconds=-5)
    assert client._NewClient__client.calls == []


def test_unpin_message_sends_unpin_sentinel():
    client = _sync_client()
    client.unpin_message(_jid("111"), _jid("222"), "MSGID")
    assert _last_duration(client, "_NewClient__client") == -1


def test_async_pin_message_none_pins_forever():
    client = _async_client()
    asyncio.run(client.pin_message(_jid("111"), _jid("222"), "MSGID"))
    assert _last_duration(client, "_NewAClient__client") == 0


def test_async_unpin_message_and_negative_rejected():
    client = _async_client()
    asyncio.run(client.unpin_message(_jid("111"), _jid("222"), "MSGID"))
    assert _last_duration(client, "_NewAClient__client") == -1
    with pytest.raises(ValueError, match="seconds must be >= 0"):
        asyncio.run(client.pin_message(_jid("111"), _jid("222"), "MSGID", seconds=-1))
