"""Durable receipts for committed registrations. Never consumes accounts."""
from __future__ import annotations

import asyncio
import hashlib
import time
from html import escape
from typing import Any

from app.modules.service_controls import quiet_target
from app.modules.usage import run_usage_io


class GiftReceipts:
    def __init__(self, bot: Any):
        self.bot = bot
        self.db = bot._db
        self._lock = asyncio.Lock()

    def bot_id(self) -> str:
        return self.bot._token().split(':', 1)[0]

    def stage(self, conn: Any, admission: Any, member: dict, group_name: str,
              *, recipient_label: str | None = None) -> int | None:
        """Called inside the SAME transaction as binding + credential consumption."""
        if not admission:
            return None
        lottery = bool(getattr(admission, 'detail', {}).get('lottery_award'))
        grant = None
        if admission.via == 'admin' and admission.credential:
            grant = conn.execute('SELECT * FROM admin_grants WHERE tg_user_id=? AND gift_code=?',
                                 (admission.tg_user_id, admission.credential)).fetchone()
        cfg = self.bot._cfg()
        chat_id = str(cfg.get('registration_notify_chat_id') or '').strip()
        thread_id = cfg.get('registration_notify_thread_id')
        bot_id = self.bot_id()
        origin_message_id = 0
        grant_id = int(grant['id']) if grant else 0
        if not chat_id:
            if not grant or not grant['used_at'] or not grant['origin_chat_id']:
                return None
            chat_id = grant['origin_chat_id']
            thread_id = grant['origin_thread_id']
            bot_id = grant['origin_bot_id']
            origin_message_id = grant['origin_message_id']
        if quiet_target(chat_id):
            return None
        tg_id = str(admission.tg_user_id)
        expires = member.get('expires_at_effective', member.get('expires_at'))
        term = time.strftime('%Y-%m-%d 到期', time.localtime(expires)) if expires else '永久'
        label = escape(str(recipient_label).strip()) if str(recipient_label or '').strip() else f'TG {tg_id}'
        inviter = self._inviter_mention(conn, admission)
        body = (f'🎉 <a href="tg://user?id={tg_id}">{label}</a> 注册成功\n'
                + (f'🤝 邀请人：{inviter}\n' if inviter else '')
                # Lottery receipts confirm success without publishing login details.
                + (f'账号：<b>{escape(str(member["username"]))}</b>\n' if not lottery else '')
                + f'{escape(group_name)} · {term}')
        now = int(time.time())
        # Keep legacy gift keys stable; other channels have one receipt per
        # created account even when an invite permits several registrations.
        identity = (admission.credential if grant else
                    f'registration:{bot_id}:{member["emby_user_id"]}')
        key = hashlib.sha256(identity.encode()).hexdigest()
        conn.execute('INSERT INTO tg_gift_receipts(gift_key,grant_id,tg_user_id,emby_user_id,bot_id,chat_id,'
                     'origin_message_id,thread_id,body,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?) '
                     'ON CONFLICT(gift_key) DO NOTHING',
                     (key, grant_id, tg_id, member['emby_user_id'], bot_id,
                      chat_id, origin_message_id, thread_id, body, now, now))
        return int(conn.execute('SELECT id FROM tg_gift_receipts WHERE gift_key=?', (key,)).fetchone()[0])

    @staticmethod
    def _inviter_mention(conn: Any, admission: Any) -> str:
        """The inviter as a Telegram mention; empty when the invite has no Telegram-bound owner."""
        if admission.via != 'invite' or not admission.inviter_id:
            return ''
        row = conn.execute('SELECT tg_user_id,tg_username,tg_display_name FROM members WHERE emby_user_id=?',
                           (str(admission.inviter_id),)).fetchone()
        tg = str((row['tg_user_id'] if row else '') or '').strip()
        if not tg.isdecimal():
            return ''
        handle = str(row['tg_username'] or '').strip().lstrip('@')
        label = '@' + handle if handle else (str(row['tg_display_name'] or '').strip() or f'TG {tg}')
        return f'<a href="tg://user?id={tg}">{escape(label)}</a>'

    async def retry_menu(self, tg_id: str) -> list:
        row = await run_usage_io(self.db.one,
            "SELECT id FROM tg_gift_receipts WHERE tg_user_id=? AND bot_id=? AND status!='sent' ORDER BY id DESC LIMIT 1",
            (tg_id, self.bot_id()))
        if not row or not row.get('id'):
            return []
        return [[{'text': '重试群回执', 'callback_data': f'gift_receipt_retry:{row["id"]}'}]]

    async def _allowed_origin(self, chat_id: str) -> bool:
        allowed = self.bot._group_allowlist()
        if chat_id in allowed:
            return True
        if any(chat.startswith('@') for chat in allowed):
            chat = await self.bot._call('getChat', {'chat_id': chat_id}, timeout=15)
            return (isinstance(chat, dict) and str(chat.get('id')) == chat_id
                    and self.bot._group_chat_allowed(chat))
        return False

    async def deliver(self, receipt_id: int, *, retry_tg: str | None = None) -> dict | None:
        # Keep ownership until send + delivery-state persistence settle. A
        # shutdown cannot close SQLite while a worker is still recording success.
        task = asyncio.create_task(self._deliver(receipt_id, retry_tg=retry_tg))
        cancelled = None
        while True:
            try:
                result = await asyncio.shield(task)
                break
            except asyncio.CancelledError as exc:
                if task.cancelled():
                    raise
                cancelled = exc
        if cancelled is not None:
            raise cancelled
        return result

    async def _deliver(self, receipt_id: int, *, retry_tg: str | None) -> dict | None:
        async with self._lock:
            row = await run_usage_io(self.db.one, 'SELECT * FROM tg_gift_receipts WHERE id=?', (receipt_id,))
            if not row or row.get('bot_id') != self.bot_id():
                return None
            if retry_tg is not None and row['tg_user_id'] != retry_tg:
                return None
            if row['status'] == 'sent' or row['attempts'] >= 2:
                return row
            if row['status'] != 'pending' and (retry_tg is None or row['status'] != 'failed'):
                return row
            member = await run_usage_io(self.bot._member_for_chat, row['tg_user_id'])
            if (not member or str(member['emby_user_id']) != row['emby_user_id']
                    or not self.bot.enabled or not await self._allowed_origin(row['chat_id'])):
                await run_usage_io(self.db.execute,
                    "UPDATE tg_gift_receipts SET status='failed',last_error='binding_or_origin_unavailable',updated_at=? WHERE id=?",
                    (int(time.time()), receipt_id))
                return await run_usage_io(self.db.one, 'SELECT * FROM tg_gift_receipts WHERE id=?', (receipt_id,))
            changed = await run_usage_io(self.db.execute,
                "UPDATE tg_gift_receipts SET status='sending',attempts=attempts+1,updated_at=? WHERE id=? AND status=? AND attempts=?",
                (int(time.time()), receipt_id, row['status'], row['attempts']))
            if not changed:
                return None
            mid = None
            try:
                # New notice, not a reply to the potentially deleted gift card.
                # Explicit saved topic prevents leaking the private chat context.
                mid = await self.bot.send_message(row['chat_id'], row['body'], thread_id=row['thread_id'])
            except Exception:  # noqa: BLE001 - no transport/credential text in durable errors
                mid = None
            await run_usage_io(self.db.execute,
                'UPDATE tg_gift_receipts SET status=?,message_id=?,last_error=?,updated_at=? WHERE id=?',
                ('sent' if mid else 'failed', mid, '' if mid else 'telegram_delivery_unconfirmed', int(time.time()), receipt_id))
            return await run_usage_io(self.db.one, 'SELECT * FROM tg_gift_receipts WHERE id=?', (receipt_id,))

    async def recover(self) -> None:
        # A previous process may have sent before losing its acknowledgement.
        # Never automatically re-send that uncertain outcome after restart.
        await run_usage_io(self.db.execute,
            "UPDATE tg_gift_receipts SET status='failed',last_error='delivery_interrupted' WHERE bot_id=? AND status='sending'",
            (self.bot_id(),))
        await self.flush()

    async def flush(self) -> None:
        if not self.bot.enabled:
            return  # disabling the Bot is not a failed delivery attempt
        rows = await run_usage_io(self.db.query,
            "SELECT id FROM tg_gift_receipts WHERE bot_id=? AND status='pending' ORDER BY id LIMIT 50", (self.bot_id(),))
        for row in rows:
            await self.deliver(int(row['id']))

    async def run(self) -> None:
        try:
            await self.recover()
            while True:
                await asyncio.sleep(30)
                await self.flush()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - durable rows remain recoverable, expose worker failure
            self.bot._last_error = '注册群回执处理失败，请重启 Bot 或在私聊重试回执'
