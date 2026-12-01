"""Stable message operations implemented through the durable outbox."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from .models import Message, QueuedOperation

if TYPE_CHECKING:
    from .client import AsyncClient


def normalize_chat_id(value: str) -> str:
    """Return a Rubika object GUID from a GUID, web hash, or web URL."""

    candidate = value.strip()
    if "#" in candidate:
        fragment = urlsplit(candidate).fragment
        parsed = parse_qs(fragment, keep_blank_values=True)
        if parsed.get("c"):
            candidate = parsed["c"][0]
    if candidate.startswith("#c="):
        candidate = candidate[3:]
    if not candidate or "://" in candidate or candidate.startswith("#c="):
        raise ValueError("chat_id must be a Rubika GUID or a web link containing #c=<guid>")
    return candidate


def _unwrap_message(value: Mapping[str, Any]) -> Message:
    raw = value.get("message")
    return Message.from_dict(raw if isinstance(raw, Mapping) else value)


class MessagesService:
    def __init__(self, client: "AsyncClient") -> None:
        self._client = client

    async def send(self, chat_id: str, text: str, *, reply_to_message_id: str | None = None, wait: bool = True, timeout: float | None = 30) -> Message | QueuedOperation:
        payload = {"chat_id": normalize_chat_id(chat_id), "text": text, "reply_to_message_id": reply_to_message_id}
        result = await self._client._submit("messages.send", payload, wait=wait, timeout=timeout)
        return result if isinstance(result, QueuedOperation) else _unwrap_message(result)

    async def reply(self, chat_id: str, message_id: str, text: str, *, wait: bool = True, timeout: float | None = 30) -> Message | QueuedOperation:
        return await self.send(chat_id, text, reply_to_message_id=message_id, wait=wait, timeout=timeout)

    async def _send_media(self, chat_id: str, file_inline: Mapping[str, Any], *, caption: str | None,
                          reply_to_message_id: str | None, wait: bool, timeout: float | None) -> Message | QueuedOperation:
        if file_inline.get('type') == 'Image':
            from .media_metadata import require_photo_thumbnail
            require_photo_thumbnail(file_inline.get('thumb_inline'))
        payload = {'chat_id': normalize_chat_id(chat_id), 'file_inline': dict(file_inline),
                   'text': caption, 'reply_to_message_id': reply_to_message_id}
        result = await self._client._submit('messages.send', payload, wait=wait, timeout=timeout)
        return result if isinstance(result, QueuedOperation) else _unwrap_message(result)

    async def edit(self, chat_id: str, message_id: str, text: str, *, wait: bool = True, timeout: float | None = 30) -> Message | QueuedOperation:
        result = await self._client._submit("messages.edit", {"chat_id": normalize_chat_id(chat_id), "message_id": message_id, "text": text}, wait=wait, timeout=timeout)
        return result if isinstance(result, QueuedOperation) else _unwrap_message(result)

    async def delete(self, chat_id: str, message_id: str, *, wait: bool = True, timeout: float | None = 30) -> Mapping[str, Any] | QueuedOperation:
        return await self._client._submit("messages.delete", {"chat_id": normalize_chat_id(chat_id), "message_id": message_id}, wait=wait, timeout=timeout)

    async def forward(self, from_chat_id: str, message_id: str, to_chat_id: str, *, wait: bool = True, timeout: float | None = 30) -> Message | QueuedOperation:
        payload = {"from_chat_id": normalize_chat_id(from_chat_id), "message_id": message_id, "to_chat_id": normalize_chat_id(to_chat_id)}
        result = await self._client._submit("messages.forward", payload, wait=wait, timeout=timeout)
        return result if isinstance(result, QueuedOperation) else _unwrap_message(result)

    async def history(self, chat_id: str, *, cursor: str | None = None, limit: int | None = None,
                      offset_date: int | None = None) -> tuple[Message, ...]:
        """Read history, optionally backwards from a Unix timestamp in milliseconds.

        With offset_date, return at most limit messages at or before that time,
        newest first (default limit: 25). Rubika pages are scanned internally;
        offset_date is not sent as an unsupported RPC parameter. Without it,
        the existing single-page history behaviour is unchanged.
        """
        if offset_date is not None:
            return await self._history_before_date(chat_id, cursor=cursor, limit=limit,
                                                   offset_date=offset_date)
        result = await self._client._read("messages.history", {"chat_id": normalize_chat_id(chat_id), "cursor": cursor, "limit": limit})
        values = result.get("messages", [])
        if not isinstance(values, list):
            raise ValueError("The reviewed history contract returned an invalid messages collection")
        return tuple(Message.from_dict(value) for value in values if isinstance(value, Mapping))

    load_history = history

    async def _history_before_date(self, chat_id: str, *, cursor: str | None,
                                   limit: int | None, offset_date: int) -> tuple[Message, ...]:
        if isinstance(offset_date, bool) or not isinstance(offset_date, int) or offset_date < 0:
            raise ValueError("offset_date must be a non-negative Unix timestamp in milliseconds")
        if limit is None:
            limit = 25
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("limit must be a non-negative integer")
        chat_id = normalize_chat_id(chat_id)
        if limit == 0:
            return ()

        messages: list[Message] = []
        seen_ids: set[str] = set()
        used_cursors: set[str] = set()
        if cursor is not None:
            used_cursors.add(str(cursor))

        while True:
            result = await self._client._read("messages.history", {
                "chat_id": chat_id, "cursor": cursor, "limit": min(limit, 100),
            })
            values = result.get("messages", [])
            if not isinstance(values, list):
                raise ValueError("The reviewed history contract returned an invalid messages collection")
            page: list[tuple[int, Message]] = []
            for value in values:
                if not isinstance(value, Mapping):
                    raise ValueError("Date-based history requires messages with a valid time field")
                try:
                    timestamp = int(value["time"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError("Date-based history requires messages with a valid time field") from exc
                page.append((timestamp, Message.from_dict(value)))

            new_count = 0
            for timestamp, message in sorted(page, key=lambda item: item[0], reverse=True):
                if message.message_id in seen_ids:
                    continue
                seen_ids.add(message.message_id)
                new_count += 1
                # Rubika message.time is in seconds; Bale-style offset_date is ms.
                if timestamp * 1000 <= offset_date:
                    messages.append(message)
                    if len(messages) == limit:
                        return tuple(messages)

            if result.get("has_continue") is False:
                return tuple(messages)
            if not page and result.get("has_continue") is not True:
                return tuple(messages)

            marker = result.get("new_max_id")
            if marker is not None:
                next_cursor = str(marker)
            elif page:
                try:
                    # max_id is inclusive. Prefer the provider's exclusive marker.
                    next_cursor = str(min(int(message.message_id) for _, message in page) - 1)
                except ValueError as exc:
                    raise ValueError("Date-based history requires a new_max_id pagination marker") from exc
            else:
                raise ValueError("Date-based history requires a new_max_id pagination marker")
            if next_cursor in used_cursors or (page and new_count == 0):
                raise RuntimeError("History pagination stopped advancing before offset_date could be satisfied")
            try:
                if cursor is not None and int(next_cursor) >= int(cursor):
                    raise RuntimeError("History pagination stopped advancing before offset_date could be satisfied")
            except ValueError:
                pass  # Custom transports may use opaque, non-numeric cursors.
            used_cursors.add(next_cursor)
            cursor = next_cursor
