"""Read-only refresh of selected Rubika broadcast counters."""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import replace
import math
from typing import Any

from .models import Message, message_view_count

DEFAULT_VIEW_RETRY_DELAYS = (2.0, 4.0, 8.0, 16.0)


def view_retry_delays(value: Any) -> tuple[float, ...]:
    if (not isinstance(value, (tuple, list))
            or any(isinstance(delay, bool) or not isinstance(delay, (int, float))
                   or not 0 <= delay <= 60 or not math.isfinite(delay) for delay in value)):
        raise ValueError("views_retry_delays must contain finite delays from 0 to 60 seconds")
    return tuple(value)


async def refresh_message_views(client: Any, chat_id: str,
                                messages: tuple[Message, ...]) -> tuple[Message, ...]:
    if not chat_id.startswith("c0"):
        return messages
    pending = [message for message in messages if message.views_uncertain]
    delays = view_retry_delays(getattr(client, "_views_retry_delays", DEFAULT_VIEW_RETRY_DELAYS))
    reported: dict[str, Any] = {}
    for attempt in range(len(delays) + 1):
        if not pending:
            break
        if attempt:
            await asyncio.sleep(delays[attempt - 1])
        # Native getMessagesByID accepts 20 IDs; 21 is rejected as INVALID_INPUT.
        batch_size = 20 if attempt == 0 else 1
        for start in range(0, len(pending), batch_size):
            batch = pending[start:start + batch_size]
            requested = {message.message_id for message in batch}
            result = await client._read("getMessagesByID", {
                "object_guid": chat_id, "message_ids": [message.message_id for message in batch],
            })
            values = result.get("messages") if isinstance(result, Mapping) else None
            if not isinstance(values, list):
                raise ValueError("Invalid getMessagesByID messages collection")
            by_id = {}
            for value in values:
                if not isinstance(value, Mapping):
                    raise ValueError("Invalid getMessagesByID message")
                identifier = str(value.get("message_id", ""))
                if identifier not in requested or identifier in by_id:
                    raise ValueError("getMessagesByID returned unrelated or duplicate messages")
                if value.get("object_guid", value.get("chat_id", chat_id)) != chat_id:
                    raise ValueError("getMessagesByID returned another channel's message")
                by_id[identifier] = value
            for message in batch:
                value = by_id.get(message.message_id, {}).get("count_seen")
                if message_view_count(value) is None:
                    value = None
                if value is not None or message.message_id not in reported:
                    reported[message.message_id] = value
        pending = [message for message in pending
                   if message_view_count(reported[message.message_id]) in (None, 1)]
    return tuple(replace(message, raw={**message.raw, "count_seen": reported[message.message_id]})
                 if message.message_id in reported else message for message in messages)
