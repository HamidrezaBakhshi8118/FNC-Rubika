from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from fnc_rubika import Client, SyncClient
from fnc_rubika.auth import default_catalog_path
from fnc_rubika.contracts import ContractRegistry
from fnc_rubika.messages import MessagesService
from fnc_rubika.models import Message, Session
from fnc_rubika.rubika import RubikaCipher, RubikaTransport


TARGET = 1_796_000_000


def message(mid, timestamp, views="12"):
    return {"chat_id": "c0test", "message_id": str(mid), "time": str(timestamp),
            "text": "test", "count_seen": views}


def reader(*pages):
    client = SimpleNamespace(_read=AsyncMock(side_effect=pages))
    return client, MessagesService(client)


def test_history_without_offset_keeps_existing_single_page_and_payload():
    client, messages = reader({"messages": [message(4, TARGET + 1), message(3, TARGET)],
                               "has_continue": True, "new_max_id": 2})
    result = asyncio.run(messages.history("c0test", cursor="10", limit=1))
    assert len(result) == 2  # Preserve the old single-page behaviour, even if server ignores limit.
    client._read.assert_awaited_once_with("messages.history", {
        "chat_id": "c0test", "cursor": "10", "limit": 1,
    })


def test_offset_date_ms_pages_backwards_inclusively_and_deduplicates():
    client, messages = reader(
        {"messages": [message(10, TARGET + 100), message(9, TARGET + 5)],
         "has_continue": True, "new_max_id": 8},
        {"messages": [message(9, TARGET + 5), message(8, TARGET + 1), message(7, TARGET)],
         "has_continue": True, "new_max_id": 6},
        {"messages": [message(7, TARGET), message(6, TARGET - 1), message(5, TARGET - 2)],
         "has_continue": True, "new_max_id": 4},
    )
    result = asyncio.run(messages.load_history("https://web.rubika.ir/#c=c0test",
                                               offset_date=TARGET * 1000, limit=3))
    assert isinstance(result, tuple) and all(isinstance(item, Message) for item in result)
    assert [item.message_id for item in result] == ["7", "6", "5"]
    assert result[0].raw["count_seen"] == "12"
    assert result[0].raw["time"] == str(TARGET)
    calls = [call.args[1] for call in client._read.await_args_list]
    assert [payload["cursor"] for payload in calls] == [None, "8", "6"]
    assert all(payload["chat_id"] == "c0test" and "offset_date" not in payload for payload in calls)


def test_subsecond_offset_and_server_oversized_page_are_filtered_and_sorted():
    _, messages = reader({"messages": [message(8, TARGET - 2), message(10, TARGET + 1),
                                       message(9, TARGET), message(7, TARGET - 3)],
                          "has_continue": False})
    result = asyncio.run(messages.history("c0test", offset_date=TARGET * 1000 + 500, limit=2))
    assert [item.message_id for item in result] == ["9", "8"]


def test_short_page_is_not_treated_as_end_of_history():
    client, messages = reader(
        {"messages": [message(10, TARGET + 2)], "has_continue": True, "new_max_id": 9},
        {"messages": [message(9, TARGET)], "has_continue": True, "new_max_id": 8},
        {"messages": [message(8, TARGET - 1)], "has_continue": False},
    )
    result = asyncio.run(messages.history("c0test", offset_date=TARGET * 1000, limit=3))
    assert [item.message_id for item in result] == ["9", "8"]
    assert client._read.await_count == 3


def test_empty_continuing_page_uses_marker_and_epoch_offset_returns_empty():
    client, messages = reader(
        {"messages": [], "has_continue": True, "new_max_id": 9},
        {"messages": [message(9, TARGET)], "has_continue": False},
    )
    assert asyncio.run(messages.history("c0test", offset_date=0, limit=3)) is None
    assert client._read.await_args_list[1].args[1]["cursor"] == "9"


def test_missing_marker_falls_back_to_exclusive_numeric_id():
    client, messages = reader(
        {"messages": [message(10, TARGET + 1)]},
        {"messages": [message(9, TARGET)]},
    )
    result = asyncio.run(messages.history("c0test", offset_date=TARGET * 1000, limit=1))
    assert result[0].message_id == "9"
    assert client._read.await_args_list[1].args[1]["cursor"] == "9"


def test_date_offset_default_limit_is_25_and_cursor_is_honoured():
    client, messages = reader({"messages": [message(100 - i, TARGET - i) for i in range(30)]})
    result = asyncio.run(messages.history("c0test", cursor="101", offset_date=TARGET * 1000))
    assert len(result) == 25
    assert client._read.await_args.args[1] == {"chat_id": "c0test", "cursor": "101", "limit": 25}


def test_zero_limit_performs_no_request():
    client, messages = reader()
    assert asyncio.run(messages.history("c0test", offset_date=TARGET * 1000, limit=0)) == ()
    client._read.assert_not_awaited()


@pytest.mark.parametrize("offset", [-1, True, 1.5, "1796000000000"])
def test_invalid_offset_is_rejected_before_io(offset):
    client, messages = reader()
    with pytest.raises(ValueError, match="milliseconds"):
        asyncio.run(messages.history("c0test", offset_date=offset, limit=3))
    client._read.assert_not_awaited()


@pytest.mark.parametrize("limit", [-1, True, 1.5, "3"])
def test_invalid_limit_is_rejected_before_io(limit):
    client, messages = reader()
    with pytest.raises(ValueError, match="limit"):
        asyncio.run(messages.history("c0test", offset_date=TARGET * 1000, limit=limit))
    client._read.assert_not_awaited()


@pytest.mark.parametrize("bad", [None, "bad", {}])
def test_bad_message_time_is_not_silently_skipped(bad):
    value = message(10, TARGET)
    value["time"] = bad
    _, messages = reader({"messages": [value]})
    with pytest.raises(ValueError, match="time field"):
        asyncio.run(messages.history("c0test", offset_date=TARGET * 1000, limit=3))


@pytest.mark.parametrize("pages", [
    [{"messages": [message(10, TARGET + 1)], "has_continue": True, "new_max_id": 10},
     {"messages": [message(10, TARGET + 1)], "has_continue": True, "new_max_id": 9}],
    [{"messages": [], "has_continue": True, "new_max_id": 10},
     {"messages": [], "has_continue": True, "new_max_id": 10}],
    [{"messages": [], "has_continue": True, "new_max_id": 10},
     {"messages": [], "has_continue": True, "new_max_id": 11}],
])
def test_stalled_or_reversing_pagination_raises_instead_of_returning_partial_data(pages):
    _, messages = reader(*pages)
    with pytest.raises(RuntimeError, match="stopped advancing"):
        asyncio.run(messages.history("c0test", offset_date=TARGET * 1000, limit=3))


@pytest.mark.parametrize("bad_page", [
    {"messages": {}}, {"messages": [None]}, {"messages": [], "has_continue": True},
])
def test_invalid_pages_fail_clearly(bad_page):
    _, messages = reader(bad_page)
    with pytest.raises(ValueError):
        asyncio.run(messages.history("c0test", offset_date=TARGET * 1000, limit=3))


@pytest.mark.parametrize("method", ["history", "load_history"])
def test_named_client_passes_offset_to_message_service(method, monkeypatch):
    named_client = Client.__new__(Client)
    service = SimpleNamespace(history=AsyncMock(return_value=()))
    start = AsyncMock()
    monkeypatch.setattr(named_client, "start", start)
    monkeypatch.setattr(named_client, "async_client", lambda: SimpleNamespace(messages=service))
    assert asyncio.run(getattr(named_client, method)("c0test", offset_date=TARGET * 1000, limit=3)) == ()
    start.assert_awaited_once()
    service.history.assert_awaited_once_with("c0test", cursor=None, limit=3, offset_date=TARGET * 1000)


@pytest.mark.parametrize("method", ["history", "load_history"])
@pytest.mark.parametrize("on_service", [False, True])
def test_sync_client_and_service_return_message_objects(method, on_service):
    raw = SimpleNamespace(_read=AsyncMock(return_value={
        "messages": [message(10, TARGET)], "has_continue": False,
    }), aclose=AsyncMock())
    raw.messages = MessagesService(raw)
    client = SyncClient(raw)
    try:
        target = client.messages if on_service else client
        result = getattr(target, method)("c0test", offset_date=TARGET * 1000, limit=3)
        assert isinstance(result[0], Message)
        assert result[0].message_id == "10"
    finally:
        client.close()


def test_offset_paging_over_encrypted_native_rpc_does_not_send_a_date_parameter():
    async def scenario():
        auth = "abcdefghijklmnopqrstuvwxyz012345"
        requests = []

        def server(request):
            inner = RubikaCipher(auth).decrypt(json.loads(request.content)["data_enc"])
            assert inner["method"] == "getMessages"
            payload = inner["input"]
            requests.append(payload)
            assert payload["sort"] == "FromMax" and payload["object_guid"] == "c0test"
            assert "offset_date" not in payload and "cursor" not in payload
            data = ({"messages": [message(10, TARGET + 1)], "has_continue": True, "new_max_id": 9}
                    if len(requests) == 1 else
                    {"messages": [message(9, TARGET)], "has_continue": False})
            return httpx.Response(200, json={"data_enc": RubikaCipher(auth).encrypt({"status": "OK", "data": data})})

        transport = RubikaTransport(
            ContractRegistry.from_file(default_catalog_path()), Session(auth),
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(server)),
        )
        transport._dcs = {"default_api_urls": ["https://messenger.iranlms.ir/"]}

        async def read(operation, payload):
            return await transport.request(operation, payload, idempotency_key="read")

        try:
            service = MessagesService(SimpleNamespace(_read=read))
            result = await service.history("c0test", offset_date=TARGET * 1000, limit=3)
            assert [item.message_id for item in result] == ["9"]
            assert requests[1]["max_id"] == "9"
        finally:
            await transport.aclose()

    asyncio.run(scenario())
