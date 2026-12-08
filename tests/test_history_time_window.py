"""Bounded channel reads must never replace unavailable results with latest posts."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from fnc_rubika import Client, SyncClient
from fnc_rubika.messages import MessagesService

TARGET = 1_796_000_000
CHAT = "c0test"


def post(mid, timestamp=TARGET, views="12"):
    return {"chat_id": CHAT, "message_id": str(mid), "time": str(timestamp),
            "text": "post", "count_seen": views}


def page(*posts, **extra):
    return {"messages": list(posts), **extra}


def reader(*results):
    client = SimpleNamespace(_read=AsyncMock(side_effect=results), _views_retry_delays=())
    return client, MessagesService(client)


@pytest.mark.parametrize("timestamp", [TARGET + 1, TARGET - 3601])
def test_latest_post_outside_either_boundary_returns_none(timestamp):
    client, service = reader(page(post(10, timestamp), has_continue=False))
    assert asyncio.run(service.load_history(CHAT, offset_date=TARGET*1000,
                                            max_age_seconds=3600, limit=3)) is None
    client._read.assert_awaited_once()
    assert client._read.await_args.args[0] == "messages.history"


def test_both_window_boundaries_are_inclusive_and_nearest_posts_are_first():
    client, service = reader(page(post(14, TARGET+1), post(11, TARGET-3600), post(13, TARGET),
                                 post(12, TARGET-1800), post(10, TARGET-3601), has_continue=True))
    result = asyncio.run(service.load_history(CHAT, offset_date=TARGET*1000,
                                              max_age_seconds=3600, limit=5))
    assert [m.message_id for m in result] == ["13", "12", "11"]
    client._read.assert_awaited_once()


def test_old_latest_post_stops_without_backfilling_or_extra_view_rpc():
    client, service = reader(page(post(10, TARGET-7200), has_continue=True, new_max_id="9"))
    assert asyncio.run(service.load_history(CHAT, offset_date=TARGET*1000,
                                            max_age_seconds=3600)) is None
    client._read.assert_awaited_once()


def test_unbounded_offset_remains_available_when_no_maximum_age_is_given():
    _, service = reader(page(post(10, TARGET-7200), has_continue=False))
    result = asyncio.run(service.load_history(CHAT, offset_date=TARGET*1000, limit=1))
    assert result[0].message_id == "10"


def test_only_valid_posts_are_collected_and_search_can_continue_inside_window():
    client, service = reader(
        page(post(14, TARGET+1), post(13, TARGET, "bad"), post(12, TARGET-10, "1"),
             has_continue=True, new_max_id="11"),
        page(post(13, TARGET, None), post(12, TARGET-10, "1")),
        page(post(11, TARGET-20, "0"), post(10, TARGET-30, "687"), has_continue=False))
    result = asyncio.run(service.load_history(CHAT, offset_date=TARGET*1000,
                                              max_age_seconds=60, limit=2))
    assert [(m.message_id, m.views) for m in result] == [("11", 0), ("10", 687)]
    calls = client._read.await_args_list
    assert [call.args[0] for call in calls] == ["messages.history", "getMessagesByID", "messages.history"]
    assert calls[1].args[1]["message_ids"] == ["13", "12"]


@pytest.mark.parametrize("views", [None, "1", "bad"])
def test_no_resolved_counter_in_window_returns_none(views):
    client, service = reader(page(post(10, views=views), has_continue=False),
                             page(post(10, views=views)))
    assert asyncio.run(service.load_history(CHAT, offset_date=TARGET*1000,
                                            max_age_seconds=60, limit=3)) is None
    assert client._read.await_count == 2


def test_failure_refreshing_a_counter_is_not_treated_as_empty_or_latest():
    client, service = reader(page(post(10, views="1"), has_continue=False), ConnectionError("offline"))
    with pytest.raises(ConnectionError):
        asyncio.run(service.load_history(CHAT, offset_date=TARGET*1000, max_age_seconds=60))
    assert client._read.await_count == 2


@pytest.mark.parametrize("age", [-1, True, "60", float("nan"), float("inf"), 2**4096])
def test_invalid_maximum_age_is_rejected_before_io(age):
    client, service = reader()
    with pytest.raises(ValueError, match="max_age_seconds"):
        asyncio.run(service.load_history(CHAT, offset_date=TARGET*1000, max_age_seconds=age))
    client._read.assert_not_awaited()


def test_age_without_target_is_rejected_before_io():
    client, service = reader()
    with pytest.raises(ValueError, match="requires offset_date"):
        asyncio.run(service.load_history(CHAT, max_age_seconds=60))
    client._read.assert_not_awaited()


def test_zero_age_selects_only_the_exact_target_second():
    _, service = reader(page(post(11), post(10, TARGET-1), has_continue=False))
    result = asyncio.run(service.load_history(CHAT, offset_date=TARGET*1000, max_age_seconds=0))
    assert [m.message_id for m in result] == ["11"]


def test_subsecond_window_does_not_round_a_post_into_the_range():
    _, service = reader(page(post(10), has_continue=False))
    assert asyncio.run(service.load_history(CHAT, offset_date=TARGET*1000+500,
                                            max_age_seconds=0.25)) is None


@pytest.mark.parametrize("method", ["history", "load_history"])
def test_named_client_forwards_the_maximum_age_and_none_result(method, monkeypatch):
    client = Client.__new__(Client)
    service = SimpleNamespace(history=AsyncMock(return_value=None))
    monkeypatch.setattr(client, "start", AsyncMock())
    monkeypatch.setattr(client, "async_client", lambda: SimpleNamespace(messages=service))
    assert asyncio.run(getattr(client, method)(CHAT, offset_date=TARGET*1000,
                                               max_age_seconds=60, limit=3)) is None
    assert service.history.await_args.kwargs["max_age_seconds"] == 60


def test_sync_load_history_keeps_none_for_an_empty_bounded_read():
    raw, service = reader(page(post(10, TARGET-61), has_continue=False))
    raw.messages, raw.aclose = service, AsyncMock()
    client = SyncClient(raw)
    try:
        assert client.load_history(CHAT, offset_date=TARGET*1000, max_age_seconds=60) is None
    finally:
        client.close()
