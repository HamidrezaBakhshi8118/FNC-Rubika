"""Native counter refreshes never substitute another message or time boundary."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from fnc_rubika.messages import MessagesService
from fnc_rubika.models import Message
from fnc_rubika.views import refresh_message_views, view_retry_delays

CHAT = "c0test"
TARGET = 1_796_000_000


def post(mid, views="12", *, stamp=TARGET):
    return {"chat_id": CHAT, "message_id": str(mid), "time": str(stamp),
            "text": "keep", "count_seen": views}


def reply(*posts):
    return {"messages": list(posts)}


@pytest.fixture
def view_wait(monkeypatch):
    wait = AsyncMock()
    monkeypatch.setattr("fnc_rubika.views.asyncio.sleep", wait)
    return wait


@pytest.mark.parametrize("value,expected", [
    (None, None), ("", None), ("bad", None), (True, None), (-1, None),
    ("-1", None), (1.5, None), (0, 0), ("0", 0), ("1", 1), (12, 12), (" 12 ", 12),
])
def test_typed_counter_is_nonnegative_integer_or_none(value, expected):
    message = Message.from_dict(post(10, value))
    assert message.views == expected
    assert message.views_uncertain == (expected in (None, 1))


def test_native_refresh_maps_by_id_and_preserves_every_other_field():
    original = [Message.from_dict(post(10, "1")), Message.from_dict(post(9, None))]
    client = SimpleNamespace(_read=AsyncMock(return_value=reply(post(9, "687"), post(10, "688"))))
    result = asyncio.run(refresh_message_views(client, CHAT, tuple(original)))
    assert [(m.message_id, m.views) for m in result] == [("10", 688), ("9", 687)]
    assert original[0].views == 1 and result[0].text == "keep"
    assert result[0].raw["time"] == str(TARGET)
    client._read.assert_awaited_once_with("getMessagesByID", {
        "object_guid": CHAT, "message_ids": ["10", "9"]})


def test_delayed_counter_uses_single_reads_and_stops_when_resolved(view_wait):
    client = SimpleNamespace(_read=AsyncMock(side_effect=[
        reply(post(10, "1"), post(9, "687")), reply(post(10, "1")),
        reply(post(10, "1")), reply(post(10, "688"))]))
    result = asyncio.run(refresh_message_views(client, CHAT,
        (Message.from_dict(post(10, "1")), Message.from_dict(post(9, None)))))
    assert [m.views for m in result] == [688, 687]
    assert [call.args[1]["message_ids"] for call in client._read.await_args_list] == [
        ["10", "9"], ["10"], ["10"], ["10"]]
    assert [call.args[0] for call in view_wait.await_args_list] == [2.0, 4.0, 8.0]


@pytest.mark.parametrize("value", [None, "1", "bad"])
def test_unresolved_counts_are_not_replaced_by_another_post(view_wait, value):
    client = SimpleNamespace(_read=AsyncMock(return_value=reply(post(10, value))))
    result = asyncio.run(refresh_message_views(client, CHAT, (Message.from_dict(post(10, value)),)))
    assert result[0].message_id == "10"
    assert result[0].views == (1 if value == "1" else None)
    assert result[0].raw["count_seen"] == ("1" if value == "1" else None)
    assert result[0].views_uncertain is True
    assert client._read.await_count == 5
    assert [call.args[0] for call in view_wait.await_args_list] == [2.0, 4.0, 8.0, 16.0]


def test_native_twenty_id_limit_is_respected():
    async def read(method, payload):
        assert method == "getMessagesByID" and len(payload["message_ids"]) <= 20
        return reply(*(post(mid, "687") for mid in payload["message_ids"]))

    client = SimpleNamespace(_read=AsyncMock(side_effect=read))
    messages = tuple(Message.from_dict(post(mid, "1")) for mid in range(45, 0, -1))
    result = asyncio.run(refresh_message_views(client, CHAT, messages))
    assert len(result) == 45 and all(m.views == 687 for m in result)
    assert [len(call.args[1]["message_ids"]) for call in client._read.await_args_list] == [20, 20, 5]


def test_history_refreshes_only_selected_ids_after_date_filtering():
    client = SimpleNamespace(_read=AsyncMock(side_effect=[
        {**reply(post(12, "1", stamp=TARGET+1), post(11, "1"), post(10, "1", stamp=TARGET-1)),
         "has_continue": False}, reply(post(11, "687"))]))
    result = asyncio.run(MessagesService(client).load_history(CHAT, offset_date=TARGET*1000, limit=1))
    assert [(m.message_id, m.views) for m in result] == [("11", 687)]
    assert client._read.await_args.args[1]["message_ids"] == ["11"]


@pytest.mark.parametrize("result", [
    {}, {"messages": None}, reply(None), reply(post(99)), reply(post(10), post(10)),
    reply({**post(10), "object_guid": "c0other"}),
])
def test_unrelated_or_malformed_refresh_is_never_used(result):
    client = SimpleNamespace(_read=AsyncMock(return_value=result))
    with pytest.raises(ValueError):
        asyncio.run(refresh_message_views(client, CHAT, (Message.from_dict(post(10, "1")),)))


def test_zero_and_stable_counts_are_not_retried(view_wait):
    client = SimpleNamespace(_read=AsyncMock())
    original = (Message.from_dict(post(10, "0")), Message.from_dict(post(9, "12")))
    assert asyncio.run(refresh_message_views(client, CHAT, original)) == original
    client._read.assert_not_awaited()
    view_wait.assert_not_awaited()


def test_cancelled_wait_sends_no_further_rpc(view_wait):
    client = SimpleNamespace(_read=AsyncMock(return_value=reply(post(10, "1"))))
    view_wait.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(refresh_message_views(client, CHAT, (Message.from_dict(post(10, "1")),)))
    client._read.assert_awaited_once()


@pytest.mark.parametrize("delays", [None, (True,), (-1,), (float("nan"),), (61,), "2,4"])
def test_retry_delays_are_validated(delays):
    with pytest.raises(ValueError):
        view_retry_delays(delays)
