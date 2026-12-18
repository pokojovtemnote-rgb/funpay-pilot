from __future__ import annotations

import inspect
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from sqlalchemy import func, select, update

from app.core.models import (
    ActivityLog,
    AiSettings,
    AutoReplyCooldown,
    AutoReplyRule,
    ChatMessage,
    ChatThread,
    FpAccount,
    utcnow,
)
from app.funpay.client_factory import build_client_for_account
from app.funpay.delivery import DELIVERED_ITEM, stock_secrets
from app.funpay.order_context import buyer_orders
from app.funpay.exceptions import FunPayAuthError, FunPayError, FunPayRateLimitError

ClientProvider = Callable[[FpAccount], Any | Awaitable[Any]]


class OutdatedDraft(Exception):
    """The order changed since the draft was generated."""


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

    async def _changed_threads(self, account_id, shortcuts):
        """Trust only a last-message ID already imported for the same conversation."""
        markers = {str(c.last_message_id) for c in shortcuts if c.last_message_id}
        if not markers:
            return shortcuts
        async with self._session_factory() as session:
            known = set(await session.execute(
                select(ChatThread.chat_id, ChatThread.node, ChatThread.buyer_username,
                       ChatMessage.fp_message_id)
                .join(ChatMessage, ChatMessage.thread_id == ChatThread.id)
                .where(ChatThread.account_id == account_id, ChatThread.is_active.is_(True),
                       ChatMessage.account_id == account_id, ChatMessage.fp_message_id.in_(markers))
            ))
        return [
            c for c in shortcuts if not c.last_message_id or
            (str(c.chat_id), str(c.node), c.buyer_username, str(c.last_message_id)) not in known
        ]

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
            # Existing v1 accounts may have threads but no initialization flag.
            baseline = not account.chats_initialized and not await session.scalar(
                select(ChatThread.id).where(ChatThread.account_id == account_id).limit(1)
            )
            account_username = str(account.fp_username or "")
            account_user_id = str(account.fp_user_id) if account.fp_user_id else ""

        resolved_client, should_close = await self._resolve_client(account, client)
        try:
            shortcuts = await resolved_client.get_chat_threads()
            result = ChatSyncResult(threads_count=len(shortcuts))
            histories: dict[str, Any] = {}
            if fetch_histories:
                if not baseline:
                    shortcuts = await self._changed_threads(account_id, shortcuts)
                    if not shortcuts:
                        return result
                for shortcut in shortcuts:
                    chat_key = str(shortcut.chat_id)
                    history = await resolved_client.get_chat_history(chat_key)
                    if str(history.chat_id) != chat_key or any(
                        str(msg.chat_id) != chat_key for msg in history.messages
                    ):
                        raise FunPayError("Mismatched chat history")
                    # The history parser receives chat_key from the request. A
                    # redirect to another conversation can still echo that key.
                    if (shortcut.buyer_username and history.buyer_username
                            and shortcut.buyer_username.strip().casefold()
                            != history.buyer_username.strip().casefold()):
                        raise FunPayError("Mismatched chat buyer")
                    histories[chat_key] = history
        finally:
            if should_close and resolved_client is not None:
                await resolved_client.aclose()

        now = self._clock()
        new_message_objects: list[ChatMessage] = []

        async with self._session_factory() as session:
            goods = await stock_secrets(session, account_id)

            def redact(text):
                # FunPay echoes successful delivery messages in subsequent chat polls.
                for value in goods:
                    if value and value in text:
                        text = text.replace(value, DELIVERED_ITEM)
                return text

            # Only look up IDs on the pages we are about to import. Avoid
            # loading every message ever stored by a busy seller on each tick.
            remote_ids = [str(m.message_id) for h in histories.values() for m in h.messages]
            existing_ids = set()
            for offset in range(0, len(remote_ids), 800):
                existing_ids.update(await session.scalars(
                    select(ChatMessage.fp_message_id).where(
                        ChatMessage.account_id == account_id,
                        ChatMessage.fp_message_id.in_(remote_ids[offset:offset + 800]),
                    )
                ))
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
                engine_buyer_id = history.buyer_id if history else None
                node_parts = re.fullmatch(r"users-(\d+)-(\d+)", str(shortcut.node))
                if node_parts and account_user_id in node_parts.groups():
                    other = next((v for v in node_parts.groups() if v != account_user_id), None)
                    if engine_buyer_id and other and str(engine_buyer_id) != other:
                        raise FunPayError("Mismatched chat participant")
                    engine_buyer_id = other
                engine_buyer_id = engine_buyer_id or shortcut.buyer_id
                if engine_buyer_id == account_user_id:
                    engine_buyer_id = None
                if (thread and engine_buyer_id and thread.buyer_id
                        and thread.buyer_id not in (engine_buyer_id, account_user_id)):
                    raise FunPayError("Unexpected change of chat participant")
                if thread is None:
                    thread = ChatThread(
                        account_id=account_id,
                        chat_id=chat_key,
                        node=str(shortcut.node or chat_key),
                        buyer_username=engine_thread_name,
                        buyer_id=engine_buyer_id,
                        unread_count=0,
                        is_active=True,
                        last_message_text=redact(shortcut.last_message or "") or None,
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
                    safe_text = redact(remote_msg.text)
                    if direction == "outgoing" and not baseline:
                        # Bind the server echo to its local copy. Do not treat
                        # that echo as a new manual reply to later questions.
                        local = await session.scalar(select(ChatMessage).where(
                            ChatMessage.thread_id == thread.id,
                            ChatMessage.direction == "outgoing",
                            ChatMessage.text == safe_text,
                            ChatMessage.sent_at >= now - timedelta(days=1),
                            (ChatMessage.fp_message_id.startswith("manual-") |
                             ChatMessage.fp_message_id.startswith(f"auto-{account_id}-")),
                        ).order_by(ChatMessage.id).limit(1))
                        if local:
                            local.is_automatic = local.fp_message_id.startswith("auto-")
                            local.fp_message_id = fp_message_id
                            existing_ids.add(fp_message_id)
                            await session.flush()
                            continue
                    if direction == "outgoing" and not baseline and safe_text == remote_msg.text:
                        # The seller may have replied directly on FunPay while a
                        # draft was being prepared. Only consume earlier questions.
                        await session.flush()
                        await session.execute(update(ChatMessage).where(
                            ChatMessage.thread_id == thread.id,
                            ChatMessage.direction == "incoming",
                            ChatMessage.auto_reply_processed.is_(False),
                        ).values(auto_reply_processed=True))
                        thread.ai_draft = None
                        thread.ai_draft_meta = None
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
                        text=safe_text,
                        direction=direction,
                        is_incoming=is_incoming,
                        is_system=direction == "system",
                        is_read=not is_incoming or (baseline and not shortcut.unread),
                        auto_reply_processed=not is_incoming or baseline,
                        sent_at=None,
                    )
                    from app.funpay.knowledge import alert, blocked
                    if is_incoming and await blocked(session, account_id, thread.buyer_username):
                        thread.needs_human = message.auto_reply_processed = True
                        await alert(session, account_id, thread.buyer_username, "сообщение")
                    session.add(message)
                    existing_ids.add(fp_message_id)
                    new_message_objects.append(message)
                    result.new_messages_count += 1

                    if is_incoming and not message.is_read:
                        if not thread.needs_human:
                            thread.ai_draft = None
                            thread.ai_draft_meta = None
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
                    thread.last_message_text = message.text
                    thread.last_message_at = now

            if fetch_histories and not account.chats_initialized:
                # A successful empty import is a complete baseline, too.
                await session.execute(update(FpAccount).where(
                    FpAccount.id == account_id
                ).values(chats_initialized=True))
            await session.flush()
            result.new_message_ids = [int(msg.id) for msg in new_message_objects]
            await session.commit()

        return result

    async def send_reply(
        self, thread_id: int, text: str, *, client=None, account_id=None, automatic=False,
        reply_to_id: int | None = None, draft_ref: str | None = None,
    ) -> ChatMessage | None:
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
            incoming = (ChatMessage.thread_id == thread_id, ChatMessage.direction == "incoming",
                        ChatMessage.is_system.is_(False))
            latest = await session.scalar(select(func.max(ChatMessage.id)).where(*incoming)) or 0
            meta = thread.ai_draft_meta or {}
            if draft_ref and (draft_ref != meta.get("ref") or thread.ai_draft != reply_text):
                raise OutdatedDraft
            if thread.ai_draft == reply_text and meta:
                if "message_id" in meta and (meta["message_id"] or 0) != latest:
                    if automatic:
                        return None
                    raise OutdatedDraft
                if meta.get("order_id"):
                    cards = await buyer_orders(session, thread)
                    card = next((c for c in cards if c.id == meta["order_id"]), None)
                    if not card or card.revision() != meta["revision"]:
                        thread.ai_draft = None
                        thread.ai_draft_meta = None
                        await session.commit()
                        if automatic:
                            return None
                        raise OutdatedDraft
            if automatic:
                from app.funpay.knowledge import blocked, unsafe
                if thread.needs_human or unsafe(reply_text) or await blocked(session, account_id, thread.buyer_username):
                    return None
                enabled = await session.scalar(select(AiSettings.id).where(
                    AiSettings.account_id == account_id, AiSettings.enabled.is_(True),
                    AiSettings.auto_send.is_(True),
                ))
                if (not enabled or not account.is_active or not thread.is_active
                        or latest != reply_to_id or thread.ai_draft != reply_text):
                    return None
            else:
                # A seller taking over cancels pending automatic replies, even if
                # the network outcome of this manual attempt remains unknown.
                await session.execute(update(ChatMessage).where(
                    *incoming, ChatMessage.id <= latest, ChatMessage.auto_reply_processed.is_(False)
                ).values(auto_reply_processed=True))
                thread.ai_draft = None
                thread.ai_draft_meta = None
                await session.commit()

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
            prefix = f"auto-{account_id}-ai" if automatic else "manual"
            local_message_id = f"{prefix}-{uuid.uuid4().hex}"
            outgoing = ChatMessage(
                account_id=account_id,
                thread_id=thread.id,
                fp_message_id=local_message_id,
                is_automatic=automatic,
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

            # Do not consume messages received during the outbound request.
            await session.execute(update(ChatMessage).where(
                *incoming, ChatMessage.id <= latest, ChatMessage.is_read.is_(False)
            ).values(is_read=True))
            thread.unread_count = await session.scalar(select(func.count(ChatMessage.id)).where(
                *incoming, ChatMessage.is_read.is_(False),
            ))
            if not thread.unread_count:
                if thread.ai_draft == reply_text:
                    thread.ai_draft = None
                    thread.ai_draft_meta = None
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
                    event_type="ai_reply_sent" if automatic else "manual_reply_sent",
                    message=("Ответ ИИ" if automatic else "Ручной ответ")
                            + f" отправлен в чат ({thread.buyer_username or thread.chat_id})",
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

    @staticmethod
    def _match(rules, text):
        normalized = _normalize_text(text)
        for rule in rules:
            if not rule.response_text.strip():
                continue
            for keyword in rule.trigger_keywords:
                phrase = _normalize_text(keyword)
                if phrase and _phrase_matches(normalized, phrase):
                    return rule
        return None

    async def fallback_draft(self, account_id: int, thread_id: int, text: str) -> str | None:
        async with self._session_factory() as session:
            thread = await session.get(ChatThread, thread_id)
            if not thread or thread.account_id != account_id or thread.needs_human:
                return None
            rules = await session.scalars(select(AutoReplyRule).where(
                AutoReplyRule.account_id == account_id, AutoReplyRule.enabled.is_(True)
            ).order_by(AutoReplyRule.priority.desc(), AutoReplyRule.id))
            matched = self._match(rules, text)
        if matched and not await self._check_cooldown(
            account_id, thread.buyer_username or thread.chat_id, matched, self._clock()
        ):
            return matched.response_text.strip()
        return None

    async def process_pending(
        self,
        account_id: int,
        *,
        dry_run: bool = False,
        client=None,
    ) -> list[AutoReplyOutcome]:
        async with self._session_factory() as session:
            account = await session.get(FpAccount, account_id)
            if account is None or not account.is_active or await session.scalar(
                select(AiSettings.id).where(
                    AiSettings.account_id == account_id, AiSettings.enabled.is_(True)
                )
            ):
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
                        ChatThread.account_id == account_id,
                        ChatThread.is_active.is_(True),
                        ChatThread.needs_human.is_(False),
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
                matched_rule = self._match(rules, item.text)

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

                from app.funpay.knowledge import blocked as denied, unsafe
                async with self._session_factory() as db:
                    if await denied(db, account_id, buyer) or unsafe(matched_rule.response_text):
                        (await db.get(ChatThread, item.thread_id)).needs_human = True
                        await db.commit()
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
                # Claim before POST so another worker or a lost response cannot
                # cause a second send. A manual answer wins over a stale batch.
                async with self._session_factory() as session:
                    claim = await session.execute(update(ChatMessage).where(
                        ChatMessage.id == item.message_id,
                        ChatMessage.auto_reply_processed.is_(False),
                        select(ChatThread.id).where(
                            ChatThread.id == item.thread_id, ChatThread.is_active.is_(True),
                            ChatThread.needs_human.is_(False)
                        ).exists(),
                        ~select(AiSettings.id).where(
                            AiSettings.account_id == account_id, AiSettings.enabled.is_(True)
                        ).exists(),
                    ).values(auto_reply_processed=True))
                    if not claim.rowcount:
                        continue
                    await session.commit()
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
                is_automatic=True,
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
