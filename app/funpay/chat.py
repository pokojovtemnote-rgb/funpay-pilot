from __future__ import annotations

import inspect
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from sqlalchemy import select

from app.core.models import (
    ActivityLog,
    AutoReplyCooldown,
    AutoReplyRule,
    ChatMessage,
    ChatThread,
    FpAccount,
    utcnow,
)
from app.funpay.client_factory import build_client_for_account
from app.funpay.exceptions import FunPayAuthError, FunPayError, FunPayRateLimitError

ClientProvider = Callable[[FpAccount], Any | Awaitable[Any]]


class ChatNotFoundError(LookupError):
    """Диалог с указанным локальным идентификатором не найден."""


@dataclass(slots=True)
class ChatSyncResult:
    threads_count: int = 0
    new_messages_count: int = 0
    new_incoming_count: int = 0
    new_message_ids: list[int] = field(default_factory=list)


@dataclass(slots=True)
class AutoReplyOutcome:
    message_id: int
    thread_id: int
    buyer_username: str
    rule_id: int | None
    status: str
    reason: str | None = None


@dataclass(slots=True)
class _RuleSnapshot:
    id: int
    name: str
    trigger_keywords: list[str]
    response_text: str
    cooldown_sec: int
    priority: int


@dataclass(slots=True)
class _PendingMessage:
    message_id: int
    thread_id: int
    fp_message_id: str
    text: str
    author_username: str | None
    thread_chat_id: str
    thread_node: str
    thread_buyer_username: str | None
    thread_buyer_id: str | None


def _normalize_text(value: Any) -> str:
    return " ".join(str(value or "").casefold().replace("ё", "е").split())


_RU_VOWEL_ENDINGS = frozenset("аяоеёиыуюьй")


def _word_stem(word: str) -> str:
    if len(word) > 3 and word[-1] in _RU_VOWEL_ENDINGS:
        return word[:-1]
    return word


def _word_matches(token: str, keyword_word: str) -> bool:
    if token == keyword_word:
        return True
    if len(keyword_word) >= 4 and len(token) >= 4:
        return _word_stem(token) == _word_stem(keyword_word)
    return False


def _phrase_matches(normalized_text: str, keyword: str) -> bool:
    """Совпадение слова или фразы с учётом простых русских окончаний."""
    if not keyword:
        return False
    text_tokens = re.findall(r"\w+", normalized_text, flags=re.UNICODE)
    keyword_tokens = re.findall(r"\w+", keyword, flags=re.UNICODE)
    if not text_tokens or not keyword_tokens:
        return False
    width = len(keyword_tokens)
    for start in range(0, len(text_tokens) - width + 1):
        if all(
            _word_matches(text_tokens[start + offset], keyword_tokens[offset])
            for offset in range(width)
        ):
            return True
    return False


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class ChatService:
    def __init__(
        self,
        session_factory,
        client=None,
        *,
        client_provider: ClientProvider | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._session_factory = session_factory
        self._client = client
        self._client_provider = client_provider
        self._clock = clock

    async def _resolve_client(self, account: FpAccount, explicit_client=None):
        client = explicit_client or self._client
        if client is not None:
            return client, False
        if self._client_provider is not None:
            produced = self._client_provider(account)
            if inspect.isawaitable(produced):
                produced = await produced
            return produced, True
        return build_client_for_account(account), True

    async def sync_account(
        self,
        account_id: int,
        *,
        client=None,
        fetch_histories: bool = True,
    ) -> ChatSyncResult:
        async with self._session_factory() as session:
            account = await session.get(FpAccount, account_id)
            if account is None:
                return ChatSyncResult()
            existing_threads = (
                await session.execute(
                    select(ChatThread.id).where(ChatThread.account_id == account_id)
                )
            ).scalars().all()
            baseline = len(existing_threads) == 0
            account_username = str(account.fp_username or "")
            account_user_id = str(account.fp_user_id) if account.fp_user_id else ""

        resolved_client, should_close = await self._resolve_client(account, client)
        try:
            shortcuts = await resolved_client.get_chat_threads()
            histories: dict[str, Any] = {}
            if fetch_histories:
                for shortcut in shortcuts:
                    chat_key = str(shortcut.chat_id)
                    history = await resolved_client.get_chat_history(chat_key)
                    if str(history.chat_id) != chat_key or any(
                        str(msg.chat_id) != chat_key for msg in history.messages
                    ):
                        raise FunPayError("Mismatched chat history")
                    histories[chat_key] = history
        finally:
            if should_close and resolved_client is not None:
                await resolved_client.aclose()

        now = self._clock()
        result = ChatSyncResult(threads_count=len(shortcuts))
        new_message_objects: list[ChatMessage] = []

        async with self._session_factory() as session:
            existing_ids = set(
                (
                    await session.execute(
                        select(ChatMessage.fp_message_id).where(
                            ChatMessage.account_id == account_id
                        )
                    )
                ).scalars()
            )
            for shortcut in shortcuts:
                chat_key = str(shortcut.chat_id)
                history = histories.get(chat_key)
                thread = (
                    await session.execute(
                        select(ChatThread).where(
                            ChatThread.account_id == account_id,
                            ChatThread.chat_id == chat_key,
                        )
                    )
                ).scalar_one_or_none()

                engine_thread_name = shortcut.buyer_username or (
                    history.buyer_username if history is not None else ""
                )
                engine_buyer_id = shortcut.buyer_id or (
                    history.buyer_id if history is not None else None
                )
                if thread is None:
                    thread = ChatThread(
                        account_id=account_id,
                        chat_id=chat_key,
                        node=str(shortcut.node or chat_key),
                        buyer_username=engine_thread_name,
                        buyer_id=engine_buyer_id,
                        unread_count=0,
                        is_active=True,
                        last_message_text=shortcut.last_message or None,
                        last_message_at=now if shortcut.last_message else None,
                        last_synced_at=now,
                    )
                    session.add(thread)
                    await session.flush()
                else:
                    if shortcut.node:
                        thread.node = str(shortcut.node)
                    if engine_thread_name:
                        thread.buyer_username = engine_thread_name
                    if engine_buyer_id:
                        thread.buyer_id = engine_buyer_id
                    thread.is_active = True
                    thread.last_synced_at = now

                if history is None:
                    continue

                for remote_msg in history.messages:
                    fp_message_id = str(remote_msg.message_id)
                    if fp_message_id in existing_ids:
                        continue

                    direction = str(remote_msg.direction or "").lower()
                    if remote_msg.is_system or direction == "system":
                        direction = "system"
                    elif account_user_id and remote_msg.author_id and str(remote_msg.author_id) == account_user_id:
                        direction = "outgoing"
                    elif direction not in {"incoming", "outgoing"}:
                        raise FunPayError("Unknown chat direction")
                    is_incoming = direction == "incoming"
                    buyer_name = thread.buyer_username or (
                        remote_msg.author_username if is_incoming else ""
                    )
                    author_username = (
                        remote_msg.author_username
                        or (buyer_name if is_incoming else account_username)
                        or None
                    )
                    author_id = remote_msg.author_id or (
                        thread.buyer_id if is_incoming else account_user_id
                    )

                    message = ChatMessage(
                        account_id=account_id,
                        thread_id=thread.id,
                        fp_message_id=fp_message_id,
                        author_username=author_username,
                        author_id=author_id,
                        text=remote_msg.text,
                        direction=direction,
                        is_incoming=is_incoming,
                        is_system=direction == "system",
                        is_read=not is_incoming,
                        auto_reply_processed=True if (not is_incoming or baseline) else False,
                        sent_at=None,
                    )
                    session.add(message)
                    existing_ids.add(fp_message_id)
                    new_message_objects.append(message)
                    result.new_messages_count += 1

                    if is_incoming:
                        result.new_incoming_count += 1
                        thread.unread_count = int(thread.unread_count or 0) + 1
                        session.add(
                            ActivityLog(
                                account_id=account_id,
                                level="INFO",
                                event_type="chat_message_new",
                                message=(
                                    "Новое сообщение от "
                                    f"{buyer_name or author_username or 'покупателя'}"
                                ),
                                external_event_id=fp_message_id,
                                conversation_id=thread.chat_id,
                                buyer_id=thread.buyer_id or author_id,
                                details={
                                    "thread_id": thread.id,
                                    "message_id": fp_message_id,
                                    "buyer_username": buyer_name or None,
                                },
                                is_read=False,
                            )
                        )
                    thread.last_message_text = remote_msg.text
                    thread.last_message_at = now

            await session.flush()
            result.new_message_ids = [int(msg.id) for msg in new_message_objects]
            await session.commit()

        return result

    async def send_reply(self, thread_id: int, text: str, *, client=None, account_id=None) -> ChatMessage:
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Reply text must not be empty")
        reply_text = text.strip()

        async with self._session_factory() as session:
            thread = await session.get(ChatThread, thread_id)
            if thread is None or (account_id is not None and thread.account_id != account_id):
                raise ChatNotFoundError(f"Chat thread {thread_id} not found")
            account = await session.get(FpAccount, thread.account_id)
            if account is None:
                raise ChatNotFoundError(f"Account for chat thread {thread_id} not found")
            thread_chat_id = thread.chat_id
            thread_node = thread.node
            account_id = thread.account_id
            account_username = str(account.fp_username or "") or None
            account_user_id = str(account.fp_user_id) if account.fp_user_id else None

        resolved_client, should_close = await self._resolve_client(account, client)
        try:
            await resolved_client.send_chat_message(
                thread_chat_id, reply_text, node=thread_node
            )
        finally:
            if should_close and resolved_client is not None:
                await resolved_client.aclose()

        now = self._clock()
        async with self._session_factory() as session:
            thread = await session.get(ChatThread, thread_id)
            if thread is None:
                raise ChatNotFoundError(f"Chat thread {thread_id} not found")
            local_message_id = f"manual-{uuid.uuid4().hex}"
            outgoing = ChatMessage(
                account_id=account_id,
                thread_id=thread.id,
                fp_message_id=local_message_id,
                author_username=account_username,
                author_id=account_user_id,
                text=reply_text,
                direction="outgoing",
                is_incoming=False,
                is_system=False,
                is_read=True,
                auto_reply_processed=True,
                sent_at=now,
            )
            session.add(outgoing)

            incoming_messages = (
                await session.execute(
                    select(ChatMessage).where(
                        ChatMessage.thread_id == thread.id,
                        ChatMessage.direction == "incoming",
                    )
                )
            ).scalars().all()
            for incoming in incoming_messages:
                incoming.is_read = True
                incoming.auto_reply_processed = True

            thread.unread_count = 0
            thread.last_message_text = reply_text
            thread.last_message_at = now

            rules = (
                await session.execute(
                    select(AutoReplyRule).where(
                        AutoReplyRule.account_id == account_id,
                        AutoReplyRule.enabled.is_(True),
                    )
                )
            ).scalars().all()
            for rule in rules:
                cooldown = (
                    await session.execute(
                        select(AutoReplyCooldown).where(
                            AutoReplyCooldown.account_id == account_id,
                            AutoReplyCooldown.buyer_username == (thread.buyer_username or ""),
                            AutoReplyCooldown.rule_id == rule.id,
                        )
                    )
                ).scalar_one_or_none()
                if cooldown is None:
                    session.add(
                        AutoReplyCooldown(
                            account_id=account_id,
                            buyer_username=thread.buyer_username or "",
                            rule_id=rule.id,
                            last_replied_at=now,
                        )
                    )
                else:
                    cooldown.last_replied_at = now

            session.add(
                ActivityLog(
                    account_id=account_id,
                    level="INFO",
                    event_type="manual_reply_sent",
                    message=(
                        "Ручной ответ отправлен в чат "
                        f"({thread.buyer_username or thread.chat_id})"
                    ),
                    conversation_id=thread.chat_id,
                    buyer_id=thread.buyer_id,
                    details={"thread_id": thread.id, "message_id": local_message_id},
                    is_read=True,
                )
            )
            await session.commit()
            await session.refresh(outgoing)
            return outgoing


class AutoReplyService:
    def __init__(
        self,
        session_factory,
        client=None,
        *,
        client_provider: ClientProvider | None = None,
        chat_service: ChatService | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._session_factory = session_factory
        self._client = client
        self._client_provider = client_provider
        self._clock = clock
        self._chat_service = chat_service or ChatService(
            session_factory,
            client=client,
            client_provider=client_provider,
            clock=clock,
        )

    async def _resolve_client(self, account: FpAccount, explicit_client=None):
        client = explicit_client or self._client
        if client is not None:
            return client, False
        if self._client_provider is not None:
            produced = self._client_provider(account)
            if inspect.isawaitable(produced):
                produced = await produced
            return produced, True
        return build_client_for_account(account), True

    async def process_account(
        self,
        account_id: int,
        *,
        sync_chats: bool = False,
        dry_run: bool = False,
        client=None,
    ) -> list[AutoReplyOutcome]:
        if sync_chats:
            await self._chat_service.sync_account(account_id, client=client)
        return await self.process_pending(account_id, dry_run=dry_run, client=client)

    async def poll_and_process(
        self,
        account_id: int,
        *,
        dry_run: bool = False,
        client=None,
    ) -> list[AutoReplyOutcome]:
        return await self.process_account(
            account_id, sync_chats=True, dry_run=dry_run, client=client
        )

    async def process_pending(
        self,
        account_id: int,
        *,
        dry_run: bool = False,
        client=None,
    ) -> list[AutoReplyOutcome]:
        async with self._session_factory() as session:
            account = await session.get(FpAccount, account_id)
            if account is None:
                return []
            rules_rows = (
                await session.execute(
                    select(AutoReplyRule)
                    .where(
                        AutoReplyRule.account_id == account_id,
                        AutoReplyRule.enabled.is_(True),
                    )
                    .order_by(AutoReplyRule.priority.desc(), AutoReplyRule.id.asc())
                )
            ).scalars().all()
            rules = [
                _RuleSnapshot(
                    id=int(rule.id),
                    name=str(rule.name or ""),
                    trigger_keywords=list(rule.trigger_keywords or []),
                    response_text=str(rule.response_text or ""),
                    cooldown_sec=int(rule.cooldown_sec or 0),
                    priority=int(rule.priority or 0),
                )
                for rule in rules_rows
            ]
            pending_rows = (
                await session.execute(
                    select(ChatMessage, ChatThread)
                    .join(ChatThread, ChatMessage.thread_id == ChatThread.id)
                    .where(
                        ChatMessage.account_id == account_id,
                        ChatMessage.direction == "incoming",
                        ChatMessage.is_system.is_(False),
                        ChatMessage.auto_reply_processed.is_(False),
                    )
                    .order_by(ChatMessage.id)
                )
            ).all()
            pending = [
                _PendingMessage(
                    message_id=int(message.id),
                    thread_id=int(thread.id),
                    fp_message_id=str(message.fp_message_id),
                    text=str(message.text or ""),
                    author_username=message.author_username,
                    thread_chat_id=str(thread.chat_id),
                    thread_node=str(thread.node),
                    thread_buyer_username=thread.buyer_username,
                    thread_buyer_id=thread.buyer_id,
                )
                for message, thread in pending_rows
            ]
            account_username = str(account.fp_username or "") or None
            account_user_id = str(account.fp_user_id) if account.fp_user_id else None

        if not pending:
            return []

        now = self._clock()
        outcomes: list[AutoReplyOutcome] = []
        send_client = None
        send_client_owned = False

        try:
            for item in pending:
                buyer = (item.thread_buyer_username or item.author_username or "").strip()
                buyer_key = buyer or item.thread_chat_id
                normalized_text = _normalize_text(item.text)
                matched_rule: _RuleSnapshot | None = None
                for rule in rules:
                    if not rule.response_text.strip():
                        continue
                    for keyword in rule.trigger_keywords:
                        normalized_keyword = _normalize_text(keyword)
                        if normalized_keyword and _phrase_matches(normalized_text, normalized_keyword):
                            matched_rule = rule
                            break
                    if matched_rule is not None:
                        break

                if matched_rule is None:
                    await self._mark_processed(item.message_id)
                    outcomes.append(
                        AutoReplyOutcome(
                            message_id=item.message_id,
                            thread_id=item.thread_id,
                            buyer_username=buyer,
                            rule_id=None,
                            status="no_match",
                            reason="no_trigger_match",
                        )
                    )
                    continue

                blocked = await self._check_cooldown(
                    account_id, buyer_key, matched_rule, now
                )
                if blocked:
                    await self._record_cooldown_skip(
                        account_id, item, matched_rule, buyer_key
                    )
                    outcomes.append(
                        AutoReplyOutcome(
                            message_id=item.message_id,
                            thread_id=item.thread_id,
                            buyer_username=buyer,
                            rule_id=matched_rule.id,
                            status="cooldown",
                            reason="cooldown_active",
                        )
                    )
                    continue

                if dry_run:
                    await self._record_dry_run(account_id, item, matched_rule, buyer)
                    await self._mark_processed(item.message_id)
                    outcomes.append(
                        AutoReplyOutcome(
                            message_id=item.message_id,
                            thread_id=item.thread_id,
                            buyer_username=buyer,
                            rule_id=matched_rule.id,
                            status="dry_run",
                            reason="dry_run",
                        )
                    )
                    continue

                if send_client is None:
                    send_client, send_client_owned = await self._resolve_client(
                        account, client
                    )
                try:
                    await send_client.send_chat_message(
                        item.thread_chat_id,
                        matched_rule.response_text,
                        node=item.thread_node,
                    )
                except (FunPayAuthError, FunPayRateLimitError):
                    raise
                except FunPayError as exc:
                    await self._record_send_error(account_id, item, matched_rule, exc)
                    outcomes.append(
                        AutoReplyOutcome(
                            message_id=item.message_id,
                            thread_id=item.thread_id,
                            buyer_username=buyer,
                            rule_id=matched_rule.id,
                            status="error",
                            reason=exc.__class__.__name__,
                        )
                    )
                    continue

                outgoing_id = await self._record_sent(
                    account_id,
                    item,
                    matched_rule,
                    buyer_key=buyer_key,
                    buyer=buyer,
                    now=now,
                    account_username=account_username,
                    account_user_id=account_user_id,
                )
                outcomes.append(
                    AutoReplyOutcome(
                        message_id=item.message_id,
                        thread_id=item.thread_id,
                        buyer_username=buyer,
                        rule_id=matched_rule.id,
                        status="sent",
                        reason=f"outgoing:{outgoing_id}",
                    )
                )
        finally:
            if send_client_owned and send_client is not None:
                await send_client.aclose()

        return outcomes

    async def process_message(
        self,
        account_id: int,
        message_id: int,
        *,
        dry_run: bool = False,
        client=None,
    ) -> AutoReplyOutcome | None:
        """Обработать одно конкретное входящее сообщение (используется для точечных сценариев)."""
        outcomes = await self.process_pending(account_id, dry_run=dry_run, client=client)
        for outcome in outcomes:
            if outcome.message_id == message_id:
                return outcome
        return None

    async def _mark_processed(self, message_id: int) -> None:
        async with self._session_factory() as session:
            message = await session.get(ChatMessage, message_id)
            if message is not None:
                message.auto_reply_processed = True
                await session.commit()

    async def _check_cooldown(
        self, account_id: int, buyer_key: str, rule: _RuleSnapshot, now: datetime
    ) -> bool:
        if rule.cooldown_sec <= 0:
            return False
        async with self._session_factory() as session:
            cooldown = (
                await session.execute(
                    select(AutoReplyCooldown).where(
                        AutoReplyCooldown.account_id == account_id,
                        AutoReplyCooldown.buyer_username == buyer_key,
                        AutoReplyCooldown.rule_id == rule.id,
                    )
                )
            ).scalar_one_or_none()
        if cooldown is None:
            return False
        last = _as_utc(cooldown.last_replied_at)
        if last is None:
            return False
        return (now - last).total_seconds() < rule.cooldown_sec

    async def _record_cooldown_skip(
        self,
        account_id: int,
        item: _PendingMessage,
        rule: _RuleSnapshot,
        buyer_key: str,
    ) -> None:
        async with self._session_factory() as session:
            message = await session.get(ChatMessage, item.message_id)
            if message is not None:
                message.auto_reply_processed = True
            session.add(
                ActivityLog(
                    account_id=account_id,
                    level="INFO",
                    event_type="auto_reply_cooldown",
                    message=(
                        f"Автоответ пропущен по кулдауну для {buyer_key or 'покупателя'}"
                    ),
                    external_event_id=f"{item.fp_message_id}:{rule.id}:cooldown",
                    conversation_id=item.thread_chat_id,
                    buyer_id=item.thread_buyer_id,
                    details={
                        "rule_id": rule.id,
                        "rule_name": rule.name,
                        "message_id": item.fp_message_id,
                        "buyer_username": buyer_key or None,
                    },
                    is_read=True,
                )
            )
            await session.commit()

    async def _record_dry_run(
        self,
        account_id: int,
        item: _PendingMessage,
        rule: _RuleSnapshot,
        buyer: str,
    ) -> None:
        async with self._session_factory() as session:
            session.add(
                ActivityLog(
                    account_id=account_id,
                    level="INFO",
                    event_type="auto_reply_dry_run",
                    message=f"Dry-run автоответа для {buyer or 'покупателя'}",
                    external_event_id=f"{item.fp_message_id}:{rule.id}:dry_run",
                    conversation_id=item.thread_chat_id,
                    buyer_id=item.thread_buyer_id,
                    details={
                        "rule_id": rule.id,
                        "rule_name": rule.name,
                        "message_id": item.fp_message_id,
                        "buyer_username": buyer or None,
                        "dry_run": True,
                    },
                    is_read=True,
                )
            )
            await session.commit()

    async def _record_send_error(
        self,
        account_id: int,
        item: _PendingMessage,
        rule: _RuleSnapshot,
        exc: Exception,
    ) -> None:
        async with self._session_factory() as session:
            session.add(
                ActivityLog(
                    account_id=account_id,
                    level="ERROR",
                    event_type="auto_reply_error",
                    message=f"Ошибка отправки автоответа: {exc.__class__.__name__}",
                    external_event_id=f"{item.fp_message_id}:{rule.id}:error",
                    conversation_id=item.thread_chat_id,
                    buyer_id=item.thread_buyer_id,
                    details={
                        "rule_id": rule.id,
                        "message_id": item.fp_message_id,
                        "error_type": exc.__class__.__name__,
                    },
                    is_read=False,
                )
            )
            await session.commit()

    async def _record_sent(
        self,
        account_id: int,
        item: _PendingMessage,
        rule: _RuleSnapshot,
        *,
        buyer_key: str,
        buyer: str,
        now: datetime,
        account_username: str | None,
        account_user_id: str | None,
    ) -> int:
        async with self._session_factory() as session:
            message = await session.get(ChatMessage, item.message_id)
            if message is not None:
                message.auto_reply_processed = True
            thread = await session.get(ChatThread, item.thread_id)
            cooldown = (
                await session.execute(
                    select(AutoReplyCooldown).where(
                        AutoReplyCooldown.account_id == account_id,
                        AutoReplyCooldown.buyer_username == buyer_key,
                        AutoReplyCooldown.rule_id == rule.id,
                    )
                )
            ).scalar_one_or_none()
            if cooldown is None:
                session.add(
                    AutoReplyCooldown(
                        account_id=account_id,
                        buyer_username=buyer_key,
                        rule_id=rule.id,
                        last_replied_at=now,
                    )
                )
            else:
                cooldown.last_replied_at = now

            outgoing_id_local = f"auto-{account_id}-{item.message_id}-{rule.id}"
            outgoing = ChatMessage(
                account_id=account_id,
                thread_id=item.thread_id,
                fp_message_id=outgoing_id_local,
                author_username=account_username,
                author_id=account_user_id,
                text=rule.response_text,
                direction="outgoing",
                is_incoming=False,
                is_system=False,
                is_read=True,
                auto_reply_processed=True,
                sent_at=now,
            )
            session.add(outgoing)
            if thread is not None:
                thread.last_message_text = rule.response_text
                thread.last_message_at = now
            session.add(
                ActivityLog(
                    account_id=account_id,
                    level="INFO",
                    event_type="auto_reply_sent",
                    message=(
                        "Автоответ отправлен покупателю "
                        f"{buyer or item.thread_chat_id}"
                    ),
                    external_event_id=f"{item.fp_message_id}:{rule.id}",
                    conversation_id=item.thread_chat_id,
                    buyer_id=item.thread_buyer_id,
                    status="sent",
                    details={
                        "rule_id": rule.id,
                        "rule_name": rule.name,
                        "thread_id": item.thread_id,
                        "message_id": item.fp_message_id,
                        "buyer_username": buyer or None,
                    },
                    is_read=False,
                )
            )
            await session.commit()
            await session.flush()
            return int(outgoing.id)
