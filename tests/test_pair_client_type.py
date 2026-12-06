import asyncio
import os

os.environ.setdefault("SPHINX", "1")

import pytest

from neonize.aioze.client import NewAClient
from neonize.client import NewClient
from neonize.proto.Neonize_pb2 import PairPhoneParams, PairPhoneReturnFunction
from neonize.proto.waCompanionReg.WAWebProtobufsCompanionReg_pb2 import DeviceProps
from neonize.utils.enum import ClientType

ENV_VAR = "NEONIZE_EXPERIMENTAL_ANDROID_CLIENT"


@pytest.fixture(autouse=True)
def _android_env(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)


class _FakeBinder:
    """Records PairPhone payloads instead of going through the native library."""

    def __init__(self):
        self.payloads = []

    def PairPhone(self, uuid, payload, size):
        self.payloads.append(payload)
        return PairPhoneReturnFunction(Code="123456").SerializeToString()


class _FakeAsyncBinder:
    def __init__(self):
        self.payloads = []

    async def PairPhone(self, uuid, payload, size):
        self.payloads.append(payload)
        return PairPhoneReturnFunction(Code="123456").SerializeToString()


def _sync_client(props=None) -> NewClient:
    client = object.__new__(NewClient)
    client.uuid = b"test-uuid"
    client.device_props = props
    client._NewClient__client = _FakeBinder()
    return client


def _async_client(props=None) -> NewAClient:
    client = object.__new__(NewAClient)
    client.uuid = b"test-uuid"
    client.device_props = props
    client._NewAClient__client = _FakeAsyncBinder()
    return client


def _params(payload: bytes) -> PairPhoneParams:
    params = PairPhoneParams()
    params.ParseFromString(payload)
    return params


_ANDROID_PROPS = DeviceProps(os="13", platformType=DeviceProps.ANDROID_PHONE)


def test_from_platform_mapping():
    assert ClientType.from_platform(DeviceProps.ANDROID_PHONE) is ClientType.ANDROID
    assert ClientType.from_platform(DeviceProps.FIREFOX) is ClientType.FIREFOX
    assert ClientType.from_platform(DeviceProps.EDGE) is ClientType.EDGE
    assert ClientType.from_platform(DeviceProps.CHROME) is ClientType.CHROME
    assert ClientType.from_platform(DeviceProps.UWP) is ClientType.UWP
    assert ClientType.from_platform(None) is ClientType.FIREFOX
    assert ClientType.from_platform(0) is ClientType.FIREFOX
    assert ClientType.from_platform(999) is ClientType.FIREFOX


def test_pair_phone_android_props_gated_without_env(monkeypatch):
    client = _sync_client(_ANDROID_PROPS)
    client.PairPhone("1234567890", True)
    params = _params(client._NewClient__client.payloads[-1])
    assert params.clientType == ClientType.FIREFOX.value


def test_pair_phone_android_props_selects_android_client_with_env(monkeypatch):
    monkeypatch.setenv(ENV_VAR, "1")
    client = _sync_client(_ANDROID_PROPS)
    code = client.PairPhone("1234567890", True)
    assert code == "123456"
    params = _params(client._NewClient__client.payloads[-1])
    assert params.clientType == ClientType.ANDROID.value
    assert params.clientDisplayName.startswith("Android")


def test_pair_phone_explicit_android_gated_without_env():
    client = _sync_client()
    client.PairPhone("1234567890", True, client_type=ClientType.ANDROID)
    params = _params(client._NewClient__client.payloads[-1])
    assert params.clientType == ClientType.FIREFOX.value


def test_pair_phone_explicit_android_with_env(monkeypatch):
    monkeypatch.setenv(ENV_VAR, "1")
    client = _sync_client()
    client.PairPhone("1234567890", True, client_type=ClientType.ANDROID)
    params = _params(client._NewClient__client.payloads[-1])
    assert params.clientType == ClientType.ANDROID.value


def test_pair_phone_env_defaults_to_android_without_props(monkeypatch):
    monkeypatch.setenv(ENV_VAR, "1")
    client = _sync_client()
    client.PairPhone("1234567890", True)
    params = _params(client._NewClient__client.payloads[-1])
    assert params.clientType == ClientType.ANDROID.value


def test_pair_phone_env_explicit_firefox_wins(monkeypatch):
    monkeypatch.setenv(ENV_VAR, "1")
    client = _sync_client()
    client.PairPhone("1234567890", True, client_type=ClientType.FIREFOX)
    params = _params(client._NewClient__client.payloads[-1])
    assert params.clientType == ClientType.FIREFOX.value


def test_pair_phone_firefox_props_selects_firefox_client():
    client = _sync_client(DeviceProps(os="X", platformType=DeviceProps.FIREFOX))
    client.PairPhone("1234567890", True)
    params = _params(client._NewClient__client.payloads[-1])
    assert params.clientType == ClientType.FIREFOX.value


def test_pair_phone_no_props_defaults_to_firefox():
    client = _sync_client()
    client.PairPhone("1234567890", True)
    params = _params(client._NewClient__client.payloads[-1])
    assert params.clientType == ClientType.FIREFOX.value


def test_prepare_pair_phone_payload_android_props_with_env(monkeypatch):
    monkeypatch.setenv(ENV_VAR, "1")
    client = _sync_client(_ANDROID_PROPS)
    params = _params(client.prepare_pair_phone_payload("1234567890", True))
    assert params.clientType == ClientType.ANDROID.value
    assert params.clientDisplayName.startswith("Android")


def test_prepare_pair_phone_payload_android_props_gated_without_env():
    client = _sync_client(_ANDROID_PROPS)
    params = _params(client.prepare_pair_phone_payload("1234567890", True))
    assert params.clientType == ClientType.FIREFOX.value


def test_async_pair_phone_android_props_selects_android_client_with_env(monkeypatch):
    monkeypatch.setenv(ENV_VAR, "1")
    client = _async_client(_ANDROID_PROPS)
    code = asyncio.run(client.PairPhone("1234567890", True))
    assert code == "123456"
    params = _params(client._NewAClient__client.payloads[-1])
    assert params.clientType == ClientType.ANDROID.value


def test_async_pair_phone_android_props_gated_without_env():
    client = _async_client(_ANDROID_PROPS)
    asyncio.run(client.PairPhone("1234567890", True))
    params = _params(client._NewAClient__client.payloads[-1])
    assert params.clientType == ClientType.FIREFOX.value
