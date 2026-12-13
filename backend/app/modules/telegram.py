"""Telegram bot: registration, account self-service and rankings.

The bot is the front door for new members. Someone who has never been here
registers in the chat and walks away with a working Emby account; someone who
already has one lands on their own status. The keyboard is chosen from that
state on every render, so neither audience is offered buttons that lead
nowhere.

Registration creates the Emby account directly. There is no code to copy from
a panel, because the chat itself already proves who is asking: the Telegram id
is the identity, and it is recorded as the owner at creation time. That leaves
one reviewed operation: moving an existing account to a different Telegram.
Old account claiming is retired. Reassignment requires password verification
in private plus an administrator's approval in the configured group.

Registration and reset passwords may be generated or privately chosen. Passwords supplied for reassignment
verification are never echoed, logged or persisted; input messages are removed.

Polling, not webhooks. A webhook needs a public HTTPS route into the panel;
long polling reaches out instead, so the panel stays reachable only from where
it already was.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import json
import re
import secrets
import string
import time
import unicodedata
from collections.abc import Awaitable, Callable
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any

import httpx

from app.core.cache import TTLCache
from app.core.errors import ConfigError, ConflictError
from app.modules import telegram_private
from app.modules.bot_accounts import AccountBotMixin
from app.modules.bot_activity import ActivityBotMixin, growth_line
from app.modules.bot_invites import InviteBotMixin
from app.modules.bot_member_card import MemberCardMixin
from app.modules.bot_packets import PacketBotMixin
from app.modules.bot_passwords import PasswordBotMixin, validate_password
from app.modules.bot_play import PLAY_CALLBACKS, PlayBotMixin
from app.modules.bot_rebinding import RebindBotMixin
from app.modules.bot_requests import RequestBotMixin
from app.modules.bot_views import (
    bandwidth_lines,
    duration,
    member_mention,
    poetry_line,
    quota_lines,
    short_label,
    watch_rank_mention,
)
from app.modules.command_cleanup import GroupCommandCleanupMixin, capture_response
from app.modules.economy_rules import BEIJING
from app.modules.game_ui import defer_ui, sync_game_commands
from app.modules.gift_receipts import GiftReceipts
from app.modules.group_membership import GroupMembership, GroupMembershipPlugin
from app.modules.group_points import CALLBACKS as GROUP_POINTS_CALLBACKS
from app.modules.group_points import GroupPointsBotMixin, GroupPointsError, reliable_user
from app.modules.groups import WHITELIST_GROUP_ID
from app.modules.member_rewards import RewardError, grant_reward
from app.modules.realm_icons import (
    PACK_URL,
    custom_emoji_id,
    strip_keyboard_emoji_ids,
    strip_tg_emoji_tags,
    tg_level_emoji,
    tg_realm_emoji,
)
from app.modules.rebinding import RebindingService
from app.modules.red_packets import CALLBACKS as PACKET_CALLBACKS
from app.modules.report_delivery import CALL_DELIVERY
from app.modules.report_delivery import failure as delivery_failure
from app.modules.requests import RequestError
from app.modules.service_controls import quiet_target, requests_paused
from app.modules.settings import parse_group_interaction_chats
from app.modules.shop import ShopError
from app.modules.stats import ranking_stamp

API_ROOT = "https://api.telegram.org"

# Telegram closes an idle long poll itself; this only has to be shorter than
# the client timeout so a hung socket is noticed rather than waited on forever.
POLL_TIMEOUT = 25
HTTP_TIMEOUT = POLL_TIMEOUT + 10
PLAYBACK_COUNT_TTL = 5.0  # same freshness window as the Web Emby sessions view
PLAYBACK_COUNT_TIMEOUT = 5.0

# A username has to survive being an Emby login and a path component.
USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{2,19}$")

# Invite codes are 8 characters, redeem cards 12. A guest who pastes one
# should not have to find the register button first.
CREDENTIAL_LENGTHS = {8, 12}

BACK_HOME: list[list[dict[str, str]]] = [
    [{"text": "◀ 首页 / 取消", "callback_data": "home"}],
]

_READ_ONLY_TG_METHODS = frozenset({
    "getUpdates", "getMe", "getChat", "getChatMember",
    "getChatAdministrators", "getUserProfilePhotos", "getFile", "getWebhookInfo",
})
_RETRYABLE_TRANSPORT_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.RemoteProtocolError,
    httpx.WriteError,
    httpx.PoolTimeout,
)


def _has_global_ipv6_route() -> bool:
    route_file = Path("/proc/net/ipv6_route")
    if not route_file.is_file():
        return True
    with contextlib.suppress(OSError):
        for line in route_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            cols = line.split()
            if len(cols) >= 10 and cols[0] == "0" * 32 and cols[1] == "00" and cols[9] != "lo":
                return True
    return False


def _extract_photo_file_id(result: dict[str, Any]) -> str:
    photos = result.get("photo")
    if isinstance(photos, list) and photos:
        last = photos[-1]
        if isinstance(last, dict) and last.get("file_id"):
            return str(last["file_id"])
    return ""


def device_display_row(device: dict[str, Any]) -> str:
    """Render one technical device identity without exposing its raw id."""
    name = escape(str(device.get("device_name") or device.get("client") or "未知设备"))
    client = str(device.get("client") or "").strip()
    version = str(device.get("app_version") or "").strip()
    software = escape(" ".join(value for value in (client, version) if value)
                      or "未知客户端")
    raw_id = str(device.get("device_id") or "")
    marker = hashlib.sha256(raw_id.encode()).hexdigest()[:6] if raw_id else "------"
    seen = device.get("last_seen_at")
    when = time.strftime("%m-%d %H:%M", time.localtime(seen)) if seen else "—"
    flag = "🚫 " if device.get("blocked") else ""
    return (f"{flag}<b>{name}</b> · {software} · <code>#{marker}</code>\n"
            f"最近活跃：{when}")


def looks_like_credential(raw: str) -> bool:
    """True when the text is the shape of an invite code or a card.

    This is a shape check, not a validity check: a mistyped code still looks
    like a code, and the registration service is what says so.
    """
    compact = "".join(ch for ch in str(raw or "").strip().upper() if ch.isalnum())
    return (len(compact) in CREDENTIAL_LENGTHS
            or (len(compact) == 16 and compact.upper().startswith("GIFT")))

# Registration conversation state is intentionally short-lived: an abandoned
# half-finished signup should not hold a slot or confuse the next /start.
PENDING_TTL = 600.0

REQUEST_KINDS = ("rebind",)

# Status marks for the member's own request list.
REQUEST_STATUS_ICONS = {
    "open": "🕓", "accepted": "✅", "rejected": "❌", "cancelled": "↩",
}

# Callbacks whose handler sends its own answerCallbackQuery, because it has
# something to say. Everything else is acked immediately.
SELF_ANSWERING_CALLBACKS = (
    "rq:", "req_claim:", "req_done:", "req_fail:", "tg_rebind_review:", "urank:", "urank_close", "ic:")

RANK_HELP = ('<b>榜单</b>\n'
             '<code>/rank</code> 昨日观影榜 · <code>/today</code> 今日观影榜\n'
             '<code>/rank 影片</code> 昨日影片榜 · <code>/today 影片</code> 今日影片榜\n'
             '<code>/rank 7</code> 近 7 天周榜')

ADMIN_HELP = """🛠 <b>管理员命令</b>

<b>查询</b>
<code>/kk TG数字ID或用户名</code> 查看账号；未注册可赠送开号
<code>/manage</code> 打开管理菜单
<code>/uploader</code> 或 <code>/req</code> 上片员求片工作台（接受即终结）

<b>用户组</b>
<code>/prouser TG数字ID或账号名</code> 直接授予白名单（亦可回复消息；保留账号状态）
<code>/revuser 用户</code> 移回默认组

<b>有效期</b>
<code>/renew 用户 天数</code> 续期
<code>/renewall 天数</code> 全员续期（需确认）

<b>积分与发放</b>
群内回复收款人本人消息：<code>/transfer 100</code> 或 <code>/转账 100</code>
核对收款人、金额、手续费与到账后，本人确认发放；仅TG群管理身份无奖励发放权限。
群内 <code>/红包 100 10</code> 发拼手气红包，<code>/红包 等额 100 10</code> 发等额红包。
<code>/score 用户 ±数量</code> 调整积分
<code>/scoreall 数量</code> 全员加分（需确认）
<code>/gift 用户 days|bandwidth|invite 数量</code> 直接发放
<code>/invite 用户 次数</code> 增加邀请名额

<b>账号</b>
<code>/rm 用户</code> 删号（默认只删本人；连带邀请人需单独确认）
<code>/code 套餐id 天数 数量 [links]</code> 生成卡密（links 附领取链接）
<code>/auth TelegramID</code> 预授权注册

<i>用户可写 Emby 用户名或 @Telegram 用户名。</i>"""


def _public_error(exc: Exception) -> str:
    from app.modules.member_ops import redact
    # Only domain refusals are user-facing. Unknown failures may embed raw
    # credentials, request bodies or local paths; keep their type, not text.
    detail = str(exc) if isinstance(exc, (ValueError, ShopError, RequestError)) else type(exc).__name__
    return escape(redact(detail))


def generate_password(length: int = 12) -> str:
    """Existing random-password strength, generated only after an explicit choice."""
    pool = string.ascii_letters + string.digits
    return "".join(secrets.choice(pool) for _ in range(length))


def _fmt_expiry(expires_at: int | None) -> str:
    if not expires_at:
        return "永久"
    left = expires_at - int(time.time())
    if left <= 0:
        return "已过期"
    days = left // 86400
    if days >= 3:
        return f"{days} 天后到期"
    if days >= 1:
        hours = (left % 86400) // 3600
        return f"{days} 天 {hours} 小时后到期" if hours else f"{days} 天后到期"
    hours = left // 3600
    return f"{hours} 小时后到期" if hours >= 1 else "不到 1 小时到期"


def _member_expiry_label(member: dict[str, Any]) -> str:
    if 'expires_at_effective' not in member and 'expires_at' not in member:
        return '暂不可用'
    return _fmt_expiry(member.get('expires_at_effective', member.get('expires_at')))


def _as_request_id(data: str) -> int:
    """Trailing id of a ``req_*:<id>`` callback. 0 when malformed."""
    _, _, tail = str(data or "").partition(":")
    return int(tail) if tail.isdigit() else 0


def _fmt_bytes(n: int | None) -> str:
    size = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _bar(percent: float | None, width: int = 10) -> str:
    if percent is None:
        return "░" * width
    pct = max(0.0, min(100.0, float(percent)))
    filled = round(pct / 100.0 * width)
    filled = max(0, min(width, filled))
    return "█" * filled + "░" * (width - filled)


RULES_TEXT = """📜 <b>使用准则</b>

· 账号仅限本人使用，禁止分享、转卖或公开线路
· 禁止用下载工具或多开设备占满带宽
· 求片前先搜索确认，不要重复提交
· 遵守账号的带宽和同时播放限制
· 遵守当地法律法规，片源仅供个人观看

发送 /start 回到菜单。"""

MEMBER_COMMANDS = {"start", "help", "me", "myinfo", "card", "rules", "rank", "today"}
GROUP_MEMBER_COMMANDS = ("start", "me", "myinfo", "card", "usage", "rank", "today", "rules", "help")
GROUP_ADMIN_COMMANDS = (
    "kk", "renew", "score", "prouser", "revuser", "rmemby", "rm",
)
ADMIN_TARGET_COMMANDS = {
    "kk", "renew", "score", "prouser", "revuser", "rm", "rmemby",
}
PRIVATE_ONLY_COMMANDS = {"register", "claim", "rebind", "resetpw"}
GROUP_BRIEF_TTL = 60.0
GROUP_ADMINS_TTL = 10.0
GROUP_TEMP_COMMANDS = {
    '/usage', '/me', '/myinfo', '/help', '/rules', '/start',
    '/register', '/claim', '/rebind', '/resetpw', '/requests', '/request', '/req', '/uploader', '/manage',
}

_SESSION: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "tg_session", default=None)
_THREAD: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "tg_thread", default=None)
_GROUP: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "tg_group", default=False)
_ACTOR: contextvars.ContextVar[str] = contextvars.ContextVar(
    "tg_actor", default="")
_CALL_ERROR: contextvars.ContextVar[str | None] = contextvars.ContextVar('tg_call_error', default=None)
_QUIET_CALL: contextvars.ContextVar[bool] = contextvars.ContextVar('tg_quiet_call', default=False)


class TelegramBot(MemberCardMixin, ActivityBotMixin, InviteBotMixin, GroupCommandCleanupMixin, AccountBotMixin, PasswordBotMixin, RequestBotMixin, RebindBotMixin, GroupPointsBotMixin, PacketBotMixin, PlayBotMixin):
    """Long-polling bot bound to the panel's member records."""

    def __init__(self, config_provider: Any, members: Any, emby: Any = None,
                 stats: Any = None, db: Any = None,
                 registration: Any = None, points: Any = None,
                 shop: Any = None, plugins: Any = None,
                 scheduler: Any = None, requests: Any = None,
                 tmdb: Any = None, groups: Any = None, *,
                 proxy_config_provider: Callable[[str], str] | None = None,
                 on_password_changed: Callable[[], None] | None = None,
                 on_member_changed: Callable[[str, int | None], Awaitable[dict[str, Any]]] | None = None) -> None:
        self._config = config_provider
        self._proxy_config = proxy_config_provider
        self._members = members
        self._emby = emby
        self._restrictions: Any = None  # shared manual/sanction service wired at startup
        self._online_plays_cache = TTLCache(ttl=PLAYBACK_COUNT_TTL, max_entries=1)
        self._emby_overview_cache = TTLCache(ttl=30.0, max_entries=4)
        self._stats = stats
        self._db = db
        self._rebinding = RebindingService(db) if db is not None else None
        self._registration = registration
        self._points = points
        self._shop = shop
        self._inventory = None
        self._titles = None
        self._lottery = None
        # The registry, not the plugins themselves: whether a feature is on is
        # an operator decision that can change between two taps of the same
        # keyboard, so it is read at render time rather than captured here.
        self._plugins = plugins
        self._scheduler = scheduler
        self._requests = requests
        self._tmdb = tmdb
        self._groups = groups
        self._on_password_changed = on_password_changed
        self._on_member_changed = on_member_changed
        self._offset = 0
        self._task: asyncio.Task | None = None
        self._last_error = ""
        self._last_poll_at = 0.0
        self._started_at = 0.0
        # chat id -> what the bot is waiting for, with a deadline
        self._pending: dict[str, tuple[str, float, dict[str, Any]]] = {}
        # Only a recipient's gift-registration intent may survive membership
        # guidance. Never save/replay an administrative action through the gate.
        self._gift_claims: dict[tuple[str, int], tuple[float, str, str]] = {}
        # chat id -> the one panel message this conversation is editing.
        # A request that keeps adding replies is what made 求片 feel messy.
        self._panel: dict[str, int] = {}
        # Physical message + generation: refreshing one actor's card cannot
        # let an older timer expire a new card (or a different topic/actor).
        self._brief_cleanups: dict[tuple[str, int], tuple[object, asyncio.Task]] = {}
        self._photo_panels: set[tuple[str, int]] = set()
        # Today's pager reuses the exact snapshot already drawn on its poster.
        self._today_rank_boards: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}
        # Only interactive panels may be cleaned up, never unrelated notices.
        self._menu_panel: dict[str, int] = {}
        self._chat_commands: dict[str, tuple] = {}
        self._chat_commands_games: dict[str, frozenset[str] | None] = {}
        self._card_actor: dict[str, str] = {}
        self._group_admins: dict[int, tuple[float, list[dict[str, Any]]]] = {}
        # Target selection outlives a prompt, but belongs to one message and
        # one verified operator; it is never inferred from the last /kk.
        self._admin_panels: dict[tuple[str, int], dict[str, Any]] = {}
        self._retired_panels: dict[tuple[str, int], float] = {}
        self._installed_group_chats: set[str] = set()
        self._active_bot_id = self._token().split(":", 1)[0]
        self._bot_username = ""
        self._commands_installed = False
        self._commands_game_state: frozenset[str] | None = None
        # One client, reused. Opening TLS to api.telegram.org from this host
        # costs a few hundred milliseconds on a good day and a few seconds on a
        # bad one; a tap that answers the callback and then edits the message
        # used to pay that twice, every time.
        self._http: httpx.AsyncClient | None = None
        self._http_token = ""
        self._logo_photo_cache: dict[str, str] = {}
        self._last_chat_mid: dict[str, int] = {}
        self._tg_profiles: dict[str, dict[str, str]] = {}
        self._tg_profile_until: dict[str, float] = {}
        self._job_progress: dict[str, tuple[str, int]] = {}
        self._http_loop: asyncio.AbstractEventLoop | None = None
        self._in_flight: set[asyncio.Task] = set()
        self._chat_locks: dict[str, asyncio.Lock] = {}
        self._command_sync_locks: dict[str, asyncio.Lock] = {}
        self._registration_lock = asyncio.Lock()
        self._gift_receipts = GiftReceipts(self) if db is not None and registration is not None else None
        self.membership = GroupMembership(self)

    def bind_plugins(self, registry: Any) -> None:
        """Late-bind the plugin registry.

        The bot is constructed before the plugins are registered -- they take
        it as a context member so they can message people -- so the dependency
        runs both ways and one of them has to be attached afterwards.
        """
        self._plugins = registry
        if registry.get('group_membership') is None:
            registry.register(GroupMembershipPlugin(self.membership, registry))

    async def _after_member_change(self, before: dict[str, Any]) -> str:
        """Report remote uncertainty without undoing a committed local grant."""
        if self._on_member_changed is None:
            return ''
        try:
            result = await self._on_member_changed(
                str(before['emby_user_id']), before.get('bandwidth_limit_kbps'))
            if result.get('ok') is not False and result.get('remote_ok') is not False:
                return ''
        except Exception:  # noqa: BLE001 - never expose callback/adapter exception bodies
            self._last_error = '成员权益已更新，远端同步未确认'
        return '\n⚠ 本地已更新，远端未确认，请管理员重试同步。'

    # -- config ---------------------------------------------------------------

    def _cfg(self) -> dict[str, Any]:
        return self._config() or {}

    def _token(self) -> str:
        return str(self._cfg().get("bot_token") or "").strip()

    @property
    def enabled(self) -> bool:
        return bool(self._cfg().get("enabled")) and bool(self._token())

    def status(self) -> dict[str, Any]:
        return {
            "running": bool(self._task and not self._task.done()),
            "enabled": self.enabled,
            "last_poll_at": int(self._last_poll_at) or None,
            "last_error": self._last_error,
            "pending_conversations": len(self._pending),
            "started_at": int(self._started_at) or None,
        }

    # -- transport ------------------------------------------------------------

    async def _close_http(self) -> None:
        client = self._http
        self._http = None
        self._http_token = ""
        self._http_loop = None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.aclose()

    async def _client(self) -> httpx.AsyncClient | None:
        """Keep-alive client for api.telegram.org, recreated if the token changes."""
        self._check_bot_identity()
        token = self._token()
        if not token:
            await self._close_http()
            return None
        loop = asyncio.get_running_loop()
        if (self._http is None or self._http_token != token
                or self._http_loop is not loop):
            await self._close_http()
            local_addr = None if _has_global_ipv6_route() else "0.0.0.0"
            transport = httpx.AsyncHTTPTransport(local_address=local_addr, retries=1)
            self._http = httpx.AsyncClient(
                transport=transport,
                timeout=httpx.Timeout(HTTP_TIMEOUT, connect=10.0),
                limits=httpx.Limits(max_keepalive_connections=8, max_connections=16),
            )
            self._http_token = token
            self._http_loop = loop
        return self._http

    def _record_call_error(self, error: str) -> None:
        _CALL_ERROR.set(error)
        if not _QUIET_CALL.get():
            self._last_error = error

    async def _lottery_pin_cleanup(self, message: dict[str, Any]) -> None:
        """Best-effort removal of the service message for a lottery's silent pin.

        Only the Bot's own pin of a launch notice recorded by the lottery; a
        missing delete right simply leaves the service message. Never raises.
        """
        lottery = self._lottery
        sender = message.get('from') or {}
        pinned = (message.get('pinned_message') or {}).get('message_id')
        chat_id = (message.get('chat') or {}).get('id')
        bot_id = self._token().split(':', 1)[0]
        if (lottery is None or not bot_id or str(sender.get('id') or '') != bot_id
                or type(pinned) is not int or not chat_id):
            return
        with contextlib.suppress(Exception):
            if lottery.pinned_by_lottery(chat_id, pinned):
                await self._delete_trigger_command(chat_id, message.get('message_id'))

    async def _delete_trigger_command(self, chat_id: Any, message_id: Any) -> bool:
        if not isinstance(message_id, int) or isinstance(message_id, bool) or message_id <= 0:
            return False
        # Best-effort housekeeping must neither publish noise nor overwrite
        # another task's operational error (even when Telegram denies deletion).
        token = _QUIET_CALL.set(True)
        error_token = _CALL_ERROR.set(None)
        delivery_token = CALL_DELIVERY.set(None)
        try:
            with contextlib.suppress(Exception):
                return await self._call('deleteMessage', {'chat_id': chat_id, 'message_id': message_id}, timeout=10) is True
        finally:
            CALL_DELIVERY.reset(delivery_token)
            _CALL_ERROR.reset(error_token)
            _QUIET_CALL.reset(token)
        return False

    def _quiet_post(self, method: str, payload: dict[str, Any] | None) -> bool:
        chat = (payload or {}).get('chat_id')
        if not method.startswith(('send', 'copyMessage', 'forwardMessage')) or not quiet_target(chat):
            return False
        # A reply belongs to the group that issued the command, not any other group.
        return not (_GROUP.get() and _SESSION.get() and self._in_bound_chat(chat))

    async def _call(self, method: str, payload: dict[str, Any] | None = None,
                    timeout: float = 20) -> Any:
        _CALL_ERROR.set('')
        CALL_DELIVERY.set(None)
        if self._quiet_post(method, payload):
            return None
        auth_part = self._token()
        if not auth_part:
            return None
        url = f"{API_ROOT}/bot{auth_part}/{method}"
        retryable = (
            _RETRYABLE_TRANSPORT_ERRORS + (httpx.ReadError, httpx.ReadTimeout)
            if method in _READ_ONLY_TG_METHODS
            else _RETRYABLE_TRANSPORT_ERRORS
        )
        body: Any = None
        for attempt in range(2):
            client = await self._client()
            if client is None:
                return None
            try:
                r = await client.post(url, json=payload or {}, timeout=timeout)
                body = r.json()
                break
            except Exception as exc:  # noqa: BLE001 - surfaced through status
                if attempt == 0 and isinstance(exc, retryable):
                    await self._close_http()
                    continue
                # The token is in the URL, so raw exception text is not safe to keep.
                CALL_DELIVERY.set(delivery_failure(exc=exc))
                self._record_call_error(f"{type(exc).__name__}: 请求失败")
                return None
        if not isinstance(body, dict):
            CALL_DELIVERY.set(delivery_failure())
            self._record_call_error('Telegram 返回格式无效')
            return None
        if not body.get("ok"):
            desc = str(body.get("description") or "Telegram 拒绝了请求")
            has_custom_text = isinstance(payload, dict) and any(
                "<tg-emoji" in str(payload.get(k) or "") for k in ("text", "caption")
            )
            has_custom_btn = isinstance(payload, dict) and "icon_custom_emoji_id" in json.dumps(
                payload.get("reply_markup") or {}, ensure_ascii=False
            )
            if (
                method in ("sendMessage", "editMessageText", "sendPhoto", "editMessageCaption")
                and (has_custom_text or has_custom_btn)
                and any(w in desc.lower() for w in ("custom emoji", "tg-emoji", "emoji", "entity", "button_icon"))
            ):
                fallback_payload = dict(payload)
                for k in ("text", "caption"):
                    if isinstance(fallback_payload.get(k), str) and "<tg-emoji" in fallback_payload[k]:
                        fallback_payload[k] = strip_tg_emoji_tags(fallback_payload[k])
                if has_custom_btn:
                    fallback_payload["reply_markup"] = strip_keyboard_emoji_ids(fallback_payload.get("reply_markup"))
                with contextlib.suppress(Exception):
                    client = await self._client()
                    if client is not None:
                        r2 = await client.post(url, json=fallback_payload, timeout=timeout)
                        body2 = r2.json()
                        if isinstance(body2, dict) and body2.get("ok"):
                            self._record_call_error('')
                            capture_response(method, fallback_payload, body2.get('result'))
                            return body2.get("result")
            CALL_DELIVERY.set(delivery_failure(body))
            from app.modules.member_ops import redact
            self._record_call_error(redact(desc.replace(auth_part, '***')))
            return None
        self._record_call_error('')
        capture_response(method, payload or {}, body.get('result'))
        return body.get("result")

    async def _call_multipart(self, method: str, fields: dict[str, Any],
                               files: dict[str, tuple[str, bytes, str]],
                               timeout: float = 40) -> Any:
        _CALL_ERROR.set('')
        CALL_DELIVERY.set(None)
        if self._quiet_post(method, fields):
            return None
        auth_part = self._token()
        if not auth_part:
            return None
        url = f"{API_ROOT}/bot{auth_part}/{method}"
        payload = dict(fields)
        if isinstance(payload.get("reply_markup"), (dict, list)):
            payload["reply_markup"] = json.dumps(payload["reply_markup"], ensure_ascii=False)
        chat_id = payload.get("chat_id")
        thread = _THREAD.get() if chat_id is not None and self._in_bound_chat(chat_id) else None
        if thread:
            payload["message_thread_id"] = thread
        body: Any = None
        for attempt in range(2):
            client = await self._client()
            if client is None:
                return None
            try:
                r = await client.post(url, data=payload, files=files, timeout=timeout)
                body = r.json()
                break
            except Exception as exc:  # noqa: BLE001 - token lives in the URL
                if attempt == 0 and isinstance(exc, _RETRYABLE_TRANSPORT_ERRORS):
                    await self._close_http()
                    continue
                CALL_DELIVERY.set(delivery_failure(exc=exc))
                self._record_call_error(f"{type(exc).__name__}: 请求失败")
                return None
        if not isinstance(body, dict) or not body.get("ok"):
            CALL_DELIVERY.set(delivery_failure(body))
            from app.modules.member_ops import redact
            description = body.get("description") if isinstance(body, dict) else None
            self._record_call_error(redact(str(description or "Telegram 拒绝了请求").replace(auth_part, '***')))
            return None
        self._record_call_error('')
        capture_response(method, fields, body.get('result'))
        return body.get("result")

    async def verify(self) -> dict[str, Any]:
        """Check the credential by asking who the bot is. Never echoes it."""
        me = await self._call("getMe", timeout=15)
        if not me:
            return {"ok": False, "error": self._last_error or "无法连接 Telegram"}
        self._bot_username = str(me.get("username") or "")
        await self._install_commands()
        return {"ok": True, "username": self._bot_username,
                "name": me.get("first_name", ""), "id": me.get("id")}

    _GAME_COMMAND_PLUGINS = ("dice", "blackwhite", "niuniu", "pk", "game_center")

    @staticmethod
    def _command_list(admin: bool = False, *, group: bool = False,
                      game_plugins: set[str] | frozenset[str] | None = None
                      ) -> list[dict[str, str]]:
        enabled_games = (
            set(TelegramBot._GAME_COMMAND_PLUGINS)
            if game_plugins is None
            else set(game_plugins)
        )
        commands = [
            {"command": "start", "description": "打开私聊" if group else "打开菜单"},
            {"command": "me", "description": "我的简卡" if group else "我的账号"},
            {"command": "card", "description": "亮出我的仙道铭牌"},
            {"command": "checkin", "description": "每日签到领积分"},
            {"command": "usage", "description": "权益与观看时长"},
        ]
        if not group:
            if not requests_paused():
                commands.append({"command": "requests", "description": "求片中心·搜索与提交"})
            commands.append({"command": "rebind", "description": "Telegram 换绑申请"})
        commands += [
            {"command": "pointsrank", "description": "积分排行榜·可用积分"},
            {"command": "rank", "description": "昨日观看榜·加 影片 查电影/剧集"},
            {"command": "today", "description": "今日观看榜·截至当前"},
            {"command": "transfer", "description": "[admin] 回复消息发放积分" if group and admin else "积分转账·扣本人余额"},
        ]
        if group:
            commands.append({"command": "redpacket", "description": "积分红包·模式/金额/份数"})
        if enabled_games:
            games_desc = (
                "一起玩 · 坐庄请发 /猜大小 庄本"
                if "dice" in enabled_games
                else "一起玩 · 查看已开放玩法"
            )
            commands.append({"command": "games", "description": games_desc})
        if group:
            if "blackwhite" in enabled_games:
                commands.append({"command": "blackwhite", "description": "黑白板·五人同注"})
            if "niuniu" in enabled_games:
                commands.append({"command": "niuniu", "description": "牛牛·五张定胜负"})
            if "pk" in enabled_games:
                commands += [
                    {"command": "pk", "description": "骰子PK·回复对方 /pk 积分"},
                    {"command": "pkrank", "description": "PK榜·连胜与胜场"},
                    {"command": "pkme", "description": "我的PK战绩"},
                ]
        commands += [
            {"command": "help", "description": "命令与使用说明"},
            {"command": "rules", "description": "行为准则"},
        ]
        if admin:
            if not group:
                commands.append({"command": "manage", "description": "[admin] 用户管理菜单"})
            commands += [
                {"command": "kk", "description": "[admin] 查用户／赠送开号"},
                {"command": "renew", "description": "[admin] 用户续期"},
                {"command": "score", "description": "[admin] 调整用户积分"},
                {"command": "prouser", "description": "[admin] 授予白名单"},
                {"command": "revuser", "description": "[admin] 移回默认组"},
                {"command": "rmemby", "description": "[admin] 删除账号"},
            ]
            if not group:
                commands += [
                    {"command": "renewall", "description": "[admin] 全员续期·需确认"},
                    {"command": "scoreall", "description": "[admin] 全员加分·需确认"},
                    {"command": "gift", "description": "[admin] 发放账号权益"},
                    {"command": "invite", "description": "[admin] 增加邀请名额"},
                    {"command": "code", "description": "[admin] 生成卡密"},
                    {"command": "auth", "description": "[admin] 预授权注册"},
                ]
        return commands

    def _enabled_game_plugins(self) -> frozenset[str] | None:
        if self._plugins is None:
            return None
        return frozenset(pid for pid in self._GAME_COMMAND_PLUGINS if self._plugin_on(pid))

    def _active_commands(self, admin: bool = False, *, group: bool = False
                         ) -> list[dict[str, str]]:
        return self._command_list(admin, group=group, game_plugins=self._enabled_game_plugins())

    def invalidate_commands(self) -> None:
        """Force command scopes to be rewritten on the next poll or verify."""
        self._commands_installed = False
        self._commands_game_state = None
        self._chat_commands.clear()
        self._chat_commands_games.clear()

    async def _sync_chat_commands(self, chat_id: Any, tg_user_id: str,
                                  language: str = "", *, group: bool = False
                                  ) -> None:
        """Replace known language overrides too: they outrank the fallback menu."""
        admin = self.is_admin(self._member_for_chat(tg_user_id))
        lang = str(language).lower().split("-", 1)[0].split("_", 1)[0]
        lang = lang if re.fullmatch(r"[a-z]{2}", lang) else ""
        game_state = self._enabled_game_plugins()
        if group:
            if not self._group_chat_allowed({"id": chat_id}):
                return
            chat_key = f"gchat:{chat_id}"
            chat_state = ("group-chat", lang)
            if (self._chat_commands.get(chat_key) != chat_state
                    or self._chat_commands_games.get(chat_key) != game_state):
                for code in dict.fromkeys(["", "zh", "en", lang]):
                    result = await self._call("setMyCommands", {
                        "scope": {"type": "chat", "chat_id": chat_id},
                        "language_code": code,
                        "commands": self._active_commands(False, group=True),
                    }, timeout=15)
                    if result is not True:
                        return
                self._chat_commands[chat_key] = chat_state
                self._chat_commands_games[chat_key] = game_state
            member_state = ("group-member", admin, lang)
            member_key = f"gmember:{chat_id}:{tg_user_id}"
            if (self._chat_commands.get(member_key) == member_state
                    and self._chat_commands_games.get(member_key) == game_state):
                return
            scope = {"type": "chat_member", "chat_id": chat_id,
                     "user_id": int(tg_user_id) if str(tg_user_id).lstrip("-").isdigit()
                     else tg_user_id}
            commands = self._active_commands(admin, group=True)
            for code in dict.fromkeys(["", "zh", "en", lang]):
                result = await self._call("setMyCommands", {
                    "scope": scope, "language_code": code, "commands": commands,
                }, timeout=15)
                if result is not True:
                    return
            self._chat_commands[member_key] = member_state
            self._chat_commands_games[member_key] = game_state
            return
        chat_key = str(chat_id)
        state = (admin, lang)
        if (self._chat_commands.get(chat_key) == state
                and self._chat_commands_games.get(chat_key) == game_state):
            return
        for code in dict.fromkeys(["", "zh", "en", lang]):
            result = await self._call("setMyCommands", {
                "scope": {"type": "chat", "chat_id": chat_id},
                "language_code": code, "commands": self._active_commands(admin),
            }, timeout=15)
            if result is not True:
                return  # retry on the next update; don't cache a failed write
        self._chat_commands[chat_key] = state
        self._chat_commands_games[chat_key] = game_state

    async def _delete_command_scope(self, scope: dict[str, Any],
                                    language: str = "") -> None:
        await self._call("deleteMyCommands", {
            "scope": scope, "language_code": language,
        }, timeout=15)

    async def _install_commands(self) -> None:
        """Install private defaults, allowed-group menus, and drop stale scopes."""
        game_state = self._enabled_game_plugins()
        if (self._commands_installed and self._commands_game_state == game_state) or not self._token():
            return
        for scope in (
            {"type": "default"},
            {"type": "all_private_chats"},
            {"type": "all_group_chats"},
            {"type": "all_chat_administrators"},
        ):
            for lang in ("zh", "en"):
                await self._delete_command_scope(scope, lang)
        await self._delete_command_scope({"type": "all_chat_administrators"})
        await self._delete_command_scope({"type": "all_group_chats"})
        private_commands = self._active_commands()
        result = await self._call("setMyCommands", {
            "commands": private_commands,
        }, timeout=15)
        if result is not True:
            return
        private = await self._call("setMyCommands", {
            "scope": {"type": "all_private_chats"},
            "commands": private_commands,
        }, timeout=15)
        if private is not True:
            return
        wanted = {c for c in self._group_allowlist() if re.fullmatch(r"-?\d+", c)}
        for stale in self._installed_group_chats - wanted:
            for lang in ("", "zh", "en"):
                await self._delete_command_scope({"type": "chat", "chat_id": stale}, lang)
                await self._delete_command_scope(
                    {"type": "chat", "chat_id": int(stale)}, lang)
        group_commands = self._active_commands(False, group=True)
        for chat_id in wanted:
            for lang in ("", "zh", "en"):
                scoped = await self._call("setMyCommands", {
                    "scope": {"type": "chat", "chat_id": int(chat_id)},
                    "language_code": lang,
                    "commands": group_commands,
                }, timeout=15)
                if scoped is not True:
                    return
        self._installed_group_chats = wanted
        self._commands_game_state = game_state
        self._commands_installed = True

    def _check_bot_identity(self) -> None:
        bot_id = self._token().split(":", 1)[0]
        if bot_id != self._active_bot_id:
            self._active_bot_id = bot_id
            self._offset = 0
            self._panel.clear()
            self._photo_panels.clear()
            self._today_rank_boards.clear()
            self._menu_panel.clear()
            self._pending.clear()
            self._gift_claims.clear()
            self._chat_commands.clear()
            self._chat_commands_games.clear()
            self._card_actor.clear()
            self._group_admins.clear()
            self._admin_panels.clear()
            self._retired_panels.clear()
            self._installed_group_chats.clear()
            self._logo_photo_cache.clear()
            self._last_chat_mid.clear()
            self._commands_installed = False
            self._commands_game_state = None
            self._bot_username = ""

    async def _ensure_identity(self) -> None:
        self._check_bot_identity()
        if (self._bot_username and self._commands_installed
                and self._commands_game_state == self._enabled_game_plugins()):
            return
        me = await self._call("getMe", timeout=15)
        if not me:
            return
        self._bot_username = str(me.get("username") or "")
        await self._install_commands()

    def _start_link(self, code: str) -> str:
        """t.me deep link that lands a guest on this code. Empty if unknown."""
        user = self._bot_username
        compact = "".join(ch for ch in str(code or "").strip() if ch.isalnum())
        if not user or not compact:
            return ""
        return f"https://t.me/{user}?start={compact}"

    def _private_link(self, payload: str = "") -> str:
        user = self._bot_username
        if not user:
            return ""
        if payload:
            return f"https://t.me/{user}?start={payload}"
        return f"https://t.me/{user}"

    def _pkey(self, chat_id: Any) -> str:
        session = _SESSION.get()
        if session and (session == str(chat_id) or session.startswith(f'g:{chat_id}:')):
            return session
        return str(chat_id)

    def _in_bound_chat(self, chat_id: Any) -> bool:
        return _SESSION.get() is None or self._pkey(chat_id) == _SESSION.get()

    @staticmethod
    def _session_key(chat_id: Any, actor_id: Any, *, group: bool,
                     thread_id: int | None = None) -> str:
        if not group:
            return str(chat_id)
        return f"g:{chat_id}:{thread_id or 0}:{actor_id}"

    @contextlib.contextmanager
    def _bind_session(self, chat_id: Any, actor_id: Any, *, group: bool = False,
                      thread_id: int | None = None):
        session = self._session_key(chat_id, actor_id, group=group,
                                    thread_id=thread_id)
        t_session = _SESSION.set(session)
        t_thread = _THREAD.set(thread_id if group else None)
        t_group = _GROUP.set(group)
        t_actor = _ACTOR.set(str(actor_id or ""))
        try:
            yield session
        finally:
            _SESSION.reset(t_session)
            _THREAD.reset(t_thread)
            _GROUP.reset(t_group)
            _ACTOR.reset(t_actor)

    def _group_allowlist(self) -> list[str]:
        try:
            return parse_group_interaction_chats(
                self._cfg().get("group_interaction_chats"))
        except ConfigError:
            return []

    def _group_chat_allowed(self, chat: dict[str, Any] | None) -> bool:
        allow = self._group_allowlist()
        if not allow:
            return False
        chat = chat or {}
        cid = str(chat.get("id") or "").strip()
        username = str(chat.get("username") or "").strip().lstrip("@")
        tokens = {cid}
        if re.fullmatch(r"-?\d+", cid):
            tokens.add(str(int(cid)))
        if username:
            tokens.add("@" + username)
        return any(token in allow for token in tokens if token)

    @staticmethod
    def _is_group_chat(message: dict[str, Any] | None) -> bool:
        kind = str(((message or {}).get("chat") or {}).get("type") or "private")
        return kind in ("group", "supergroup")

    @staticmethod
    def _thread_id(message: dict[str, Any] | None) -> int | None:
        message = message or {}
        # Reply chains can carry message_thread_id without being a forum
        # topic; it may differ or disappear on the Bot's callback message.
        # Only actual topics define a separate management session/routing scope.
        if not message.get("is_topic_message"):
            return None
        raw = message.get("message_thread_id")
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None
        return value or None

    def _addressed_to_other_bot(self, text: str) -> bool:
        first = (text or "").split(None, 1)[0] if text else ""
        if not first.startswith("/") or "@" not in first:
            return False
        mentioned = first.split("@", 1)[1].strip().lower()
        if not mentioned:
            return False
        mine = (self._bot_username or "").lower()
        return bool(mine) and mentioned != mine

    @staticmethod
    def _anonymous_sender(message: dict[str, Any] | None) -> bool:
        message = message or {}
        if message.get("sender_chat"):
            return True
        sender = message.get("from") or {}
        return bool(sender.get("is_bot") and str(sender.get("username") or "").lower() == "groupanonymousbot")

    async def _unmask_anonymous_admin(self, message: dict[str, Any]) -> dict[str, Any]:
        """Attribute an anonymous admin's own message to the one admin it can be.

        Telegram only reveals the custom title (author_signature). The sender is
        known only when exactly one anonymous admin of this group currently has
        that title; otherwise the message stays anonymous. Reply targets are
        never unmasked: that would let anyone expose an anonymous admin.
        """
        chat = message.get("chat") or {}
        sender = message.get("sender_chat") or {}
        origin = message.get("from") or {}
        cid = chat.get("id")
        if (chat.get("type") not in ("group", "supergroup") or type(cid) is not int
                or sender.get("id") != cid or message.get("is_automatic_forward")
                or origin.get("is_bot") is not True
                or str(origin.get("username") or "").lower() != "groupanonymousbot"
                or not self._group_chat_allowed(chat)):
            return message
        cached = self._group_admins.get(cid)
        if cached and cached[0] > time.monotonic():
            admins = cached[1]
        else:
            result = await self._call("getChatAdministrators", {"chat_id": cid}, timeout=10)
            if not isinstance(result, list):
                return message
            admins = [row for row in result if isinstance(row, dict)]
            self._group_admins[cid] = (time.monotonic() + GROUP_ADMINS_TTL, admins)
        title = str(message.get("author_signature") or "")
        matches = [
            row["user"] for row in admins
            if row.get("is_anonymous") is True and isinstance(row.get("user"), dict)
            and row["user"].get("is_bot") is False
            and type(row["user"].get("id")) is int and row["user"]["id"] > 0
            and str(row.get("custom_title") or "") == title
        ]
        if len(matches) != 1:
            return message
        unmasked = {key: value for key, value in message.items() if key != "sender_chat"}
        unmasked["from"] = dict(matches[0])
        return unmasked

    def _remember_card_actor(self, chat_id: Any, message_id: Any) -> None:
        actor = _ACTOR.get()
        if not actor or not message_id or not _GROUP.get() or not self._in_bound_chat(chat_id):
            return
        try:
            self._card_actor[f"{chat_id}:{int(message_id)}"] = str(actor)
        except (TypeError, ValueError):
            return

    def _card_owner(self, chat_id: Any, message_id: Any) -> str | None:
        try:
            return self._card_actor.get(f"{chat_id}:{int(message_id)}")
        except (TypeError, ValueError):
            return None

    def _touch_panel(self, chat_id: Any, message_id: Any) -> None:
        if chat_id is None or not message_id or not self._in_bound_chat(chat_id):
            return
        try:
            self._panel[self._pkey(chat_id)] = int(message_id)
        except (TypeError, ValueError):
            return
        self._remember_card_actor(chat_id, message_id)

    def _menu_key(self, chat_id: Any) -> str:
        # The public numeric bot id namespaces message ids; never store a token.
        bot_id = self._token().split(":", 1)[0]
        return f"telegram.panel:{bot_id}:{self._pkey(chat_id)}"

    def _saved_menu(self, chat_id: Any) -> int | None:
        key = self._pkey(chat_id)
        mid = self._menu_panel.get(key)
        if mid is None and self._db is not None:
            row = self._db.one("SELECT value FROM meta WHERE key=?", (self._menu_key(chat_id),))
            if row and str(row.get("value") or "").isdigit():
                mid = int(row["value"])
                self._menu_panel[key] = mid
        return mid

    def _remember_menu(self, chat_id: Any, message_id: int,
                       keyboard: list[list[dict[str, str]]] | None) -> None:
        # Uploader fan-out is a notification with its own buttons, not a menu.
        if not self._in_bound_chat(chat_id):
            return
        actions = [b.get("callback_data", "") for row in keyboard or [] for b in row]
        if actions and not any(a.startswith(SELF_ANSWERING_CALLBACKS) for a in actions):
            key = self._pkey(chat_id)
            changed = self._menu_panel.get(key) != int(message_id)
            self._menu_panel[key] = int(message_id)
            self._touch_panel(chat_id, message_id)
            if changed and self._db is not None:
                self._db.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                 (self._menu_key(chat_id), str(message_id)))

    async def _retire_menu(self, chat_id: Any, message_id: int) -> None:
        self._cancel_brief_cleanup(chat_id, message_id)
        self._photo_panels.discard((str(chat_id), int(message_id)))
        if await self._call("deleteMessage", {
                "chat_id": chat_id, "message_id": message_id}) is not True:
            # Telegram may refuse deletion of old messages. At least disarm it.
            await self._call("editMessageReplyMarkup", {
                "chat_id": chat_id, "message_id": message_id,
                "reply_markup": {"inline_keyboard": []}})

    async def send(self, chat_id: str | int, text: str,
                   keyboard: list[list[dict[str, str]]] | None = None) -> bool:
        payload: dict[str, Any] = {
            "chat_id": chat_id, "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        thread = _THREAD.get() if self._in_bound_chat(chat_id) else None
        if thread:
            payload["message_thread_id"] = thread
        if keyboard:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        result = await self._call("sendMessage", payload)
        self._capture_checkin_feedback(payload, result)
        if isinstance(result, dict) and result.get("message_id"):
            mid_int = int(result["message_id"])
            self._last_chat_mid[str(chat_id)] = max(self._last_chat_mid.get(str(chat_id), 0), mid_int)
            if _GROUP.get() and self._in_bound_chat(chat_id):
                key = self._pkey(chat_id)
                self._menu_panel[key] = int(result["message_id"])
                self._touch_panel(chat_id, result["message_id"])
            else:
                self._remember_menu(chat_id, result["message_id"], keyboard)
            return True
        return False if _GROUP.get() and self._in_bound_chat(chat_id) else result is not None

    async def _answer_callback(self, callback_id: str, text: str = "") -> None:
        # Telegram shows a spinner until this lands. Keep it short so a hung
        # ack cannot sit in front of the real reply.
        await self._call("answerCallbackQuery",
                         {"callback_query_id": callback_id, "text": text},
                         timeout=10)

    async def send_message(self, chat_id: str | int, text: str,
                           keyboard: list[list[dict[str, str]]] | None = None, *,
                           thread_id: int | None = None,
                           reply_to_message_id: int | None = None) -> int | None:
        """Like send(), but returns the message id.

        The request fan-out needs it: when one uploader claims, every other
        uploader's message has to be edited, and without its id there is no
        way to reach it.
        """
        payload: dict[str, Any] = {
            "chat_id": chat_id, "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        thread = _THREAD.get() if self._in_bound_chat(chat_id) else None
        if thread:
            payload["message_thread_id"] = thread
        if keyboard:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        if thread_id is not None:
            payload['message_thread_id'] = thread_id
        if reply_to_message_id is not None:
            payload['reply_parameters'] = {'message_id': reply_to_message_id}
        result = await self._call("sendMessage", payload)
        self._capture_checkin_feedback(payload, result)
        if isinstance(result, dict) and result.get("message_id"):
            mid_int = int(result["message_id"])
            self._last_chat_mid[str(chat_id)] = max(self._last_chat_mid.get(str(chat_id), 0), mid_int)
            self._remember_menu(chat_id, result["message_id"], keyboard)
            return result.get("message_id")
        return None

    async def send_photo(self, chat_id: str | int, photo: str, caption: str,
                         keyboard: list[list[dict[str, str]]] | None = None
                         ) -> bool:
        """Poster + caption. Falls back to text if the upload is refused:
        a member who asked for a film should get the confirmation either way.
        """
        payload: dict[str, Any] = {
            "chat_id": chat_id, "photo": photo, "caption": caption,
            "parse_mode": "HTML",
        }
        if keyboard:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        photo_res = await self._call("sendPhoto", payload)
        if photo_res is not None:
            if isinstance(photo_res, dict) and photo_res.get("message_id"):
                mid_int = int(photo_res["message_id"])
                self._last_chat_mid[str(chat_id)] = max(self._last_chat_mid.get(str(chat_id), 0), mid_int)
            return True
        return await self.send(chat_id, caption, keyboard)

    async def _replace_panel(self, chat_id: Any, message_id: int, text: str,
                             keyboard: list[list[dict[str, str]]] | None) -> bool:
        if not self._in_bound_chat(chat_id):
            return False  # do not turn an outbound notice into a new personal menu
        old_key = (str(chat_id), int(message_id))
        temporary = old_key in self._brief_cleanups
        panel = self._admin_panels.get(old_key)
        new = await self.send_message(chat_id, text, keyboard)
        if not new:
            return False
        self._touch_panel(chat_id, new)
        claim = self._gift_claims.pop(old_key, None)
        if claim:
            self._gift_claims[(str(chat_id), int(new))] = claim
        waiting = self._pending.get(self._pkey(chat_id))
        if waiting and waiting[2].get('message_id') == message_id:
            waiting[2]['message_id'] = new
        if panel:
            self._admin_panels[(str(chat_id), int(new))] = panel
            self._admin_panels.pop(old_key, None)
        self._retired_panels[old_key] = time.time() + PENDING_TTL
        await self._retire_menu(chat_id, message_id)
        if temporary:
            self._schedule_brief_cleanup(chat_id)
        return True

    async def _edit(self, chat_id: str | int, message_id: int, text: str,
                    keyboard: list[list[dict[str, str]]] | None = None) -> bool:
        if (str(chat_id), int(message_id)) in self._photo_panels:
            # Entering a feature from a photo starts one text panel. Existing
            # text panels remain text, including when returning to home.
            return await self._replace_panel(chat_id, message_id, text, keyboard)
        payload: dict[str, Any] = {
            'chat_id': chat_id, 'message_id': message_id, 'text': text,
            'parse_mode': 'HTML', 'disable_web_page_preview': True,
            'reply_markup': {'inline_keyboard': keyboard or []},
        }
        _CALL_ERROR.set(None)
        result = await self._call('editMessageText', payload)
        # The native transport records errors task-locally: another chat's
        # callback acknowledgement must not turn this error into success.
        error = _CALL_ERROR.get()
        error = (self._last_error if error is None else error).lower()
        if (result is not None and result is not False) or 'not modified' in error:
            self._touch_panel(chat_id, message_id)
            self._remember_menu(chat_id, message_id, keyboard)
            if (str(chat_id), int(message_id)) in self._brief_cleanups:
                self._schedule_brief_cleanup(chat_id)
            return True
        if any(reason in error for reason in (
                'message to edit not found', "message can't be edited",
                'message cannot be edited', 'message is not editable', 'message_id_invalid')):
            return await self._replace_panel(chat_id, message_id, text, keyboard)
        # A timeout may have applied the edit already. Do not publish a second
        # result or replay business logic; a later refresh is safe.
        return False

    async def _show(self, chat_id: Any, text: str,
                    keyboard: list[list[dict[str, str]]] | None = None) -> bool:
        mid = self._panel.get(self._pkey(chat_id))
        if mid:
            return await self._edit(chat_id, mid, text, keyboard)
        return await self.send(chat_id, text, keyboard)

    async def _send_logo_photo(self, chat_id: Any, logo: str, body: str,
                               keyboard: list[list[dict[str, str]]] | None) -> dict[str, Any] | None:
        payload = {
            "chat_id": chat_id,
            "photo": logo,
            "caption": body,
            "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": keyboard or []},
        }
        cached = self._logo_photo_cache.get(logo)
        if cached:
            result = await self._call("sendPhoto", {**payload, "photo": cached})
            if isinstance(result, dict) and result.get("message_id"):
                fid = _extract_photo_file_id(result)
                if fid:
                    self._logo_photo_cache[logo] = fid
                return result
            self._logo_photo_cache.pop(logo, None)
        result = await self._call("sendPhoto", payload)
        if isinstance(result, dict) and result.get("message_id"):
            fid = _extract_photo_file_id(result)
            if fid:
                self._logo_photo_cache[logo] = fid
            return result
        # Telegram sendPhoto URL fetch rejects .webp URLs; try .png sibling or local brand file.
        if logo.lower().endswith(".webp"):
            png_url = logo[:-5] + ".png"
            result = await self._call("sendPhoto", {**payload, "photo": png_url})
            if isinstance(result, dict) and result.get("message_id"):
                self._logo_photo_cache[logo] = _extract_photo_file_id(result) or png_url
                return result
        local_name = logo.rsplit("/", 1)[-1]
        if local_name.lower().endswith(".webp"):
            local_name = local_name[:-5] + ".png"
        local_path = (
            Path(__file__).resolve().parent.parent / "static" / "miniapp" / "brand" / local_name
        )
        if local_path.is_file():
            with contextlib.suppress(Exception):
                raw = local_path.read_bytes()
                result = await self._call_multipart(
                    "sendPhoto",
                    {
                        "chat_id": str(chat_id),
                        "caption": body,
                        "parse_mode": "HTML",
                        "reply_markup": {"inline_keyboard": keyboard or []},
                    },
                    {"photo": (local_name, raw, "image/png")},
                )
                if isinstance(result, dict) and result.get("message_id"):
                    fid = _extract_photo_file_id(result)
                    if fid:
                        self._logo_photo_cache[logo] = fid
                    return result
        return None

    async def _show_home(self, chat_id: Any, tg_id: str, tg_name: str, *,
                         fresh_panel: bool = False) -> None:
        if fresh_panel and not _GROUP.get():
            key = self._pkey(chat_id)
            old = self._saved_menu(chat_id) or self._panel.get(key)
            old_panel = self._panel.pop(key, None)
            try:
                await self._show_home(chat_id, tg_id, tg_name, fresh_panel=False)
            finally:
                new = self._menu_panel.get(key)
                if old and new and new != old and not self._admin_panel(chat_id, old):
                    await self._retire_menu(chat_id, old)
                elif key not in self._panel and old_panel:
                    self._panel[key] = old_panel
            return
        body, keyboard = self._home(tg_id, tg_name)
        if self._gift_receipts and not _GROUP.get():
            keyboard += await self._gift_receipts.retry_menu(tg_id)
        logo = str(self._cfg().get('menu_logo_url') or '')
        if self._panel.get(self._pkey(chat_id)):
            await self._show(chat_id, body, keyboard)
            return
        if logo and not _GROUP.get() and len(body) <= 900:
            old = self._panel.get(self._pkey(chat_id))
            result = await self._send_logo_photo(chat_id, logo, body, keyboard)
            if isinstance(result, dict) and result.get('message_id'):
                mid = int(result['message_id'])
                self._last_chat_mid[str(chat_id)] = max(self._last_chat_mid.get(str(chat_id), 0), mid)
                self._photo_panels.add((str(chat_id), mid))
                self._remember_menu(chat_id, mid, keyboard)
                if old and old != mid:
                    await self._retire_menu(chat_id, old)
                return
        await self._show(chat_id, body, keyboard)

    # -- group membership -----------------------------------------------------

    async def in_required_group(self, tg_user_id: str) -> tuple[bool, str]:
        """Is this user in the group registration requires?

        Returns (allowed, reason). With no group configured everyone passes.

        A lookup failure passes too: Telegram being unreachable, or the bot not
        being an administrator of the group, must not silently close
        registration for everyone. The operator sees the reason instead.
        """
        chat = str(self._cfg().get("require_group") or "").strip()
        if not chat:
            return True, ""
        result = await self._call(
            "getChatMember", {"chat_id": chat, "user_id": int(tg_user_id)},
            timeout=15)
        if result is None:
            return True, "group-check-unavailable"
        status = str((result or {}).get("status") or "")
        if status == "restricted":
            # A confirmed nonmember is denied. Missing membership detail
            # follows the existing unavailable-check admission policy.
            return bool(result.get("is_member", True)), status
        if status in ("creator", "administrator", "member"):
            return True, status
        return False, status or "left"

    # -- menus ----------------------------------------------------------------

    def _group_join_button(self) -> dict[str, str] | None:
        """A t.me button when the required group has a public handle."""
        chat = str(self._cfg().get("require_group") or "").strip()
        if chat.startswith("@"):
            return {"text": "📣 加入官方群", "url": f"https://t.me/{chat[1:]}"}
        if chat.startswith("https://t.me/"):
            return {"text": "📣 加入官方群", "url": chat}
        return None

    def guest_menu(self) -> list[list[dict[str, str]]]:
        """No account here: register with a credential or request verified reassignment."""
        rows: list[list[dict[str, str]]] = []
        if self._registration_open():
            rows.append([{"text": "🆕 注册账号", "callback_data": "register"}])
        rows.append([
            {"text": "🔗 换绑 TG", "callback_data": "rebind"},
            {"text": "📜 使用准则", "callback_data": "rules"},
        ])
        rows.append([{"text": "💡 帮助", "callback_data": "help"}])
        join = self._group_join_button()
        if join:
            rows.append([join])
        return rows

    def _plugin_on(self, plugin_id: str) -> bool:
        """Is this points feature switched on right now?

        A button for a disabled feature is worse than no button: it promises
        something and then explains why it cannot. So the keyboard is built
        from the current answer, every time it is drawn.
        """
        if self._plugins is None:
            return False
        try:
            return bool(self._plugins.enabled(plugin_id))
        except Exception:  # noqa: BLE001 - a broken registry hides the button
            return False

    def member_menu(self) -> list[list[dict[str, Any]]]:
        return [
            [{"text": "个人信息", "icon_custom_emoji_id": custom_emoji_id("btn_me"), "callback_data": "me"},
             {"text": "服务器线路", "icon_custom_emoji_id": custom_emoji_id("btn_nodes"), "callback_data": "me_nodes"}],
            [{"text": "媒体库统计", "icon_custom_emoji_id": custom_emoji_id("btn_stats"), "callback_data": "library_stats"},
             {"text": "观影/积分榜", "icon_custom_emoji_id": custom_emoji_id("btn_rank"), "callback_data": "rank"}],
            [{"text": "我的求片" if requests_paused() else "求片中心", "icon_custom_emoji_id": custom_emoji_id("btn_req"),
              "callback_data": "my_requests" if requests_paused() else "request_center"},
             {"text": "背包与商城", "icon_custom_emoji_id": custom_emoji_id("btn_bag"), "callback_data": "bag"}],
        ]

    def _with_admin_row(self, rows: list[list[dict[str, str]]],
                        member: dict[str, Any] | None) -> list[list[dict[str, str]]]:
        if self.is_admin(member):
            rows.append([{"text": "🛠 管理员控制台", "callback_data": "admin"}])
        return rows

    def info_menu(self) -> list[list[dict[str, str]]]:
        member = self._member_for_chat(_ACTOR.get()) if _ACTOR.get() else None
        refresh = {"text": "🔄 刷新", "callback_data": "me"}
        top = [[refresh]]
        if member and member.get('activity_level'):
            top = [[{'text': '🌱 等级与权益', 'callback_data': 'activity:status'}, refresh]]
            if member.get('activity_managed') and not member.get('activity_exempt'):
                top.insert(0, [
                    {'text': '⏳ 续期 30 天', 'callback_data': 'activity:renew'},
                    {'text': '🛑 关闭自动保号' if member.get('auto_renew') else '🤖 开启自动保号',
                     'callback_data': 'activity:auto:off' if member.get('auto_renew') else 'activity:auto:on'},
                ])
        return top + [
            [{"text": "📺 我的设备", "callback_data": "devices"},
             {"text": "🔑 修改密码", "callback_data": "resetpw"},
             {"text": "🔗 换绑 TG", "callback_data": "rebind"}],
            [{"text": "💡 使用帮助", "callback_data": "help"},
             {"text": "🗑 删除账号", "callback_data": "delete_account"}],
            [{"text": "◀ 返回首页", "callback_data": "home"}],
        ]

    @staticmethod
    def help_menu() -> list[list[dict[str, str]]]:
        return [[{"text": "📜 使用准则", "callback_data": "rules"}],
                [{"text": "◀ 返回首页", "callback_data": "home"}]]

    def nodes_menu(self) -> list[list[dict[str, str]]]:
        """Keep the line page compact; configured rules have their own view."""
        actions = [{"text": "🔄 刷新线路", "callback_data": "me_nodes"}]
        if str(self._cfg().get("playback_routing_rules") or "").strip():
            actions.append({"text": "📋 分流规则", "callback_data": "me_routing"})
        actions.append({"text": "⚙️ 反代配置", "callback_data": "me_proxy"})
        return [
            actions,
            [{"text": "📊 媒体库统计", "callback_data": "library_stats"},
             {"text": "◀ 返回首页", "callback_data": "home"}],
        ]

    @staticmethod
    def library_stats_menu() -> list[list[dict[str, str]]]:
        return [
            [{"text": "🔄 刷新统计", "callback_data": "library_stats"},
             {"text": "🏆 排行榜", "callback_data": "rank"}],
            [{"text": "🌐 播放线路", "callback_data": "me_nodes"},
             {"text": "◀ 返回首页", "callback_data": "home"}],
        ]

    @staticmethod
    def routing_menu() -> list[list[dict[str, str]]]:
        return [[{"text": "◀ 播放线路", "callback_data": "me_nodes"}]]

    @staticmethod
    def proxy_menu() -> list[list[dict[str, str]]]:
        return [[{"text": "Nginx", "callback_data": "me_proxy:nginx"},
                 {"text": "Caddy", "callback_data": "me_proxy:caddy"}],
                [{"text": "◀ 播放线路", "callback_data": "me_nodes"}]]

    @staticmethod
    def _proxy_text() -> str:
        return (
            "⚙️ <b>自建反代配置</b>\n\n"
            "选择 Nginx 或 Caddy 获取完整配置文件。将其中的 <code>proxy.example.com</code> "
            "全部替换为自己的域名，并将 DNS 指向反代服务器。模板使用独立域名，不直接适用于子路径入口或 Worker。\n\n"
            "· GD 视频的签名跳转会回到自己的反代；国内盘直链保持原样。\n"
            "· 不需要管理员密钥或登记入口；客户端仍使用自己的 Emby 账号。\n"
            "· 服务器须能访问官方播放入口和 GD 节点。不要缓存响应、丢弃签名参数或修改视频路径。\n"
            "· Nginx 需 1.25.1+、有效证书，将文件放在 http 配置上下文中，先执行 "
            "<code>nginx -t</code>。Caddy 可自动申请证书，先执行 "
            "<code>caddy validate --config Caddyfile --adapter caddyfile</code>。\n\n"
            "<i>这是可调整的配置模板，不是对你的域名、证书和网络连通性的检测；勿覆盖原有配置。</i>"
        )

    async def _proxy_document(self, chat_id: Any, message_id: Any, server: str) -> None:
        if server not in ('nginx', 'caddy'):
            await self._edit(chat_id, message_id, "请选择 Nginx 或 Caddy。", self.proxy_menu())
            return
        try:
            if self._proxy_config is None:
                raise ConfigError("反代模板尚未就绪，请联系管理员")
            config = self._proxy_config(server)
        except ConfigError as exc:
            await self._edit(chat_id, message_id, _public_error(exc), self.proxy_menu())
            return
        name = 'emby-proxy.conf' if server == 'nginx' else 'Caddyfile'
        result = await self._call_multipart(
            'sendDocument', {'chat_id': str(chat_id), 'caption':
                             f'{server} 反代配置：替换 proxy.example.com 为自己的域名；使用前先检查配置。'},
            {'document': (name, config.encode(), 'text/plain; charset=utf-8')})
        if not isinstance(result, dict) or not result.get('message_id'):
            await self._edit(chat_id, message_id, "配置文件未确认送达，请稍后重试。", self.proxy_menu())

    def _routing_text(self) -> str:
        rules = str(self._cfg().get("playback_routing_rules") or "").strip()
        if not rules:
            return "📋 <b>分流规则</b>\n\n暂未配置分流规则。"
        return (
            "📋 <b>分流规则</b>\n\n"
            "以下为 <b>Clash 规则示例</b>。请根据自己的代理软件、内核及策略组名称调整配置，"
            "勿直接覆盖原配置。\n\n"
            f'<pre><code class="language-yaml">{escape(rules)}</code></pre>\n\n'
            "<i>使用规则模式；GEOSITE 规则需内核及 GeoSite 数据支持。</i>"
        )

    def bag_menu(self) -> list[list[dict[str, str]]]:
        """What the member owns or can spend; check-in remains command-only."""
        more = [{"text": "🎫 邀请", "callback_data": "invites"},
                {"text": "📜 积分流水", "callback_data": "me_points"}]
        if self._plugin_on("points_transfer"):
            more.append({"text": "💸 积分转账", "callback_data": "transfer"})
        bottom = [{"text": "◀ 返回首页", "callback_data": "home"}]
        if self._plugin_on('blackwhite') or self._plugin_on('niuniu') or self._plugin_on('dice') or self._plugin_on('pk'):
            bottom.insert(0, {"text": "🎲 游戏玩法", "callback_data": "play_hub"})
        return [
            [{"text": "🛍️ 积分商城", "callback_data": "shop"},
             {"text": "📦 我的道具", "callback_data": "inventory"},
             {"text": "🏷️ 我的称号", "callback_data": "titles"}],
            more,
            bottom,
        ]

    @staticmethod
    def bag_back() -> list[list[dict[str, str]]]:
        return [[{"text": "◀ 返回背包", "callback_data": "bag"}]]

    def _member_for_chat(self, tg_user_id: str) -> dict[str, Any] | None:
        return self._members.find_by_telegram(str(tg_user_id))

    @staticmethod
    def _status_label(member: dict[str, Any]) -> str:
        return {
            "active": "✅ 正常", "suspended": "⛔ 已停用",
            "expired": "⌛ 已过期", "exhausted": "📵 已超额",
            "pending": "🕓 待开通",
        }.get(str(member.get("state") or member.get("status") or ""), str(member.get("status") or "未知"))

    def _help_text(self, member: dict[str, Any] | None) -> str:
        if member:
            lines = [
                "💡 <b>使用帮助</b>",
                "",
                "<b>菜单</b>",
                "· 我的账号：到期、积分、等级、设备和密码",
                "· 播放线路：服务器地址和连接说明",
                "· 我的求片：查看历史记录" if requests_paused() else "· 求片中心：搜索影片，确认后提交",
                "· 背包：积分商城、道具、称号、邀请码",
                "· 换绑 TG：更换 Telegram 后保留原账号",
                "",
                "<b>常用命令</b>",
                "/start 打开菜单 · /me 我的账号",
            ]
            if self._plugin_on("checkin"):
                lines.append("/checkin 签到 · /luckcheckin 运气签到")
            lines += ["", RANK_HELP]
            group = []
            if self._plugin_on("points_transfer"):
                group.append("· 转账：回复对方的消息发送 <code>/transfer 100</code>，核对收款人和手续费后确认")
            if self._plugin_on("red_packets"):
                group.append("· 红包：<code>/红包 100 10</code> 拼手气，<code>/红包 等额 100 10</code> 等额")
            if group:
                mention = "@" + self._bot_username if self._bot_username else "@机器人用户名"
                lines += ["", "<b>群内积分</b>", *group,
                          (f"· 命令没反应（群隐私模式会拦截部分命令）时，在命令后加 {escape(mention)}，"
                           f"如 <code>/transfer{escape(mention)} 100</code>")]
            lines += ["", "有问题请联系管理员。"]
            return "\n".join(lines)
        cfg = self._cfg()
        channels = []
        if cfg.get("allow_invite", True):
            channels.append("邀请码")
        if cfg.get("allow_redeem", True):
            channels.append("卡密")
        how = "或".join(channels) if channels else "管理员授权"
        return (
            "💡 <b>使用帮助</b>\n\n"
            f"· <b>注册账号</b>：发送{how}，再设置用户名和密码\n"
            "· 也可以直接发送邀请码，或打开朋友给的注册链接\n"
            "· <b>换绑 TG</b>：原 Telegram 更换或遗失时，验证 Emby 密码后申请管理员审核\n\n"
            "遇到问题请联系管理员。"
        )

    @staticmethod
    def _whitelist_decoration(member: dict[str, Any]) -> str:
        # Identity is the reserved group ID, never its editable display name or role.
        return f"{tg_realm_emoji('wl', '💠')} " if member.get('group_id') == WHITELIST_GROUP_ID else ''

    @staticmethod
    def _plaque_ornament(lv: int) -> str:
        if lv >= 4:
            return tg_realm_emoji('orn', '✨')
        return {1: '⋆', 2: '✦', 3: '❖'}.get(lv, tg_realm_emoji('orn', '✨'))

    @staticmethod
    def _identity_plaque_lines(member: dict[str, Any], *, title: str | None = None) -> list[str]:
        level = member.get('activity_level')
        if level:
            lv = int(level['level'])
            icon = tg_level_emoji(lv, str(level['icon']))
            name = escape(str(level['name']))
            shown = escape(str(title if title is not None else level['title']))
            pills = [f"<b>Lv{lv} · {name}</b>" if shown else f"{icon} <b>Lv{lv} · {name}</b>"]
            if member.get('group_id') == WHITELIST_GROUP_ID:
                pills.append(f"{tg_realm_emoji('wl', '💠')} <b>尊享白名单</b>")
            elif lv in (8, 9):
                pills.append(f"{tg_realm_emoji('edict', '🌟')} <b>圣谕敕封</b>")
            rows = [' · '.join(pills)]
            if shown:
                rows.append(f"<b>{name} {icon} {shown}</b>")
            return rows
        return [f"<b>{escape(str(member.get('group_name') or '默认'))}</b>"]

    @staticmethod
    def _group_label(member: dict[str, Any], *, title: str | None = None) -> str:
        level = member.get('activity_level')
        if level:
            return '\n'.join(TelegramBot._identity_plaque_lines(member, title=title))
        return escape(str(member.get('group_name') or '默认'))

    def _home(self, tg_user_id: str, tg_name: str) -> tuple[str, list[list[dict[str, str]]]]:
        member = self._member_for_chat(tg_user_id)
        if not member:
            return self._guest_home(tg_name), self.guest_menu()
        info = self._member_level_info(member)
        worn = (info['worn_title'] or info['level']['title']) if isinstance(info, dict) else None
        bits = [self._status_label(member), _member_expiry_label(member)]
        user_id = str(member.get("emby_user_id") or "")
        balance = self._balance(user_id)
        if balance or self._plugin_on("checkin") or self._plugin_on("points_transfer"):
            bits.append(f"🪙 积分 <b>{balance}</b>")
        jade = [*self._identity_plaque_lines(member, title=worn), " · ".join(bits)]
        lines = [
            (self._whitelist_decoration(member) if not info else '')
            + f"🎬 <b>我的影库</b> · 欢迎回来，<b>{escape(str(member.get('username') or '成员'))}</b>",
            "<blockquote>" + "\n".join(jade) + "</blockquote>",
        ]
        menu = self.member_menu()
        miniapp = str(self._cfg().get("miniapp_url") or "").strip()
        if miniapp and not _GROUP.get():
            # Telegram rejects web_app buttons outside private chats.
            menu.insert(0, [{
                "text": "打开会员面板（Mini App）",
                "icon_custom_emoji_id": custom_emoji_id("btn_miniapp"),
                "web_app": {"url": miniapp},
            }])
            if self._plugin_on("game_center"):
                sep = "&" if "?" in miniapp else "?"
                menu.insert(1, [{
                    "text": "🎮 游戏大厅（德州 / 金花 / 棋牌）",
                    "web_app": {"url": f"{miniapp}{sep}tgWebAppStartParam=games"},
                }])
        return "\n".join(lines), self._with_admin_row(menu, member)

    def _guest_home(self, tg_name: str) -> str:
        cfg = self._cfg()
        open_ = self._registration_open()
        channels = []
        if cfg.get("allow_invite", True):
            channels.append("邀请码")
        if cfg.get("allow_redeem", True):
            channels.append("卡密")
        lines = [f"👋 你好，{escape(str(tg_name))}\n"]
        if open_:
            lines.append("🟢 <b>开放注册</b>\n")
            if channels:
                how = "或".join(channels)
                lines.append(f"✨ 没有账号：凭{how}开通")
            else:
                lines.append("✨ 已获管理员授权可直接注册")
            lines.append("🔄 已有账号：请用原 TG；换号请申请换绑")
        else:
            lines.append("🔴 <b>暂停注册</b>\n")
            lines.append("🔄 已有账号：请用已绑定的 TG；换号请申请换绑")
        rules = self.membership.rules() if self.membership else {}
        if rules.get("gate_enabled") and any(
                t.get("enabled") for t in (rules.get("targets") or [])):
            lines.append("\n📢 使用前需先加入关联群组并关注频道")
        return "\n".join(lines)

    # -- registration ---------------------------------------------------------

    def _sweep_pending(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        for chat, (_, deadline, _) in list(self._pending.items()):
            if deadline <= now:
                self._pending.pop(chat, None)
        for key, claim in list(self._gift_claims.items()):
            if claim[0] + PENDING_TTL <= now:
                self._gift_claims.pop(key, None)
        for key, panel in list(self._admin_panels.items()):
            if panel['expires'] <= now:
                self._admin_panels.pop(key, None)
                self._retired_panels[key] = now + PENDING_TTL
        for key, (deadline, _) in list(self._today_rank_boards.items()):
            if deadline <= now:
                self._today_rank_boards.pop(key, None)
        for key, deadline in list(self._retired_panels.items()):
            if deadline <= now:
                self._retired_panels.pop(key, None)

    def _gift_claim_problem(self, tg_id: str, code: str) -> str:
        if self._member_for_chat(tg_id):
            return '你已经有账号了，不能重复领取注册资格。'
        admission = self._resolve(tg_id, code)
        if admission is None:
            return '注册服务暂不可用，请稍后重新打开领取链接。'
        return '' if admission.allowed else admission.reason

    async def _resume_gift_claim(self, chat_id: Any, message_id: int, tg_id: str) -> bool:
        claim = self._gift_claims.pop((str(chat_id), int(message_id)), None)
        if claim is None:
            return False
        deadline, owner, code = claim
        problem = ('领取会话已过期，请重新打开群里的领取链接。' if deadline <= time.time()
                   else '这份赠送资格不属于你的 Telegram 账号。' if owner != tg_id
                   else self._gift_claim_problem(tg_id, code))
        if problem:
            self._pending.pop(self._pkey(chat_id), None)
            await self._show(chat_id, '❌ ' + escape(problem), BACK_HOME)
        else:
            await self._start_registration(chat_id, tg_id, credential=code)
        return True

    def registration_slots(self) -> tuple[int, int]:
        """(used, cap). A cap of 0 means unlimited."""
        cap = int(self._cfg().get("max_users") or 0)
        used = 0
        if self._db is not None:
            with contextlib.suppress(Exception):
                row = self._db.one("SELECT COUNT(*) AS n FROM members")
                used = int((row or {}).get("n") or 0)
        return used, cap

    def _registration_open(self) -> bool:
        """Is any channel open? Three closed switches is a closed door."""
        cfg = self._cfg()
        return any(bool(cfg.get(key, True)) for key in
                   ("allow_admin_grant", "allow_invite", "allow_redeem"))

    async def _registration_blocked(self, tg_user_id: str) -> str:
        """Why this user may not register right now, or '' if they may.

        This is the gate that applies to *everyone*, whatever channel they came
        through: slots, group membership, Emby being reachable. Which channel
        admits them is a separate question, answered by RegistrationService.
        """
        if not self._registration_open():
            return "当前暂停注册，请稍后再来或联系管理员。"
        if self._emby is None:
            return "后台未连接 Emby，暂时无法开户。"
        used, cap = self.registration_slots()
        if cap and used >= cap:
            return f"注册名额已满（{used}/{cap}），请联系管理员。"
        return ""

    _USERNAME_PROMPT = (
        "🆕 <b>注册账号</b>\n请发送用户名：\n"
        "3–20 位，字母开头，仅限字母、数字、下划线。\n"
        "下一步设置密码并确认；10 分钟内有效。")

    def _credential_prompt(self) -> str:
        cfg = self._cfg()
        kinds = []
        if cfg.get("allow_invite", True):
            kinds.append("邀请码（8 位，老用户生成）")
        if cfg.get("allow_redeem", True):
            kinds.append("卡密（12 位，管理员发放）")
        detail = "\n".join(f"· {item}" for item in kinds) or "· 请发送管理员给你的凭证"
        return (
            "🎟 <b>注册账号</b>\n请发送凭证：\n"
            f"{detail}\n\n"
            "<i>大小写不敏感，10 分钟内有效。发送 /start 可取消。</i>"
        )

    async def _start_registration(self, chat_id: Any, tg_user_id: str,
                                   credential: str | None = None) -> None:
        """Pre-authorised users skip straight to the username.

        Asking someone the operator already named for a code they were never
        given is a dead end they cannot get out of. A code already in hand —
        pasted, or carried in /start — skips the prompt the other way.
        """
        if self._member_for_chat(tg_user_id):
            await self._show(chat_id, "你已经有账号了。", self.member_menu())
            return
        blocked = await self._registration_blocked(tg_user_id)
        if blocked:
            await self._show(chat_id, f"🚫 {blocked}", self.guest_menu())
            return
        self._sweep_pending()

        admission = self._resolve(tg_user_id, credential)
        if admission is not None and admission.allowed:
            self._pending[self._pkey(chat_id)] = (
                "username", time.time() + PENDING_TTL,
                {"admission": admission})
            await self._show(chat_id, self._USERNAME_PROMPT, BACK_HOME)
            return

        if self._registration is None:
            # No registration service wired (older deployments / tests): fall
            # back to the plain username step rather than blocking everyone.
            self._pending[self._pkey(chat_id)] = ("username", time.time() + PENDING_TTL, {})
            await self._show(chat_id, self._USERNAME_PROMPT, BACK_HOME)
            return

        if credential:
            await self._submit_credential(chat_id, tg_user_id, credential)
            return

        self._pending[self._pkey(chat_id)] = (
            "credential", time.time() + PENDING_TTL, {})
        await self._show(chat_id, self._credential_prompt(), BACK_HOME)

    def _resolve(self, tg_user_id: str, credential: str | None) -> Any:
        """Ask the registration service for a verdict, tolerating its absence."""
        if self._registration is None:
            return None
        try:
            return self._registration.resolve(tg_user_id, credential)
        except Exception:  # noqa: BLE001 - a member must not see a stack trace
            self._last_error = "注册通道解析失败"
            return None

    async def _submit_credential(self, chat_id: Any, tg_user_id: str,
                                 credential: str) -> None:
        """Validate the code, then move to the username step.

        The credential is checked but *not* spent here: the account does not
        exist yet, and a failure after this point must leave the code good.
        """
        admission = self._resolve(tg_user_id, credential)
        if admission is None:
            self._pending.pop(self._pkey(chat_id), None)
            await self._show(chat_id, "🚫 注册暂时不可用，请稍后再试。",
                            self.guest_menu())
            return
        if not admission.allowed:
            # The conversation stays open: a mistyped code should cost one
            # message, not the whole flow.
            await self._show(
                chat_id,
                f"❌ {admission.reason}\n\n请重新发送邀请码或卡密，或点下面的按钮返回。",
                BACK_HOME)
            return
        self._pending[self._pkey(chat_id)] = (
            "username", time.time() + PENDING_TTL, {"admission": admission})
        await self._show(chat_id, f"✅ {admission.reason}\n\n" + self._USERNAME_PROMPT,
                        BACK_HOME)

    async def _finish_registration(self, chat_id: Any, tg_user_id: str,
                                   tg_username: str, username: str,
                                   admission: Any = None, *, password: str | None = None) -> None:
        if str(chat_id) != str(tg_user_id) or str(chat_id).startswith("-"):
            return  # credentials and account creation are always private and recipient-bound
        # Chats run concurrently, but the last slot and a single-use invitation
        # must not be promised twice. No SQLite transaction crosses an await.
        async with self._registration_lock:
            await self._finish_registration_locked(
                chat_id, tg_user_id, tg_username, username, admission, password=password)

    def _fresh_admission(self, tg_id: str, admission: Any) -> Any:
        if self._member_for_chat(tg_id):
            raise ConfigError('当前 Telegram 已有账号，不能覆盖绑定。')
        if self._registration is None:
            return admission  # compatibility for installations without channels
        if admission is None:
            raise ConfigError('注册资格已失效，请重新开始。')
        fresh = self._resolve(tg_id, admission.credential)
        if (fresh is None or not fresh.allowed or fresh.as_dict() != admission.as_dict()
                or fresh.credential != admission.credential):
            raise ConfigError('注册资格已变化或失效，请重新开始。')
        return fresh

    async def _rollback_registration(self, user_id: str) -> None:
        # Only a newly created remote ID reaches this path. Never delete an
        # existing membership or let an adapter exception disclose credentials.
        ok = False
        with contextlib.suppress(Exception):
            ok = await self._emby.delete_user(user_id)
        if not ok:
            self._last_error = '注册未完成，Emby 清理未确认，请管理员核查'
            if self._db is not None:
                self._members.audit('telegram', 'registration.cleanup_failed', user_id,
                                    'new remote account requires manual cleanup', ok=False)

    async def _finish_registration_locked(self, chat_id: Any, tg_user_id: str,
                                          tg_username: str, username: str,
                                          admission: Any, *, password: str | None = None) -> None:
        username = username.strip()
        if not USERNAME_RE.match(username):
            await self._show(chat_id, '❌ 用户名不符合要求：3–20 字符、字母开头、只含字母数字下划线。\n请重新发送一个。', BACK_HOME)
            return
        blocked = await self._registration_blocked(tg_user_id)
        try:
            if blocked:
                raise ConfigError(blocked)
            admission = self._fresh_admission(tg_user_id, admission)
        except ConfigError as exc:
            self._pending.pop(self._pkey(chat_id), None)
            await self._show(chat_id, escape(str(exc)), self.guest_menu())
            return
        await self._show(chat_id, '⏳ 正在创建账号…', BACK_HOME)
        password = generate_password() if password is None else password
        validate_password(password)
        created = None
        # If shutdown cancels creation, settle the in-flight operation so the
        # returned ID can be cleaned up rather than becoming a passwordless orphan.
        creation = asyncio.create_task(self._emby.create_user(username))
        try:
            created = await asyncio.shield(creation)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                created = await creation
                if created and created.get('Id') and not self._members.get(str(created['Id'])):
                    await self._rollback_registration(str(created['Id']))
            raise
        except Exception:  # noqa: BLE001 - adapter failures must not expose secrets
            self._last_error = '注册创建请求失败'
        if not created or not created.get('Id'):
            self._pending.pop(self._pkey(chat_id), None)
            await self._show(chat_id, '❌ 创建失败，可能是用户名已被占用。请重新注册。', self.guest_menu())
            return
        emby_id = str(created['Id'])
        if self._members.get(emby_id):
            self._last_error = '注册返回了现有账号，未修改密码或绑定'
            await self._show(chat_id, '❌ 创建未确认，请联系管理员。', self.guest_menu())
            return
        committed = False
        receipt_id = None
        try:
            setting = asyncio.create_task(self._emby.set_user_password(emby_id, password))
            try:
                password_ok = await asyncio.shield(setting)
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    await setting
                raise
            if not password_ok:
                raise ConfigError('密码设置未成功，注册未完成。')
            blocked = await self._registration_blocked(tg_user_id)
            if blocked:
                raise ConfigError(blocked)
            cfg = self._cfg()
            now = int(time.time())
            days = int(getattr(admission, 'days', cfg.get('register_days') or 0))
            group_id = str(getattr(admission, 'group_id', cfg.get('default_group_id') or ''))
            payload = {'status': 'active', 'register_via': getattr(admission, 'via', 'admin'),
                       'inviter_id': getattr(admission, 'inviter_id', ''), 'register_at': now}
            if group_id:
                payload['group_id'] = group_id
            if days > 0:
                payload['expires_at'] = now + days * 86400
            handle = str(tg_username or '').strip().lstrip('@')
            display = str(self._tg_profiles.get(tg_user_id, {}).get('display_name') or '').strip()
            receipt_label = ('@' + handle) if handle else (display or f'TG {tg_user_id}')
            if self._db is not None:
                with self._db.write() as conn:
                    admission = self._fresh_admission(tg_user_id, admission)
                    used, cap = self.registration_slots()
                    if cap and used >= cap:
                        raise ConfigError('注册名额已满。')
                    member = self._members.upsert(emby_id, username, payload, actor='telegram', conn=conn)
                    conn.execute('UPDATE members SET tg_user_id=?,tg_username=?,tg_display_name=?,tg_bound_at=? WHERE emby_user_id=?',
                                 (tg_user_id, tg_username,
                                  self._tg_profiles.get(tg_user_id, {}).get('display_name', ''),
                                  now, emby_id))
                    self._members.audit('telegram', 'member.telegram.bind', emby_id, 'linked', conn=conn)
                    if (admission is not None and self._registration is not None
                            and not self._registration.consume(admission, emby_id, conn=conn)):
                        raise ConfigError('注册资格已被使用或撤回，注册未完成。')
                    if self._gift_receipts:
                        group = self._groups.get(group_id) if self._groups and group_id else None
                        receipt_id = self._gift_receipts.stage(conn, admission, member,
                            str((group or {}).get('name') or group_id or '用户组'),
                            recipient_label=receipt_label)
            else:
                member = self._members.upsert(emby_id, username, payload, actor='telegram')
                self._members.bind_telegram(emby_id, tg_user_id, tg_username, actor='telegram')
            committed = True
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - never echo credential-bearing adapter errors
            await self._show(chat_id, '❌ 注册未完成，未消费注册资格；请重试或联系管理员。', self.guest_menu())
            return
        finally:
            self._pending.pop(self._pkey(chat_id), None)
            if not committed:
                await self._rollback_registration(emby_id)
        server = str(cfg.get('emby_public_url') or '').strip()
        expires = (member or {}).get('expires_at_effective', (member or {}).get('expires_at'))
        lines = ['✅ <b>注册成功</b>\n', f'用户名：<code>{username}</code>',
                 f'密码：<code>{escape(password)}</code>']
        if server:
            lines.append('服务器：' + escape(server))
        lines.append('有效期：' + _fmt_expiry(expires))
        lines.append('\n<i>请保存密码，勿转发。</i>')
        await self._show(chat_id, '\n'.join(lines), self.member_menu())
        if receipt_id:
            try:
                receipt = await self._gift_receipts.deliver(receipt_id)
                if receipt and receipt['status'] != 'sent':
                    await self.send(chat_id, '账号注册成功。群回执暂未送达，恢复群权限后可重试一次。',
                        [[{'text': '重试群回执一次', 'callback_data': f'gift_receipt_retry:{receipt_id}'}]])
            except Exception:  # noqa: BLE001 - registration already committed; never claim rollback
                self._last_error = '注册成功，群回执未确认；请在私聊 /start 查看回执'
                await self.send(chat_id, '账号注册成功。群回执尚未确认，可发送 /start 查看回执。')

    # -- member invites -------------------------------------------------------

    async def _invites_view(self, chat_id: Any, message_id: int,
                            member: dict[str, Any], mint: bool = False) -> None:
        """A member's own invite codes, and the slots they have left.

        Minting is a member-visible spend: one slot becomes one single-use
        code. Showing the remaining count next to the button is what stops the
        obvious "why did nothing happen" when they are out.
        """
        if self._registration is None:
            await self._edit(chat_id, message_id, "邀请功能暂未开放。",
                             self.bag_back())
            return
        user_id = str(member.get("emby_user_id") or "")
        notice = ""
        if mint:
            try:
                issued = self._registration.spend_quota_for_invite(user_id)
                notice = f"✅ 新邀请码：<code>{issued.get('code', '')}</code>\n\n"
            except Exception as exc:  # noqa: BLE001 - shown to a member
                notice = f"❌ {_public_error(exc)}\n\n"

        quota = None
        codes: list[dict[str, Any]] | None = None
        with contextlib.suppress(Exception):
            quota = self._registration.invite_quota(user_id)
            codes = self._registration.list_invites(user_id, limit=10)

        lines = [f"{notice}🎫 <b>邀请</b>\n", f"剩余名额：<b>{quota if quota is not None else '暂不可用'}</b>"]
        invited = None
        with contextlib.suppress(Exception):
            from app.modules.invite_tree import active_suspension
            paused = active_suspension(self._members._db, user_id)
            if paused:
                until = time.strftime('%Y-%m-%d %H:%M', time.localtime(int(paused['until'])))
                lines.append(f"⏸ 邀请资格暂停至 {until}，期间不能生成新码，已发出的码也暂不能使用。")
            invited = self._invite_tree().count_descendants(user_id)
        if codes:
            lines.append("")
            for row in codes:
                left = int(row.get("uses_left") or 0)
                if row.get("revoked"):
                    tail = "已作废"
                elif left <= 0:
                    tail = "已用完"
                else:
                    tail = f"剩 {left} 次 · {_fmt_expiry(row.get('expires_at'))}"
                lines.append(f"<code>{row.get('code', '')}</code> · {tail}")
                link = self._start_link(str(row.get("code") or ""))
                if link and left > 0 and not row.get("revoked"):
                    lines.append(f"    {link}")
        else:
            lines.append("\n邀请码暂不可用。" if codes is None else "\n暂无邀请码。")
        if self._bot_username:
            lines.append("\n<i>把链接发给朋友，点开即可注册。</i>")
        else:
            lines.append("\n<i>把邀请码发给朋友，他们注册时填写即可。</i>")

        keyboard: list[list[dict[str, str]]] = []
        first_share_url = ""
        if codes and self._bot_username:
            for row in codes:
                left = int(row.get("uses_left") or 0)
                if left > 0 and not row.get("revoked"):
                    link = self._start_link(str(row.get("code") or ""))
                    if link:
                        from urllib.parse import quote
                        first_share_url = (
                            f"https://t.me/share/url?url={quote(link, safe='')}"
                            f"&text={quote('送你一枚影库注册邀请链接，点开即可开号：', safe='')}"
                        )
                        break
        if first_share_url:
            keyboard.append([{"text": "📤 一键转发邀请链接", "url": first_share_url}])
        if quota is not None and quota > 0:
            keyboard.append(
                [{"text": f"➕ 生成新码（剩 {quota}）",
                  "callback_data": "invite_confirm"}])
        keyboard.append([{"text": "👥 我邀请的人" + (f"（{invited}）" if invited else ""), "callback_data": "invitees"}])
        keyboard.append([{"text": "◀ 返回背包", "callback_data": "bag"}])
        await self._edit(chat_id, message_id, "\n".join(lines), keyboard)

    async def _invite_confirm_view(self, chat_id: Any, message_id: int,
                                   member: dict[str, Any]) -> None:
        if self._registration is None:
            await self._edit(chat_id, message_id, "邀请功能暂未开放。", self.bag_back())
            return
        user_id = str(member.get("emby_user_id") or "")
        quota = None
        with contextlib.suppress(Exception):
            quota = self._registration.invite_quota(user_id)
        if not quota or quota <= 0:
            await self._invites_view(chat_id, message_id, member, mint=False)
            return
        body = (
            "🎫 <b>确认生成邀请码</b>\n\n"
            "<blockquote>"
            f"当前剩余名额：<b>{quota}</b>\n"
            "确认后将消耗 <b>1</b> 个邀请名额，生成一枚单次注册邀请码。"
            "</blockquote>"
        )
        keyboard = [
            [{"text": "✅ 确认生成（扣 1 名额）", "callback_data": "invite_new"}],
            [{"text": "◀ 取消返回", "callback_data": "invites"}],
        ]
        await self._edit(chat_id, message_id, body, keyboard)

    # -- points ---------------------------------------------------------------

    def _plugin(self, plugin_id: str) -> Any:
        if self._plugins is None:
            return None
        with contextlib.suppress(Exception):
            return self._plugins.get(plugin_id)
        return None

    def _balance(self, user_id: str) -> int | str:
        # This helper is display-only; unavailable points are never a zero balance.
        if self._points is not None:
            with contextlib.suppress(Exception):
                return int(self._points.balance(user_id))
        return '暂不可用'

    def _bag_text(self, member: dict[str, Any]) -> str:
        user_id = str(member.get('emby_user_id') or '')
        lines = ['🎒 <b>背包</b>', '', f'🪙 积分 <b>{self._balance(user_id)}</b>']
        counts = []
        with contextlib.suppress(Exception):
            if self._inventory:
                unused = sum(1 for row in self._inventory.items(user_id)
                             if row['used_at'] is None and row['spec']['kind'] != 'custom')
                counts.append(f'📦 未使用道具 {unused} 件')
        with contextlib.suppress(Exception):
            if self._titles:
                now = time.time()
                owned = [row for row in self._titles.titles(user_id) if row['revoked_at'] is None
                         and (row['expires_at'] is None or row['expires_at'] > now)]
                worn = next((row['tag'] for row in owned if row['worn']), None)
                counts.append(f'🏷️ 称号 {len(owned)} 个' + (f" · 佩戴中「{escape(worn)}」" if worn else ''))
        return '\n'.join(lines + counts)

    def _points_text(self, member: dict[str, Any], page: int = 0) -> str:
        text, _ = self._points_view_data(member, page=page)
        return text

    def _points_view_data(self, member: dict[str, Any], page: int = 0
                          ) -> tuple[str, list[list[dict[str, str]]]]:
        """Balance plus paginated ledger rows (10 per page)."""
        user_id = str(member.get("emby_user_id") or "")
        head = f"📜 <b>积分流水</b>\n\n🪙 余额 <b>{self._balance(user_id)}</b> 积分"
        rows: list[dict[str, Any]] | None = None
        if self._points is not None:
            with contextlib.suppress(Exception):
                rows = self._points.ledger(user_id, limit=200)
        pager: list[dict[str, str]] = []
        if rows:
            page_size = 10
            pages = max(1, (len(rows) + page_size - 1) // page_size)
            page = max(0, min(int(page or 0), pages - 1))
            chunk = rows[page * page_size:(page + 1) * page_size]
            label = f"第 {page + 1}/{pages} 页" if pages > 1 else f"最近 {len(chunk)} 条"
            entry_lines = []
            for row in chunk:
                delta = int(row.get("delta") or 0)
                when = time.strftime("%m-%d %H:%M",
                                     time.localtime(row.get("created_at") or 0))
                sign = "+" if delta > 0 else ""
                entry_lines.append(
                    f"{when} · {escape(str(row.get('reason_label') or row.get('reason')))} "
                    f"· <b>{sign}{delta}</b>")
            body = f"{head}\n\n<b>{label}</b>\n<blockquote>" + "\n".join(entry_lines) + "</blockquote>"
            if page > 0:
                pager.append({"text": "◀ 上一页", "callback_data": f"me_points:{page - 1}"})
            if page + 1 < pages:
                pager.append({"text": "下一页 ▶", "callback_data": f"me_points:{page + 1}"})
        else:
            tail = "\n⚠️ 流水暂不可用" if rows is None else "\n📭 暂无积分记录"
            body = head + tail
        keyboard: list[list[dict[str, str]]] = []
        if pager:
            keyboard.append(pager)
        keyboard.append([{"text": "🧾 兑换记录", "callback_data": "orders"}])
        keyboard.extend(self.bag_back())
        return body, keyboard

    @staticmethod
    def _checkin_command(text: str):
        return re.fullmatch(r"(?:签到|运气签到|/(?:签到|运气签到|checkin|luckcheckin)(?:@([A-Za-z0-9_]+))?)", text, re.IGNORECASE)

    async def _checkin_feedback(self, chat_id: Any, message_id: int,
                                text: str, name: str = "", keyboard=None) -> None:
        actor = _ACTOR.get()
        if _GROUP.get() and actor:
            text = f'<a href="tg://user?id={actor}">{escape(name or "发起人")}</a> 的签到\n\n' + text
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                   "disable_web_page_preview": True,
                   "reply_parameters": {"message_id": message_id}}
        if _THREAD.get():
            payload["message_thread_id"] = _THREAD.get()
        if keyboard:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        # A receipt is not a menu: do not edit or replace the user's old panel.
        result = await self._call("sendMessage", payload)
        self._capture_checkin_feedback(payload, result)
        if keyboard and isinstance(result, dict):
            self._remember_card_actor(chat_id, result.get("message_id"))

    async def _checkin(self, chat_id: Any, message_id: int,
                       member: dict[str, Any] | None, name: str = "", *, mode: str = "normal") -> None:
        async def feedback(text, keyboard=None):
            await self._checkin_feedback(chat_id, message_id, text, name, keyboard)

        if not member:
            await feedback("🔗 请先私聊Bot绑定账号再来签到")
            return
        plugin = self._plugin("checkin")
        if plugin is None:
            await feedback("⏳ 签到服务暂不可用，请稍后或联系管理员")
            return
        if not self._plugin_on("checkin"):
            await feedback("🛑 签到功能未开启，请联系管理员")
            return
        user_id = str(member.get("emby_user_id") or "")
        try:
            result = plugin.checkin(user_id, mode=mode) if mode != "normal" else plugin.checkin(user_id)
        except Exception as exc:  # noqa: BLE001 - shown to a member
            await feedback(f"❌ 签到失败，请稍后重试：{_public_error(exc)}")
            return
        if not result.get("ok"):
            saved = result.get('saved_result') or {}
            final = (f"\n✨ 今日最终奖励：<b>{saved['points']}</b>"
                     if saved.get('calculation_version') == 'dual-checkin-v1' else '')
            await feedback(
                f"📅 <b>{escape(str(result.get('reason') or '今天已签到'))}</b>\n"
                f"<blockquote>🪙 余额 <b>{result.get('balance', self._balance(user_id))}</b> 积分{final}</blockquote>")
            return
        detail = [f"🪙 积分 <b>{int(result.get('points') or 0):+d}</b> · 余额 <b>{result.get('balance')}</b>"]
        if result.get("calculation_version") == "dual-checkin-v1":
            detail.append(f"🔥 连续签到 <b>{result['streak']}</b> 天")
            if result.get("previous_points"):
                detail.append(f"🔄 覆盖原奖励 {result['previous_points']}，本次净调整 {result['delta']:+d}")
            if result.get("mode") == "normal":
                detail.append("🍀 /luckcheckin 运气签到：" + result['warning'])
            else:
                detail.append("🍀 今日运气结果已锁定，不可重抽或恢复普通")
        bonus = int(result.get("bonus") or 0)
        if bonus > 0:
            detail.append(f"🔥 连签奖励 <b>+{bonus}</b>")
        multiplier = int(result.get("multiplier") or 1)
        if multiplier > 1:
            detail.append(f"🍀 幸运 ×{multiplier}")
        if result.get('drop_spec'):
            detail.append('🎁 ' + escape(str(result['drop_spec'].get('name') or '道具')))
        await feedback("✅ <b>签到成功</b>\n<blockquote>" + "\n".join(detail) + "</blockquote>")

    def _node_snapshot(self) -> list[dict[str, Any]]:
        nodes: list[dict[str, Any]] = []
        with contextlib.suppress(Exception):
            if self._scheduler is not None:
                nodes = list(self._scheduler.snapshot() or [])
        return nodes

    async def _online_plays(self) -> int | None:
        """Count the same normalised playback sessions as the Web, not probe connections.

        The adapter already excludes idle/logged-in sessions. Paused playback stays
        included, just like /api/emby/sessions; node scheduling flags are irrelevant.
        """
        async def load() -> tuple[int | None]:
            try:
                sessions = await asyncio.wait_for(
                    self._emby.active_sessions(), timeout=PLAYBACK_COUNT_TIMEOUT)
                if not isinstance(sessions, list):
                    return (None,)
                return (len(sessions),)
            except Exception:  # noqa: BLE001 - an optional read must not break the line menu
                return (None,)

        # Wrap None so unavailable results also get a short TTL, without inventing
        # zero or falling back to node-probe estimates during an Emby outage.
        result = await self._online_plays_cache.resolve("emby:playback-count", load)
        return result[0]

    def _load_lines(self) -> list[str]:
        """Node utilisation and probe connections, not Emby playback-session counts.

        Internal node names stay here: member-facing addresses belong in
        the configured playback-line list.
        """
        nodes = self._node_snapshot()
        if not nodes:
            return ["暂无节点水位。"]
        rows = []
        for node in nodes:
            percent = round(float(node.get("utilisation") or 0) * 100)
            if not node.get("enabled", True) or node.get("manually_disabled"):
                mark = "⛔ 维护中"
            elif not node.get("ok", True):
                mark = "⚠️ 不可用"
            elif node.get('ok') is None or node.get('utilisation') is None:
                mark = '状态未知'
            elif percent >= 90:
                mark = f"🔴 {percent}%"
            elif percent >= 60:
                mark = f"🟡 {percent}%"
            else:
                mark = f"🟢 {percent}%"
            line = f"{escape(str(node.get('name') or '-'))} · {mark}"
            if node.get("active_streams") is not None:
                line += f" · {max(0, int(node['active_streams']))} 个连接"
            rows.append(line)
        return rows

    async def _server_overview(self) -> dict[str, Any]:
        async def load() -> dict[str, Any]:
            version = None
            online = None
            if self._emby is not None:
                info_fn = getattr(self._emby, "system_info", None)
                if callable(info_fn):
                    with contextlib.suppress(Exception):
                        info = await asyncio.wait_for(info_fn(), timeout=PLAYBACK_COUNT_TIMEOUT)
                        if isinstance(info, dict) and info.get("version"):
                            version = str(info["version"])
                raw_fn = getattr(self._emby, "active_sessions_raw", None)
                if callable(raw_fn):
                    with contextlib.suppress(Exception):
                        rows = await asyncio.wait_for(raw_fn(), timeout=PLAYBACK_COUNT_TIMEOUT)
                        if isinstance(rows, list):
                            online = len({str(s.get("UserId") or s.get("Id")) for s in rows if isinstance(s, dict) and (s.get("UserId") or s.get("Id"))})
            return {"version": version, "online": online}

        cache = getattr(self, "_emby_overview_cache", None)
        if cache is not None:
            return await cache.resolve("emby:overview", load)
        return await load()

    async def _library_stats_text(self) -> str:
        counts = None
        version = None
        if self._emby is not None:
            if callable(getattr(self._emby, "item_counts", None)):
                with contextlib.suppress(Exception):
                    counts = await asyncio.wait_for(self._emby.item_counts(), timeout=10)
            if callable(getattr(self._emby, "system_info", None)):
                with contextlib.suppress(Exception):
                    info = await asyncio.wait_for(self._emby.system_info(), timeout=5)
                    if isinstance(info, dict) and info.get("version"):
                        version = str(info["version"])
        if not isinstance(counts, dict):
            return "📊 <b>媒体库统计</b>\n\n暂时无法读取媒体库统计，请稍后刷新。"
        movies = int(counts.get("movies") or 0)
        series = int(counts.get("series") or 0)
        episodes = int(counts.get("episodes") or 0)
        albums = int(counts.get("albums") or 0)
        total = movies + series + episodes + albums
        head = "📊 <b>媒体库统计</b>" + (f" · Emby <code>{escape(version)}</code>" if version else "")
        body = [
            f"🎬 <b>电影</b>　<b>{movies:,}</b> 部 · 📺 <b>剧集</b>　<b>{series:,}</b> 部",
            f"💿 <b>单集</b>　<b>{episodes:,}</b> 集"
            + (f" · 🎵 <b>专辑</b>　<b>{albums:,}</b> 张" if albums else ""),
            f"📁 <b>影视总计</b>　<b>{total:,}</b> 项",
        ]
        return head + "\n<blockquote>" + "\n".join(body) + "</blockquote>"

    async def _nodes_text(self, member: dict[str, Any] | None = None) -> str:
        """Member-facing playback addresses, then optional node load.

        Custom lines are operator copy: labels and URLs are escaped, never
        treated as Telegram HTML. An empty list keeps the previous fallback
        (public Emby URL plus load) so existing deployments do not go blank.
        """
        cfg = self._cfg()
        eligible = bool(member and member.get("group_id") == WHITELIST_GROUP_ID
                        and member.get("state", member.get("status")) == "active")
        custom = [line for line in (cfg.get("playback_lines") or [])
                  if not line.get("whitelist_only") or eligible]
        note = str(cfg.get("playback_lines_note") or "").strip()
        show_load = bool(cfg.get("playback_lines_show_load", True))
        parts = ["🌐 <b>播放线路</b>"]
        if custom:
            boxes = []
            for item in custom:
                box_lines = [
                    f"<b>{escape(str(item.get('label') or ''))}</b>",
                    f"<code>{escape(str(item.get('url') or ''))}</code>",
                ]
                hint = str(item.get("hint") or "").strip()
                if hint:
                    box_lines.append(f"<i>{escape(hint)}</i>")
                boxes.append("<blockquote>" + "\n".join(box_lines) + "</blockquote>")
            parts.append("\n".join(boxes))
        else:
            server = str(cfg.get("emby_public_url") or "").strip()
            if server:
                parts.append(f"<blockquote>服务器：<code>{escape(server)}</code></blockquote>")
            elif not show_load:
                return "🌐 <b>播放线路</b>\n\n暂无线路信息。"
        status_lines = []
        if note:
            status_lines.append(escape(note).replace("\n", "\n"))
        online = await self._online_plays()
        if online is not None:
            status_lines.append(f"🟢 当前在线：<b>{online}</b> 路播放")
        else:
            status_lines.append("⚪ 当前在线：暂不可用，请稍后刷新。")
        if show_load:
            if custom or str(cfg.get("emby_public_url") or "").strip() or online is not None:
                status_lines.append("<b>节点水位</b>")
            status_lines.extend(self._load_lines())
        if status_lines:
            parts.append("<blockquote>" + "\n".join(status_lines) + "</blockquote>")
        text = "\n".join(parts).strip()
        return text if text != "🌐 <b>播放线路</b>" else "🌐 <b>播放线路</b>\n\n暂无线路信息。"

    def _watch_text(self, member: dict[str, Any]) -> str:
        if self._stats is None or not hasattr(self._stats, 'watch_summary'):
            return "观看统计：暂不可用"
        try:
            s = self._stats.watch_summary(str(member['emby_user_id']))
        except Exception:  # noqa: BLE001 - preserve failure diagnostics without breaking caller
            return "观看统计：暂不可用"
        return ("<b>观看记录</b>\n"
                f"近24小时：{duration(s.get('seconds_24h'))}\n"
                f"近30天：{duration(s.get('seconds_30d'))}\n"
                f"累计观看：{duration(s.get('recorded_seconds'))}"
                + ('\n' + escape(str(s.get('coverage_note'))) if s.get('coverage_note') else '')
                + ("\n当前播放待核验，暂不计时。" if s.get('unverified_playback_now') else ''))

    @staticmethod
    def _device_count_text(member: dict[str, Any]) -> str:
        count = member.get('device_count')
        value = f'{count} 组' if count is not None else '暂不可用'
        return (f'设备分组：{value}\n'
                '按设备名称归并（同账号跨播放器）\n'
                '非硬件唯一识别；空/未知按ID单计')

    async def _devices_view(self, member: dict[str, Any], *, notice: str = "") -> tuple[str, list[list[dict[str, Any]]]]:
        """Signed-in devices as Emby sees them, with one-tap Bot sign-out."""
        from app.modules.member_devices import ago_text, device_cap
        cap = device_cap(member)
        lines = ["📺 <b>我的设备</b>", ""]
        if notice:
            lines += [notice, ""]
        service = getattr(self, "_member_devices", None)
        try:
            devices = await service.for_user(str(member.get("emby_user_id"))) if service else None
        except Exception:  # noqa: BLE001 - unavailable is not "no devices"
            devices = None
        if devices is None:
            lines.append("暂时读不到设备列表，请稍后刷新。")
        elif not devices:
            lines.append("还没有已登录的设备。")
        else:
            lines.append(f"已登录 <b>{len(devices)}</b>" + (f" / {cap}" if cap else "") + " 台设备，按最近使用排序：")
            lines.append("")
            for device in devices[:10]:
                software = " ".join(v for v in (device["app"], device["version"]) if v)
                lines.append(f"· <b>{escape(device['name'])}</b>"
                             + (f" · {escape(software)}" if software else "")
                             + f" · {ago_text(device['last_active'])}")
            if len(devices) > 10:
                lines.append(f"……还有 {len(devices) - 10} 台")
        keyboard: list[list[dict[str, Any]]] = []
        if devices and not _GROUP.get():
            kick_btns = []
            for device in devices[:6]:
                did = str(device.get("id") or "")
                if did and len(f"dev_ask:{did}".encode()) <= 64:
                    short_name = str(device.get("name") or "设备")[:14]
                    kick_btns.append({"text": f"❌ 登出 {short_name}", "callback_data": f"dev_ask:{did}"})
            for i in range(0, len(kick_btns), 2):
                keyboard.append(kick_btns[i:i + 2])
        miniapp = str(self._cfg().get("miniapp_url") or "").strip()
        if devices is not None and cap:
            lines += ["", f"<i>最多同时登录 {cap} 台，超出会自动登出最久没用的。</i>"]
        if miniapp and not _GROUP.get():
            lines += ["", "<i>点击上方「❌ 登出」确认移除，或在会员面板管理设备。</i>"]
            keyboard.append([{"text": "📱 在会员面板管理设备", "web_app": {"url": miniapp + "?page=devices"}}])
        keyboard.append([{"text": "🔄 刷新", "callback_data": "devices"},
                         {"text": "◀ 我的账号", "callback_data": "me"}])
        return "\n".join(lines), keyboard

    async def _device_ask(self, chat_id: Any, message_id: int, member: dict[str, Any], device_id: str) -> None:
        if _GROUP.get() or not member:
            return
        from app.modules.member_devices import ago_text
        service = getattr(self, "_member_devices", None)
        uid = str(member.get("emby_user_id") or "")
        devices = None
        if service and device_id:
            with contextlib.suppress(Exception):
                devices = await service.for_user(uid)
        target = next((d for d in (devices or []) if str(d.get("id")) == str(device_id)), None)
        if not target:
            await self._edit(chat_id, message_id, *(await self._devices_view(member, notice="ℹ️ 该设备已不在登录列表中。")))
            return
        software = " ".join(v for v in (target.get("app"), target.get("version")) if v) or "—"
        body = (
            "📺 <b>确认登出设备</b>\n\n"
            "<blockquote>"
            f"设备：<b>{escape(str(target.get('name') or '设备'))}</b>\n"
            f"客户端：{escape(software)}\n"
            f"最近活跃：{ago_text(target.get('last_active'))}\n"
            "⚠️ 确认后该设备将立刻退出登录（正在播放的画面会中断），之后仍可用账号密码重新登录。"
            "</blockquote>"
        )
        kb = [
            [{"text": "✅ 确认登出该设备", "callback_data": f"dev_kick:{device_id}"}],
            [{"text": "◀ 取消返回设备列表", "callback_data": "devices"}],
        ]
        await self._edit(chat_id, message_id, body, kb)

    async def _device_kick(self, chat_id: Any, message_id: int, member: dict[str, Any], device_id: str) -> None:
        if _GROUP.get() or not member:
            return
        service = getattr(self, "_member_devices", None)
        uid = str(member.get("emby_user_id") or "")
        notice = ""
        if service is None or not device_id:
            notice = "⚠️ 设备服务暂不可用。"
        else:
            try:
                removed = await service.remove(uid, device_id)
                self._members.audit(f"tg:{member.get('tg_user_id') or chat_id}", "device.member_logout", uid,
                                    json.dumps({"name": removed.get("name"), "app": removed.get("app")}, ensure_ascii=False))
                notice = f"✅ 已登出设备：<b>{escape(str(removed.get('name') or '设备'))}</b>"
            except LookupError:
                notice = "ℹ️ 该设备已不在登录列表中。"
            except Exception:  # noqa: BLE001
                notice = "❌ 登出设备未确认成功，请稍后重试。"
        await self._edit(chat_id, message_id, *(await self._devices_view(member, notice=notice)))

    def _usage_text(self, member: dict[str, Any]) -> str:
        lines = [self._whitelist_decoration(member) + "📊 <b>权益与观看</b>", '',
                 *quota_lines(member, public=_GROUP.get()), *bandwidth_lines(member)]
        streams = member.get('max_streams')
        stream_text = ('暂不可用' if streams in (None, '') else
                       f'{int(streams)} 路' if int(streams) else '不限')
        lines.append(f"同时播放：{stream_text}")
        lines.extend([f"有效期：{_member_expiry_label(member)}", "", self._watch_text(member)])
        return '\n'.join(lines)

    # -- shop -----------------------------------------------------------------

    async def _shop_view(self, chat_id: Any, message_id: int,
                         member: dict[str, Any]) -> None:
        if self._shop is None:
            await self._edit(chat_id, message_id, "🛍️ 商城暂未开放", self.bag_back())
            return
        items: list[dict[str, Any]] = []
        with contextlib.suppress(Exception):
            items = self._shop.items(enabled_only=True)
        balance = self._balance(str(member.get("emby_user_id") or ""))
        if not items:
            await self._edit(
                chat_id, message_id,
                f"🛍️ <b>积分商城</b>\n🪙 余额 <b>{balance}</b> 积分\n\n"
                "📭 暂无商品", self.bag_back())
            return
        lines = [f"🛍️ <b>积分商城</b>\n🪙 余额 <b>{balance}</b> 积分\n"]
        keyboard: list[list[dict[str, str]]] = []
        for item in items:
            lines.append(
                f"📦 <b>{escape(str(item['name']))}</b> · {item['cost']} 积分"
                + (f"\n    {escape(str(item['description']))}" if item.get("description") else ""))
            keyboard.append([{
                "text": f"兑换 {item['name']}（{item['cost']} 积分）",
                "callback_data": f"buy:{item['id']}",
            }])
        keyboard.append([{"text": "◀ 返回背包", "callback_data": "bag"}])
        await self._edit(chat_id, message_id, "\n".join(lines), keyboard)

    async def _shop_confirm(self, chat_id: Any, message_id: int,
                            item_id: str) -> None:
        """Ask before spending. Points are earned slowly and spent in one tap."""
        item = None
        if self._shop is not None:
            with contextlib.suppress(Exception):
                item = self._shop.get(int(item_id))
        if not item or not item.get("enabled"):
            await self._edit(chat_id, message_id, "📭 该商品已下架", self.bag_back())
            return
        member = self._member_for_chat(_ACTOR.get() or str(chat_id))
        balance = self._balance(str((member or {}).get('emby_user_id') or ''))
        head = (f"🎁 <b>确认兑换</b>\n\n📦 {escape(str(item['name']))} · {item['amount']}{escape(str(item.get('unit') or ''))}\n"
                f"💰 {item['cost']} 积分（余额 {balance}）\n")
        if isinstance(balance, int) and balance < int(item['cost']):
            await self._edit(chat_id, message_id,
                             head + f"\n🚫 积分不足，还差 {int(item['cost']) - balance} 积分。",
                             [[{"text": "◀ 返回商城", "callback_data": "shop"}]])
            return
        self._pending[self._pkey(chat_id)] = ('shop_confirm', time.time() + 120,
            {'request_id': secrets.token_hex(16), 'item': item, 'user_id': (member or {}).get('emby_user_id'), 'message_id': message_id})
        days = int(item.get('duration_days') or 0)
        await self._edit(
            chat_id, message_id,
            head
            + (f"📬 兑换后私聊发送使用说明，背包保留 {item['retention_days']} 天。\n<i>说明送达不代表服务已完成。</i>"
               if item['kind'] == 'custom' else
               "🎒 放入背包，使用时才生效。\n"
               + (f"⏳ 生效后持续 {days} 天。" if days else "⏳ 长期有效。")),
            [[{"text": "✅ 确认兑换", "callback_data": f"buyok:{item['id']}"},
              {"text": "取消", "callback_data": "shop"}]])

    async def _shop_redeem(self, chat_id: Any, message_id: int,
                           member: dict[str, Any], item_id: str) -> None:
        if self._shop is None:
            await self._edit(chat_id, message_id, "🛍️ 商城暂未开放", self.bag_back())
            return
        waiting = self._pending.pop(self._pkey(chat_id), None)
        extra = waiting[2] if waiting else {}
        if (not waiting or waiting[0] != 'shop_confirm' or waiting[1] <= time.time()
                or extra.get('user_id') != member.get('emby_user_id')
                or extra.get('message_id') != message_id
                or str((extra.get('item') or {}).get('id')) != str(item_id)):
            return
        if self._shop.get(int(item_id)) != extra.get('item'):
            await self._edit(chat_id, message_id, '商品信息已变化，未扣积分，请重新确认。',
                             [[{"text": "◀ 返回商城", "callback_data": "shop"}]])
            return
        try:
            result = self._shop.redeem(
                str(member.get("emby_user_id") or ""), int(item_id),
                actor="telegram", request_id=extra["request_id"], expected_spec=extra['item'])
        except Exception as exc:  # noqa: BLE001 - the reason is for the member
            await self._edit(chat_id, message_id, f"❌ 兑换失败：{_public_error(exc)}",
                             [[{"text": "◀ 返回商城", "callback_data": "shop"}]])
            return
        # All supported products enter the bag. No member policy changes until
        # actual card use; custom sends only its paid instruction snapshot.
        notice = ''
        item = result.get("item") or {}
        if item.get('kind') == 'custom':
            delivered = await self._send_custom_notice(member, result['card_id'])
            if not delivered:
                notice += '\n\n⚠ 使用说明未确认送达，内容已保存。可在「我的道具」重新查看，不会重复扣分。'
        await self.send_message(
            chat_id,
            f"✅ <b>兑换成功</b>\n\n📦 {escape(str(item.get('name')))}\n"
            f"🎒 {escape(str(result.get('granted')))}\n"
            f"💰 已扣 {result.get('cost')} 积分 · 余额 <b>{result.get('balance')}</b>{notice}",
            [[{"text": "📦 我的道具", "callback_data": "inventory"},
              {"text": "🛍️ 继续兑换", "callback_data": "shop"}],
             *self.bag_back()], reply_to_message_id=message_id)

    async def _send_custom_notice(self, member, card_id):
        user = str(member['emby_user_id'])
        current = self._members.get(user)
        tg = str(member.get('tg_user_id') or '')
        if not tg or not current or str(current.get('tg_user_id') or '') != tg:
            self._inventory.mark_notice(user, card_id, False)
            return False
        content = self._inventory.custom_notice(user, card_id)
        # Bound escaped chunks never split HTML entities or exceed Telegram's limit.
        chunks, chunk = [], ''
        for char in content['notice']:
            piece = escape(char)
            if len(chunk) + len(piece) > 3000:
                chunks.append(chunk)
                chunk = ''
            chunk += piece
        if chunk:
            chunks.append(chunk)
        sent = True
        for index, body in enumerate(chunks):
            header = f"📬 <b>{escape(content['name'])} · 购买后说明</b>\n\n" if index == 0 else ''
            try:
                posted = await self._call('sendMessage', {'chat_id': tg, 'text': header + body,
                    'parse_mode': 'HTML', 'disable_web_page_preview': True})
                ok = isinstance(posted, dict) and type(posted.get('message_id')) is int and posted['message_id'] > 0
            except Exception:  # noqa: BLE001 - delivery failure must not hide paid content
                ok = False
            if not ok:
                sent = False
                break
        self._inventory.mark_notice(user, card_id, sent)
        return sent

    async def _custom_notice_view(self, chat_id, member, card_id):
        try:
            delivered = await self._send_custom_notice(member, int(card_id))
            body = '📬 使用说明已发送到你的私聊。' if delivered else '⚠ 私聊发送未确认，说明仍保存在背包里。请确认没有屏蔽 Bot 后重试。'
        except (ValueError, TypeError):
            body = '说明不存在、不属于你，或已过保留期。'
        await self.send(chat_id, body, self.bag_back())

    async def _orders_view(self, chat_id: Any, message_id: int,
                           member: dict[str, Any], page: int = 0) -> None:
        rows: list[dict[str, Any]] = []
        if self._shop is not None:
            with contextlib.suppress(Exception):
                rows = self._shop.orders(
                    user_id=str(member.get("emby_user_id") or ""), limit=200)
        nav_tail = [[{"text": "📜 积分流水", "callback_data": "me_points"}], *self.bag_back()]
        if not rows:
            await self._edit(chat_id, message_id,
                             "🧾 <b>兑换记录</b>\n\n📭 还没有兑换过",
                             self.bag_back())
            return
        page_size = 10
        pages = max(1, (len(rows) + page_size - 1) // page_size)
        page = max(0, min(int(page or 0), pages - 1))
        chunk = rows[page * page_size:(page + 1) * page_size]
        head = "🧾 <b>兑换记录</b>" + (f" · 第 {page + 1}/{pages} 页" if pages > 1 else "")
        item_lines = []
        for row in chunk:
            when = time.strftime("%m-%d %H:%M",
                                 time.localtime(row.get("created_at") or 0))
            item_lines.append(
                f"{when} · <b>{escape(str(row.get('item_name') or '-'))}</b> · -{row.get('cost')} 积分")
        pager: list[dict[str, str]] = []
        if page > 0:
            pager.append({"text": "◀ 上一页", "callback_data": f"orders:{page - 1}"})
        if page + 1 < pages:
            pager.append({"text": "下一页 ▶", "callback_data": f"orders:{page + 1}"})
        keyboard: list[list[dict[str, str]]] = []
        if pager:
            keyboard.append(pager)
        keyboard.extend(nav_tail)
        await self._edit(chat_id, message_id, f"{head}\n<blockquote>" + "\n".join(item_lines) + "</blockquote>", keyboard)

    async def _inventory_view(self, chat_id, message_id, member, page=0):
        if not self._inventory:
            await self._edit(chat_id, message_id, '道具服务暂不可用', self.bag_back())
            return
        rows = sorted(self._inventory.items(member['emby_user_id']),
                      key=lambda r: (r['used_at'] is not None, -r['id']))
        pages = max(1, (len(rows) + 9) // 10)
        page = max(0, min(int(page), pages - 1))
        lines = ['📦 <b>我的道具</b>' + (f' · 第 {page+1}/{pages} 页' if pages > 1 else ''),
                 '<i>道具仅限本人使用，不可赠送。</i>\n']
        keyboard = []
        for row in rows[page*10:(page+1)*10]:
            spec = row['spec']
            name = f"<b>{escape(spec['name'])}</b> <code>#{row['id']}</code>"
            if spec['kind'] == 'custom':
                keep = time.strftime('%Y-%m-%d %H:%M', time.gmtime(row['expires_at']+8*3600))
                lines.append(f"📬 {name}")
                lines.append(f"    使用说明保留至 {keep}")
                if row['notice_state'] == 'failed':
                    lines.append('    ⚠ 私聊发送未确认，可点下方按钮重新查看')
                keyboard.append([{"text": f"📬 查看说明 #{row['id']}", "callback_data": f"notice:{row['id']}"}])
            elif row['used_at'] is None:
                term = f"生效后 {spec['duration_days']} 天" if spec['duration_days'] else '长期有效'
                lines.append(f"🆕 {name} · 未使用 · {term}")
                cb = f"card:{row['id']}" if spec['kind'] == 'title_card' else f"cardask:{row['id']}"
                keyboard.append([{"text": f"⚡ 使用 {spec['name']} #{row['id']}", "callback_data": cb}])
            else:
                expiry_str = (time.strftime('%Y-%m-%d %H:%M', time.gmtime(row['expires_at']+8*3600)) + ' 到期'
                              if row['expires_at'] else '长期有效')
                lines.append(f"✅ {name} · 已使用 · {expiry_str}")
            if row['expiry_error']:
                lines.append(f"    ⚠️ 异常：{escape(row['expiry_error'])}")
        if not rows:
            lines.append('📭 还没有道具，可以去积分商城看看。')
        pager = []
        if page > 0:
            pager.append({"text": '◀ 上一页', "callback_data": f'invpage:{page-1}'})
        if page+1 < pages:
            pager.append({"text": '下一页 ▶', "callback_data": f'invpage:{page+1}'})
        if pager:
            keyboard.append(pager)
        keyboard.append([{"text": '◀ 返回背包', "callback_data": 'bag'}])
        await self._edit(chat_id, message_id, '\n'.join(lines).strip(), keyboard)

    async def _card_ask(self, chat_id, message_id, member, card_id):
        try:
            row = next((r for r in self._inventory.items(member['emby_user_id']) if r['id'] == int(card_id)), None)
            if not row:
                raise ValueError('道具不存在')
            back = [[{"text": '◀ 返回我的道具', "callback_data": 'inventory'}]]
            if row['used_at'] is not None:
                await self._edit(chat_id, message_id, '这张卡已经使用过，没有重复扣除或发放。可在道具或称号页查看状态。', back)
                return
            spec = row['spec']
            if spec['kind'] == 'title_card':
                await self._card_use(chat_id, message_id, member, card_id)
                return
            term = f"生效后持续 {spec['duration_days']} 天" if spec.get('duration_days') else '长期有效'
            body = (
                "⚡ <b>确认使用道具</b>\n\n"
                "<blockquote>"
                f"道具：<b>{escape(spec['name'])}</b> <code>#{row['id']}</code>\n"
                f"时效：{term}\n"
                "确认后立即消耗并叠加对应权益。"
                "</blockquote>"
            )
            kb = [
                [{"text": f"✅ 确认使用 #{row['id']}", "callback_data": f"card:{row['id']}"}],
                [{"text": "◀ 取消返回", "callback_data": "inventory"}],
            ]
            await self._edit(chat_id, message_id, body, kb)
        except Exception as exc:  # noqa: BLE001
            await self._edit(chat_id, message_id, '操作失败：' + _public_error(exc),
                             [[{"text": '◀ 我的道具', "callback_data": 'inventory'}]])

    async def _card_use(self,chat_id,message_id,member,card_id):
        try:
            row = next((r for r in self._inventory.items(member['emby_user_id']) if r['id']==int(card_id)),None)
            if not row: raise ValueError('道具不存在')
            back = [[{"text": '◀ 我的道具', "callback_data": 'inventory'}]]
            if row['used_at'] is not None:
                await self._edit(chat_id,message_id,'这张卡已经使用过，没有重复扣除或发放。可在道具或称号页查看状态。',back)
                return
            if row['spec']['kind']=='title_card':
                self._pending[self._pkey(chat_id)] = ('title_create',time.time()+PENDING_TTL,
                    {"user_id": member['emby_user_id'],"card_id": int(card_id)})
                await self._edit(chat_id,message_id,'🏷️ <b>创建称号</b>\n\n请直接发送称号文字（1–16 个字，不含表情、链接，不得冒充管理）。\n'
                                 '创建后即消耗这张卡并开始计时；之后佩戴、切换都免费。',back)
                return
            result = self._inventory.use(member['emby_user_id'],int(card_id))
            notice = await self._after_member_change(member)
            await self._edit(chat_id,message_id,'✅ '+escape(result['granted'])+notice,back)
        except Exception as exc:  # noqa: BLE001 - safely render external fulfillment failures
            await self._edit(chat_id,message_id,'使用失败：'+_public_error(exc),[[{"text": '◀ 我的道具', "callback_data": 'inventory'}]])

    async def _titles_view(self, chat_id, message_id, member, page=0):
        if not self._titles:
            await self._edit(chat_id, message_id, '称号服务暂不可用', self.bag_back())
            return
        rows = [r for r in self._titles.titles(member['emby_user_id'])
                if r['revoked_at'] is None and (r['expires_at'] is None or r['expires_at'] > time.time())]
        pages = max(1, (len(rows)+19)//20)
        page = max(0, min(int(page), pages-1))
        lines = ['🏷️ <b>我的称号</b>' + (f' · 第 {page+1}/{pages} 页' if pages > 1 else ''),
                 '<i>佩戴、切换、取下都免费。</i>\n']
        keyboard = []
        for row in rows[page*20:(page+1)*20]:
            exp_text = '长期有效' if not row['expires_at'] else time.strftime('%Y-%m-%d %H:%M', time.gmtime(row['expires_at']+8*3600)) + ' 到期'
            status_text = ' · 佩戴中' if row['worn'] else ''
            lines.append(f"{'✅' if row['worn'] else '▫️'} <b>{escape(row['tag'])}</b>{status_text} · {exp_text}")
            keyboard.append([{"text": ('✓ 佩戴中：' if row['worn'] else '🏷️ 佩戴：') + row['tag'], "callback_data": f"wear:{row['id']}"}])
        tag_states = self._titles.states(member['emby_user_id'])
        if tag_states:
            lines.append("\n<b>群头衔同步</b>")
            for row in tag_states:
                status_desc = {'synced': '已同步到群', 'pending': '等待同步', 'retry': '网络波动，正在重试',
                               'protected': '管理员已手动设置，暂不覆盖', 'failed': '同步失败'}.get(row['status'], row['status'])
                err_desc = f"（{escape(row['error'])}）" if row['error'] else ""
                lines.append(f"· {status_desc}{err_desc}")
        if not rows:
            lines.append('📭 还没有称号。在积分商城兑换称号卡后即可创建。')
        pager = []
        if page > 0:
            pager.append({"text": '◀ 上一页', "callback_data": f'titlespage:{page-1}'})
        if page+1 < pages:
            pager.append({"text": '下一页 ▶', "callback_data": f'titlespage:{page+1}'})
        if pager:
            keyboard.append(pager)
        actions = []
        if any(row['worn'] for row in rows):
            actions.append({"text": '✕ 取下称号', "callback_data": 'wear:none'})
        if any(row['status'] in ('retry', 'failed', 'pending') for row in tag_states or ()):
            actions.append({"text": '🔄 重试同步', "callback_data": 'title_retry'})
        if actions:
            keyboard.append(actions)
        keyboard.append([{"text": '◀ 返回背包', "callback_data": 'bag'}])
        await self._edit(chat_id, message_id, '\n'.join(lines), keyboard)

    # -- transfer -------------------------------------------------------------

    async def _transfer_start(self, chat_id: Any, message_id: int) -> None:
        if not self._plugin_on("points_transfer"):
            await self._edit(chat_id, message_id, "转账功能未开启。",
                             self.member_menu())
            return
        self._pending[self._pkey(chat_id)] = (
            "transfer_to", time.time() + PENDING_TTL, {})
        await self._edit(
            chat_id, message_id,
            "💸 <b>积分转账</b>\n\n"
            "请直接发送收款人的 <b>@Telegram用户名</b>、<b>TG 数字 ID</b> 或 <b>Emby 用户名</b>。\n\n"
            "<i>10 分钟内有效，可随时点击下方按钮取消。</i>",
            [[{"text": "◀ 取消并返回背包", "callback_data": "bag"}]])

    async def _transfer_pick_target(self, chat_id: Any,
                                    member: dict[str, Any],
                                    username: str) -> None:
        target = None
        token = username.strip()
        with contextlib.suppress(Exception):
            target = self._find_target(token)
        if not target:
            with contextlib.suppress(Exception):
                target = self._members.find_by_username(token.lstrip("@"))
        if not target:
            await self._show(chat_id, f"❌ 找不到用户「{escape(username)}」，请核对对方的 @TG用户名 / TG ID / Emby 账号后重试。",
                             [[{"text": "🔄 重新输入收款人", "callback_data": "transfer"}], *self.bag_back()])
            return
        if str(target.get("emby_user_id")) == str(member.get("emby_user_id")):
            await self._show(chat_id, "❌ 不能转给自己。",
                             [[{"text": "🔄 重新输入收款人", "callback_data": "transfer"}], *self.bag_back()])
            return
        to_label = (str(target.get("tg_display_name") or "").strip()
                    or (f"@{target['tg_username']}" if target.get("tg_username") else "")
                    or str(target.get("username") or username))
        self._pending[self._pkey(chat_id)] = (
            "transfer_amount", time.time() + PENDING_TTL,
            {"to_id": str(target.get("emby_user_id")),
             "to_name": to_label})
        balance = self._balance(str(member.get("emby_user_id") or ""))
        await self._show(
            chat_id,
            f"💸 <b>积分转账</b>\n\n<blockquote>收款人：<b>{escape(to_label)}</b>\n"
            f"你的余额：<b>{balance}</b></blockquote>\n\n请直接发送要转出的积分正整数：",
            [[{"text": "◀ 取消并返回背包", "callback_data": "bag"}]])

    async def _transfer_pick_amount(self, chat_id: Any,
                                    member: dict[str, Any],
                                    extra: dict[str, Any], raw: str) -> None:
        plugin = self._plugin("points_transfer")
        if plugin is None:
            self._pending.pop(self._pkey(chat_id), None)
            await self._show(chat_id, "转账功能未开启。",
                             self._with_admin_row(self.member_menu(), member))
            return
        try:
            amount = int(str(raw).strip())
        except ValueError:
            await self._show(chat_id, "请输入一个正整数，例如 <code>50</code>。",
                             BACK_HOME)
            return
        ok, reason = plugin.can_transfer(
            str(member.get("emby_user_id") or ""), amount)
        if not ok:
            await self._show(chat_id, f"❌ {reason}", BACK_HOME)
            return
        fee = plugin.fee_for(amount)
        self._pending[self._pkey(chat_id)] = (
            "transfer_confirm", time.time() + PENDING_TTL,
            {**extra, "amount": amount, "fee": fee, "request_id": secrets.token_hex(16)})
        fee_line = f"\n手续费：{fee}（对方到账 {amount - fee}）"
        await self._show(
            chat_id,
            f"💸 <b>确认转账</b>\n收款人：<b>{escape(str(extra.get('to_name') or '—'))}</b>\n"
            f"数量：<b>{amount}</b>{fee_line}",
            [[{"text": "✅ 确认转账", "callback_data": "transfer_ok"},
              {"text": "取消", "callback_data": "home"}]])

    async def _transfer_execute(self, chat_id: Any, message_id: int,
                                member: dict[str, Any]) -> None:
        waiting = self._pending.pop(self._pkey(chat_id), None)
        plugin = self._plugin("points_transfer")
        if (not waiting or waiting[0] != "transfer_confirm" or waiting[1] <= time.time()
                or plugin is None or not self._plugin_on('points_transfer')):
            await self._edit(chat_id, message_id, "转账已取消或超时，请重新发起。",
                             self.member_menu())
            return
        extra = waiting[2]
        to_id = str(extra.get("to_id") or "")
        try:
            result = plugin.transfer(
                str(member.get("emby_user_id") or ""), to_id,
                int(extra.get("amount") or 0), request_id=extra["request_id"], expected_fee=extra["fee"])
        except Exception as exc:  # noqa: BLE001 - the reason is for the member
            await self._edit(chat_id, message_id, f"❌ 转账失败：{_public_error(exc)}",
                             self.member_menu())
            return
        sender_name = escape(str(member.get('username') or '—'))
        to_name = escape(str(extra.get('to_name') or '—'))
        await self._edit(
            chat_id, message_id,
            f"✅ <b>转账成功</b>\n付款人：<b>{sender_name}</b> ➜ 收款人：<b>{to_name}</b>\n"
            f"转出：<b>{result.get('amount')}</b>"
            + (f"（手续费 {result.get('fee')}）" if result.get("fee") else "")
            + f"\n对方到账：<b>{result.get('received')}</b>\n"
            f"你的余额：<b>{result.get('from_balance')}</b>",
            self.member_menu())
        # Telling the recipient is the difference between a transfer and a
        # number quietly changing. Best effort: a failed notification must not
        # undo a transfer that already committed.
        with contextlib.suppress(Exception):
            target = self._members.get(to_id)
            if target and target.get("tg_user_id"):
                await self.send(
                    str(target["tg_user_id"]),
                    f"💰 收到 <b>{escape(str(member.get('username') or '一位成员'))}</b> "
                    f"转来的 <b>{result.get('received')}</b> 积分\n"
                    f"当前余额：<b>{result.get('to_balance')}</b>")

    # -- claim / rebind requests ---------------------------------------------

    def _create_request(self, kind: str, tg_user_id: str, tg_username: str,
                        wanted: str) -> bool:
        # Retired unverified claim/rebind entry point. Only authenticated
        # Emby IDs may enter RebindingService.create().
        return False

    def pending_requests(self, limit: int = 100) -> list[dict[str, Any]]:
        if self._db is None:
            return []
        return self._db.query(
            "SELECT * FROM tg_requests WHERE status='pending' AND kind='rebind' "
            "AND verified_at IS NOT NULL AND expires_at>? ORDER BY created_at ASC LIMIT ?",
            (int(time.time()), max(1, min(limit, 500))))

    def review_request(self, request_id: int, approve: bool,
                       reviewer: str = "operator") -> dict[str, Any]:
        """Retired: callers must use review_rebind with live presence checks."""
        raise ValueError("认领已停用，请使用已验证的 TG 换绑审核。")

    # -- rankings -------------------------------------------------------------

    def _rankings_keyboard(self, days: int, member: dict[str, Any] | None
                            ) -> list[list[dict[str, str]]]:
        today = "● 今日" if days <= 1 else "今日"
        month = "● 近 30 天" if days > 1 else "近 30 天"
        return [
            [{"text": today, "callback_data": "top:1"},
             {"text": month, "callback_data": "top:30"}],
            [{"text": "◀ 返回", "callback_data": "home"}],
        ]

    @staticmethod
    def _rank_command_period(args: list[str]) -> tuple[int, bool] | None:
        if not args:
            return 1, False
        if len(args) != 1:
            return None
        token = args[0].casefold()
        if token in ('今日', '今天', '当日', 'today', '0'):
            return 1, True
        if token in ('昨日', '昨天', '日', 'yesterday', 'day', '1', '24'):
            return 1, False
        if token in ('周', '周榜', '近7天', 'week', 'weekly', '7', '168', '30', '720'):
            return 7, False
        return None

    def _today_board(self) -> dict[str, Any]:
        moment = time.time()
        if self._stats is not None:
            try:
                return self._stats.today_snapshot(now=moment)
            except Exception:  # noqa: BLE001 - failure is not an empty chart
                return {'now': moment, 'stamp': ranking_stamp(1, now=moment, today=True),
                        'users': [], 'movies': [], 'shows': [], 'unavailable': True}
        return {'now': moment, 'stamp': ranking_stamp(1, now=moment, today=True),
                'users': [], 'movies': [], 'shows': [], 'unavailable': True}

    def _remember_today_board(self, chat_id: Any, message_id: int, board: dict) -> None:
        self._sweep_pending()
        if len(self._today_rank_boards) >= 128:
            self._today_rank_boards.pop(next(iter(self._today_rank_boards)))
        self._today_rank_boards[(str(chat_id), int(message_id))] = (time.time()+PENDING_TTL, board)

    @staticmethod
    def _title_watch_time(row: dict[str, Any]) -> str:
        if row.get('seconds') is not None:
            return duration(int(row['seconds']))
        if row.get('hours') is not None:
            return duration(int(row['hours'] * 3600))
        return '时长未记录'

    def _rankings_text(self, days: int = 1, *, today: bool = False, board: dict | None = None) -> str:
        """Movie/series bulletin ranked by accumulated watched seconds.

        The separate watcher chart ranks members, not titles.
        days=1 is yesterday's complete local calendar day.
        """
        days = max(1, int(days or 1))
        board = (board or self._today_board()) if today else None
        stamp = board['stamp'] if today else ranking_stamp(days)
        if today:
            title = '今日影片榜'
        elif days <= 1:
            title = "播放日榜"
        elif days <= 7:
            title = "播放周榜"
        else:
            title = f"近 {days} 天播放榜"
        lines = [f"🏆 <b>{title}</b>\n📅 {stamp}\n"]
        movies: list[dict[str, Any]] = []
        shows: list[dict[str, Any]] = []
        if today:
            if board.get('unavailable'):
                return '\n'.join([*lines, '⏳ 排行统计暂时不可用'])
            movies, shows = board['movies'], board['shows']
        elif self._stats is not None:
            try:
                movies, shows = self._stats.top_titles_split(
                    days=days, limit=10, calendar=True)
            except Exception:  # noqa: BLE001 - unavailable is not an empty chart
                lines.append("⏳ 排行统计暂时不可用")
                return "\n".join(lines)
        if movies:
            lines.append("🎬 <b>电影</b>")
            for i, row in enumerate(movies, 1):
                lines.append(
                    f"{i}. {escape(short_label(row.get('title')))} · "
                    f"{self._title_watch_time(row)} · {int(row.get('plays') or 0)} 次")
            lines.append("")
        if shows:
            lines.append("📺 <b>电视剧</b>")
            for i, row in enumerate(shows, 1):
                lines.append(
                    f"{i}. {escape(short_label(row.get('title')))} · "
                    f"{self._title_watch_time(row)} · {int(row.get('plays') or 0)} 次")
            lines.append("")
        while lines and not lines[-1]:
            lines.pop()
        if not movies and not shows:
            lines.append("📭 暂无排行数据")
        return "\n".join(lines)

    def _watch_rank_pages(self, days: int = 1, page_size: int = 10, *,
                          today: bool = False, board: dict | None = None) -> list[str]:
        """Every member with watch time, ten names per page like EmbyBoss."""
        days = max(1, int(days or 1))
        board = (board or self._today_board()) if today else None
        stamp = board['stamp'] if today else ranking_stamp(days)
        heading = '🏆 <b>今日观影榜</b>' if today else f"🏆 <b>{days} 天观影榜</b>"
        rows: list[dict[str, Any]] = []
        if today:
            if board.get('unavailable'):
                return [f'{heading}\n\n⏳ 观影统计暂时不可用\n\n#UPlaysRank  {stamp}']
            rows = [dict(r) for r in board['users']]
        elif self._stats is not None:
            try:
                rows = self._stats.top_users(days=days, limit=5000, calendar=True)
            except Exception:  # noqa: BLE001 - unavailable is not zero viewing
                return [f"{heading}\n\n⏳ 观影统计暂时不可用\n\n#UPlaysRank  {stamp}"]
        for row in rows:
            profile = self._tg_profiles.get(str(row.get("tg_user_id") or ""))
            if not profile:
                continue
            row["tg_username"] = profile.get("username", "")
            if profile.get("display_name"):
                row["tg_display_name"] = profile["display_name"]
        medals = ("🥇", "🥈", "🥉")
        pages: list[str] = []
        size = max(1, int(page_size or 10))
        if not rows:
            return [f"{heading}\n\n📭 暂无排行数据\n\n#UPlaysRank  {stamp}"]
        for start in range(0, len(rows), size):
            chunk = rows[start:start + size]
            lines = [heading, ""]
            for offset, row in enumerate(chunk):
                rank = start + offset + 1
                medal = medals[rank - 1] if rank <= 3 else "🏅"
                # Telegram counts caption length after HTML parsing. Bound
                # labels, not raw HTML, so ten clickable names fit without
                # cutting an entity or closing tag (including emoji names).
                invisible = ' \u200b\u200c\u200d\ufeff\u3164\u2800\u115f\u1160'
                label = (str(row.get('tg_display_name') or '').strip(invisible)
                         or str(row.get('tg_username') or '').strip(invisible)
                         or ('Telegram用户' if row.get('tg_user_id') else '未绑定'))
                visible = dict(row)
                if len(label.encode('utf-16-le')) // 2 > 40:
                    visible['tg_display_name'] = short_label(label, 40)
                name = watch_rank_mention(visible)
                if str(row.get("group_id") or "") == WHITELIST_GROUP_ID:
                    name += f" · {tg_realm_emoji('wl', '💠')}白名单"
                lines.append(
                    f"{medal} {rank}. {name} · {duration(int(row.get('seconds') or (row.get('hours') or 0) * 3600))}")
            lines.append("")
            lines.append(f"#UPlaysRank  {stamp}")
            pages.append("\n".join(lines))
        return pages

    def _watch_rank_keyboard(self, page: int, total: int, days: int, *, today: bool = False) -> list[list[dict[str, str]]]:
        """Numbered pager like EmbyBoss plays_list_button, plus private board switchers."""
        page = max(1, int(page or 1))
        total = max(1, int(total or 1))
        days = max(1, int(days or 1))
        if total <= 8:
            numbers = list(range(1, total + 1))
        else:
            window = {1, total, page, page - 1, page + 1, page - 2, page + 2}
            numbers = [n for n in range(1, total + 1) if n in window]
            if page > 4:
                numbers = [1, 0] + [n for n in numbers if n != 1]
            if page < total - 3:
                numbers = [n for n in numbers if n != total] + [0, total]
        suffix = '_today' if today else ''
        row: list[dict[str, str]] = []
        for n in numbers:
            if n == 0:
                row.append({"text": "…", "callback_data": f"urank:{page}_{days}{suffix}"})
                continue
            label = f"·{n}·" if n == page else str(n)
            row.append({"text": label, "callback_data": f"urank:{n}_{days}{suffix}"})
        extra = [{"text": "❌ 关闭", "callback_data": "urank_close"}]
        if total > 5:
            if page - 5 >= 1:
                extra.append({"text": "⏮️ -5", "callback_data": f"urank:{page - 5}_{days}{suffix}"})
            if page + 5 <= total:
                extra.append({"text": "⏭️ +5", "callback_data": f"urank:{page + 5}_{days}{suffix}"})
        navigation: list[list[dict[str, str]]] = []
        if _SESSION.get() is not None and not _GROUP.get():
            pts_cb = "points_board" if self._plugin_on("points_ranking") else "points_rank"
            navigation.append([
                {"text": "● 今日榜" if today else "今日榜", "callback_data": "watch_today"},
                {"text": "● 昨日榜" if (not today and days == 1) else "昨日榜", "callback_data": "watch_yesterday"},
                {"text": "● 7天周榜" if (not today and days >= 7) else "7天周榜", "callback_data": "watch_week"},
            ])
            navigation.append([
                {"text": "🎬 影片热度", "callback_data": "titles_rank"},
                {"text": "💰 积分排行", "callback_data": pts_cb},
            ])
            navigation += BACK_HOME
        return [*navigation, row, extra]

    @staticmethod
    def _split_bulletin(text: str, limit: int = 1000) -> list[str]:
        rest = text or ""
        parts: list[str] = []
        while rest:
            if len(rest) <= limit:
                parts.append(rest)
                break
            cut = rest.rfind("\n", 0, limit)
            if cut <= 0:
                # Source templates bound individual labels. Never cut a long
                # HTML line through an entity/tag even if a caller exceeds it.
                cut = rest.find('\n')
                if cut <= 0:
                    cut = len(rest)
            parts.append(rest[:cut].rstrip())
            rest = rest[cut:].lstrip("\n")
        return parts or [""]

    # -- admin commands -------------------------------------------------------

    def is_admin(self, member: dict[str, Any] | None) -> bool:
        """Admin is a role on a linked account, not a separate id list.

        The operator already grants 'admin' in the panel to let someone log
        in; a second list of privileged Telegram ids would be one more thing
        to keep in sync, and the two would eventually disagree about who is
        an admin.
        """
        return bool(member) and "admin" in (member.get("roles") or [])

    def _admin_panel(self, chat_id: Any, message_id: Any = None) -> dict[str, Any] | None:
        mid = message_id or self._panel.get(self._pkey(chat_id))
        return self._admin_panels.get((str(chat_id), int(mid))) if mid else None

    def _remember_admin_panel(self, chat_id: Any, target: dict[str, Any], actor: str) -> None:
        mid = self._panel.get(self._pkey(chat_id))
        if not mid:
            return  # a failed first send must not create an actionable card
        owner = _ACTOR.get() or str(chat_id)
        reviewer = self._member_for_chat(owner) or {}
        key = (str(chat_id), int(mid))
        self._admin_panels[key] = {
            'owner': owner, 'reviewer_id': reviewer.get('emby_user_id'),
            'session': self._pkey(chat_id), 'user_id': str(target.get('emby_user_id') or ''),
            'tg_id': str(target.get('tg_user_id') or ''), 'actor': actor,
            'expires': time.time() + PENDING_TTL,
            'pending': self._pending.get(self._pkey(chat_id)),
        }

    def _admin_panel_authorized(self, panel: dict[str, Any], tg_id: str) -> bool:
        reviewer = self._member_for_chat(tg_id)
        return (panel['owner'] == str(tg_id) and panel['session'] == _SESSION.get()
                and self.is_admin(reviewer)
                and reviewer['emby_user_id'] == panel['reviewer_id'])

    def _save_admin_pending(self, chat_id: Any) -> None:
        panel = self._admin_panel(chat_id)
        if panel:
            panel['pending'] = self._pending.get(self._pkey(chat_id))

    async def _return_admin_target(self, chat_id: Any, message_id: int,
                                    notice: str = '') -> None:
        panel = self._admin_panel(chat_id, message_id)
        if not panel:
            return
        self._pending.pop(self._pkey(chat_id), None)  # returning cancels a draft/confirmation
        if panel['user_id']:
            target = self._members.get(panel['user_id'])
            if target:
                await self._admin_show_user(chat_id, target, panel['actor'], notice)
                return
            await self._edit(chat_id, message_id, '管理目标已不存在；未执行其他账号的操作。',
                             [[{'text': '管理入口', 'callback_data': 'admin_root'},
                               {'text': '关闭', 'callback_data': 'panel_close'}]])
        else:
            await self._admin_lookup(chat_id, panel['tg_id'], panel['actor'])

    def _target_back(self) -> list[list[dict[str, str]]]:
        return [[{'text': '◀ 返回目标账号 / 取消', 'callback_data': 'admin_card'}]]

    def _private_button(self, payload: str = '', label: str = '在私聊打开') -> list[list[dict[str, str]]]:
        payload = payload if re.fullmatch(r'[A-Za-z0-9_-]{1,64}', payload) else ''
        link = self._private_link(payload)
        return [[{'text': label, 'url': link}]] if link else []

    def admin_menu(self) -> list[list[dict[str, str]]]:
        """What embyboss put on the 管理 panel, minus the slash-command memory."""
        if _GROUP.get():
            return [[{'text': '🔍 查找其他账号', 'callback_data': 'admin_find'},
                     {'text': '关闭', 'callback_data': 'panel_close'}],
                    *self._private_button('manage', '完整管理 · 私聊')]
        return [
            [{"text": "🔍 查找 / 赠送开号", "callback_data": "admin_find"},
             {"text": "📋 求片队列", "callback_data": "admin_reqs"}],
            [{"text": "🎟 生成卡密", "callback_data": "admin_code"},
             {"text": "✅ 预授权注册", "callback_data": "admin_auth"}],
            [{"text": "◀ 我的首页", "callback_data": "personal_home"}],
        ]

    @staticmethod
    def _admin_access_action(access: dict[str, Any] | None) -> str:
        access = access or {}
        status, remote = access.get("status"), access.get("emby_disabled")
        if remote is not True and remote is not False:
            return ""  # An unknown remote observation never chooses an action.
        if remote is True or status == 'suspended':
            return "admin_enable"  # Explicitly release either actual disable source.
        return "admin_disable" if status in ('active', 'pending') else ''

    def _user_admin_keyboard(self, user_id: str, access=None) -> list[list[dict[str, str]]]:
        action = self._admin_access_action(access)
        second = [{"text": "⛔ 禁用账号" if action == "admin_disable" else "🔓 解除禁用",
                   "callback_data": action}] if action else []
        return [[{"text": "⏳ 续期", "callback_data": "admin_renew"},
                 {"text": "💰 调整积分", "callback_data": "admin_score"},
                 {"text": "👥 用户组", "callback_data": "admin_groups"}],
                [*second, {"text": "🗑 删除账号", "callback_data": "admin_rm"}],
                [{"text": "🔄 刷新", "callback_data": "admin_card"},
                 {"text": "关闭", "callback_data": "panel_close"}]]

    async def _admin_read_access(self, target):
        if self._restrictions is None:
            return {'status': target.get('status'), 'emby_disabled': None}
        uid = str(target.get('emby_user_id') or '')
        try:
            remote = await self._restrictions.user(uid)
        except Exception:  # noqa: BLE001 - observational read cannot imply enabled
            remote = None
        return self._restrictions.access_state(uid, remote, available=remote is not None)

    @classmethod
    def _admin_access_lines(cls, access: dict[str, Any]) -> list[str]:
        local = '已封禁' if access.get('status') == 'suspended' else '未封禁'
        remote = ('未知，请刷新核实' if access.get('emby_disabled') is None else
                  '已禁用' if access['emby_disabled'] else '未禁用')
        limits = '、'.join(access.get('remaining_restrictions') or []) or '无'
        lines = [f"本地封禁：{local} · Emby：{remote}", f"其他限制：{escape(limits)}"]
        if not cls._admin_access_action(access):
            lines.append('禁用状态暂不可用；请刷新核实。')
        return lines

    def _user_card(self, target: dict[str, Any]) -> str:
        return self._member_admin_card(target, public=bool(_GROUP.get()), access_lines=target.get('_access_lines'))

    def _hold_admin_user(self, chat_id: Any, target: dict[str, Any],
                         actor: str) -> None:
        self._pending[self._pkey(chat_id)] = (
            "admin_user", time.time() + PENDING_TTL,
            {"user_id": str(target.get("emby_user_id")),
             "username": str(target.get("username") or ""),
             "actor": actor,
             "message_id": self._panel.get(self._pkey(chat_id))})

    async def _admin_home(self, chat_id: Any, message_id: int,
                          member: dict[str, Any] | None) -> None:
        if not self.is_admin(member):
            await self._edit(chat_id, message_id, "⛔ 无权限。")
            return
        self._pending.pop(self._pkey(chat_id), None)
        summary = "🛠 <b>管理</b>\n请先查找用户。"
        if self._db is not None and not _GROUP.get():
            with contextlib.suppress(Exception):
                total = (self._db.one("SELECT COUNT(*) AS n FROM members") or {}).get("n", 0)
                wl = (self._db.one("SELECT COUNT(*) AS n FROM members WHERE group_id=?", (WHITELIST_GROUP_ID,)) or {}).get("n", 0)
                open_reqs = (self._db.one("SELECT COUNT(*) AS n FROM media_requests WHERE status='open'") or {}).get("n", 0)
                summary = (
                    "🛠 <b>管理</b>\n"
                    f"<blockquote>👥 会员 <b>{total}</b>（{tg_realm_emoji('wl', '💠')}白名单 <b>{wl}</b>） · 📋 待审求片 <b>{open_reqs}</b></blockquote>"
                    "请先查找用户，或使用下方快捷管理功能。"
                )
        await self._edit(
            chat_id, message_id,
            summary,
            self.admin_menu() + (self._target_back() if self._admin_panel(chat_id, message_id) else []))

    async def _admin_prompt_find(self, chat_id: Any, message_id: int,
                                 member: dict[str, Any] | None) -> None:
        if not self.is_admin(member):
            await self._edit(chat_id, message_id, "⛔ 无权限。")
            return
        self._pending[self._pkey(chat_id)] = ("admin_find", time.time() + PENDING_TTL, {'message_id': message_id})
        await self._edit(
            chat_id, message_id,
            "🔍 <b>查找用户 / 赠送开号</b>\n\n"
            "请发送 Telegram 数字 ID、Emby 用户名或已绑定的 @Telegram 用户名。\n"
            "也可以转发对方的消息；若隐藏了转发身份，请使用数字 ID。\n\n"
            + ("群聊请回复本条消息提交查询，避免与其他管理卡混淆。\n" if _GROUP.get() else "")
            + "<i>发送 /start 可取消。</i>",
            [[{"text": "◀ 返回管理", "callback_data": "admin"}]])

    async def _admin_lookup(self, chat_id: Any, query: str, actor: str) -> bool | None:
        target = self._find_target(query)
        if target:
            return await self._admin_show_user(chat_id, target, actor)
        tg_id = str(query).strip()
        if not tg_id.isdigit() or not (0 < int(tg_id) < 2**63):
            await self._show(chat_id, "🔍 找不到该用户，未注册请用 TG数字ID",
                             [[{"text": "◀ 返回管理", "callback_data": "admin"}]])
            return
        tg_id = str(int(tg_id))
        previous = self._admin_panel(chat_id)
        if previous and (previous['user_id'] or previous['tg_id'] != tg_id):
            self._panel.pop(self._pkey(chat_id), None)
        grant = self._registration.get_grant(tg_id) if self._registration else None
        status = "已有待领取资格" if grant and not grant.get("used_at") else "暂无注册资格"
        await self._show(
            chat_id, f"👤 <b>Telegram 用户</b>\n🆔 <code>{tg_id}</code>\n"
            f"🆕 尚未注册 · {status}",
            [[{"text": "🎁 赠送开号", "callback_data": "admin_gift"}]]
            + [[{'text': '刷新目标', 'callback_data': 'admin_card'},
                {'text': '管理入口', 'callback_data': 'admin_root'}]])
        self._pending[self._pkey(chat_id)] = (
            "admin_person", time.time() + PENDING_TTL,
            {"tg_id": tg_id, "message_id": self._panel.get(self._pkey(chat_id)), "actor": actor})
        self._remember_admin_panel(chat_id, {'tg_user_id': tg_id}, actor)

    async def _friendly_tg_label(self, tg_id: str) -> str:
        """Best-effort human label for a Telegram user: @username, display
        name, or the bare ID when nothing better is reachable. A failed
        lookup must never block the admin action it only decorates."""
        try:
            profile = await self._tg_profile(str(tg_id))
        except Exception:  # noqa: BLE001 - label is cosmetic
            profile = {}
        handle = str((profile or {}).get('username') or '').strip().lstrip('@')
        if handle:
            return '@' + handle
        display = str((profile or {}).get('display_name') or '').strip()
        if display:
            return display
        return 'TG ' + str(tg_id)

    async def _admin_gift(self, chat_id: Any, message_id: int,
                          member: dict[str, Any] | None, data: str) -> None:
        if not self.is_admin(member):
            await self._edit(chat_id, message_id, "⛔ 无权限。")
            return
        waiting = self._pending.get(self._pkey(chat_id))
        if (not waiting or waiting[0] not in ("admin_person", "admin_gift_confirm")
                or waiting[1] < time.time()):
            return
        extra = waiting[2]
        if extra.get("message_id") != message_id:
            return
        target = str(extra.get("tg_id") or "")
        if self._member_for_chat(target):
            self._pending.pop(self._pkey(chat_id), None)
            await self._edit(chat_id, message_id, "对方已有账号，不能重复赠送开号。请重新 /kk 查询。")
            return
        if self._registration is None:
            await self._edit(chat_id, message_id, "注册服务不可用。", self.admin_menu())
            return
        if _GROUP.get() and not self._start_link('gift'):
            await self._edit(chat_id, message_id, "暂时无法生成 Bot 私聊入口，未发放资格，请稍后重新查询。")
            return
        group, days = self._registration.gift_terms(target)
        duration = f"{days} 天" if days else "永久"
        group_row = self._groups.get(group) if self._groups and group else None
        group_name = escape(str((group_row or {}).get("name") or group or "未设置"))
        if data == "admin_gift":
            nonce = secrets.token_hex(6)
            self._pending[self._pkey(chat_id)] = (
                "admin_gift_confirm", time.time() + 120,
                {**extra, "nonce": nonce, "group": group, "days": days})
            await self._edit(
                chat_id, message_id,
                f"🎁 <b>赠送开号资格</b>\n\n接收人：<code>{target}</code>\n"
                f"用户组：{group_name}\n权益：{duration}（注册成功后起算）\n\n"
                "只允许该 Telegram 领取，不会立即创建账号。\n"
                + ("确认后在本群发布领取按钮；仍须满足当前注册准入条件。" if _GROUP.get()
                   else "确认后生成链接，由你转发；仍须满足当前注册准入条件。"),
                [[{"text": "确认赠送", "callback_data": f"admin_gift_ok:{nonce}"},
                  {"text": "取消", "callback_data": "admin"}]])
            return
        if waiting[0] != "admin_gift_confirm" or data != f"admin_gift_ok:{extra.get('nonce')}":
            return
        self._pending.pop(self._pkey(chat_id), None)
        if (group, days) != (extra.get("group"), extra.get("days")):
            await self._edit(chat_id, message_id, "注册权益已变化，请重新查找并确认。", self.admin_menu())
            return
        previous = self._registration.get_grant(target)
        try:
            origin = ({'chat_id': str(chat_id), 'message_id': message_id,
                       'thread_id': _THREAD.get(), 'bot_id': self._token().split(':', 1)[0]}
                      if _GROUP.get() else None)
            issued = self._registration.issue_gift(target, self._admin_actor(member, ""), origin=origin)
        except ConfigError as exc:
            await self._edit(chat_id, message_id, f"❌ {escape(str(exc))}", self.admin_menu())
            return
        code = str(issued.get("gift_code") or "")
        if not previous or previous.get('gift_code') != code:
            self._members.audit(self._admin_actor(member, ""), "registration.gift", target,
                                f"group={group} days={days}")
        link = self._start_link(code)
        if _GROUP.get():
            issuer = str(member.get('tg_user_id') or _ACTOR.get())
            issuer_name = str(member.get('tg_username') or '')
            issuer_label = '@' + issuer_name if issuer_name else 'TG ' + issuer
            recipient_label = await self._friendly_tg_label(target)
            await self._edit(chat_id, message_id,
                f'🎁 <a href="tg://user?id={escape(issuer, quote=True)}">{escape(issuer_label)}</a> 为 '
                f'<a href="tg://user?id={target}">{escape(recipient_label)}</a> 赠送了一份注册资格\n'
                '点击下方领取，前往机器人完成注册。',
                [[{'text': '领取并注册', 'url': link}]])
            return
        buttons = [[{"text": "领取（本人）", "url": link}]] if link else []
        buttons.append([{"text": "◀ 返回管理", "callback_data": "admin"}])
        await self._edit(
            chat_id, message_id,
            f"✅ <b>赠送资格已准备好</b>\n\n接收人：<code>{target}</code>\n"
            f"用户组：{group_name} · {duration}\n\n"
            + (f"{escape(link)}\n\n" if link else f"领取码：<code>{code}</code>\n\n")
            + "请复制后转发给本人；未主动私信对方。", buttons)

    async def _admin_show_user(self, chat_id: Any, target: dict[str, Any],
                               actor: str, notice: str = '') -> bool:
        access = await self._admin_read_access(target)
        if access:
            target = {**target, '_access_lines': self._admin_access_lines(access)}
        previous = self._admin_panel(chat_id)
        if previous and previous['user_id'] != str(target.get('emby_user_id') or ''):
            # A card is never silently retargeted; late buttons still name the
            # account originally shown on that message.
            self._panel.pop(self._pkey(chat_id), None)
        self._hold_admin_user(chat_id, target, actor)
        shown = await self._show(chat_id, self._user_card(target) + notice,
                                 self._user_admin_keyboard(str(target.get("emby_user_id")), access))
        waiting = self._pending.get(self._pkey(chat_id))
        if waiting and waiting[0] == "admin_user":
            waiting[2]["message_id"] = self._panel.get(self._pkey(chat_id))
        self._remember_admin_panel(chat_id, target, actor)
        return shown

    def _admin_held_target(self, chat_id: Any) -> tuple[dict[str, Any] | None, str]:
        panel = self._admin_panel(chat_id)
        if panel and panel['expires'] > time.time():
            return self._members.get(panel['user_id']), panel['actor']
        waiting = self._pending.get(self._pkey(chat_id))
        if not waiting or waiting[0] != "admin_user" or waiting[1] <= time.time():
            return None, ""
        extra = waiting[2] or {}
        target = self._members.get(str(extra.get("user_id") or ""))
        return target, str(extra.get("actor") or "tg:admin")

    async def _admin_handle_text(self, chat_id: Any, member: dict[str, Any] | None,
                                 kind: str, extra: dict[str, Any], text: str) -> None:
        if not self.is_admin(member):
            self._pending.pop(self._pkey(chat_id), None)
            await self._show(chat_id, "⛔ 无权限。")
            return
        actor = self._admin_actor(member or {}, "")
        if kind == "admin_find":
            await self._admin_lookup(chat_id, text, actor)
            return
        if kind == "admin_renew_days":
            if not text.lstrip("-").isdigit():
                await self._show(chat_id, "请发送天数，例如 <code>30</code>。",
                                 self._target_back())
                return
            target = self._members.get(str(extra.get("user_id") or ""))
            if not target:
                await self._show(chat_id, "这个用户已经不在了。", self.admin_menu())
                return
            try:
                updated = self._members.renew(str(target.get("emby_user_id")),
                                              int(text), actor=actor)
            except (ValueError, KeyError) as exc:
                await self._show(chat_id, '❌ ' + _public_error(exc), self._target_back())
                return
            notice = await self._after_member_change(target)
            await self._admin_show_user(chat_id, updated or target, actor, notice)
            return
        if kind == "admin_score_delta":
            raw = text.lstrip("+")
            if not raw.lstrip("-").isdigit():
                await self._show(chat_id, "请发送整数，例如 <code>+50</code> 或 <code>-10</code>。",
                                 self._target_back())
                return
            target = self._members.get(str(extra.get("user_id") or ""))
            if not target or self._points is None:
                await self._show(chat_id, "无法调整积分。", self.admin_menu())
                return
            try:
                self._points.add(str(target.get("emby_user_id")), int(raw),
                                 "admin.adjust", ref="tg", actor=actor)
            except ValueError as exc:
                await self._show(chat_id, f"❌ {_public_error(exc)}",
                                 self._target_back())
                return
            fresh = self._members.get(str(target.get("emby_user_id"))) or target
            await self._admin_show_user(chat_id, fresh, actor)
            return
        if kind == "admin_code":
            parts = text.split()
            await self._cmd_code(chat_id, actor, parts,
                                 include_links=bool(extra.get("include_links")))
            return
        if kind == "admin_auth":
            await self._cmd_auth(chat_id, actor, [text.strip()])

    async def _admin_user_action(self, chat_id: Any, message_id: int,
                                 member: dict[str, Any] | None, data: str) -> None:
        if not self.is_admin(member):
            await self._edit(chat_id, message_id, "⛔ 无权限。")
            return
        target, actor = self._admin_held_target(chat_id)
        if not target:
            await self._edit(
                chat_id, message_id,
                "请先查找一个用户。", self.admin_menu())
            return
        actor = actor or self._admin_actor(member or {}, "")
        user_id = str(target.get("emby_user_id"))
        if data in ('admin_disable', 'admin_enable') or data.startswith('admin_access_ok:'):
            await self._admin_manual_access(chat_id, message_id, member, target, actor, data)
            return
        if data == "admin_prouser":
            await self._grant_whitelist(chat_id, actor, target)
            return
        if data == "admin_groups":
            choices = [{'text': str(g['name']), 'callback_data': 'admin_group_pick:'+g['id']}
                       for g in self._groups.list()] if self._groups else []
            rows = [choices[i:i+2] for i in range(0, len(choices), 2)]
            await self._edit(chat_id, message_id, "👥 <b>选择用户组</b>\n\n新组的计费方式生效；仍计时时默认保留期限。确认前会显示日期变化。", rows + [[{'text':'◀ 返回用户','callback_data':'admin_card'}]])
            return
        if data.startswith('admin_group_pick:'):
            await self._preview_group_change(chat_id, target, actor, data.split(':',1)[1])
            return
        if data.startswith('admin_group_apply:'):
            await self._apply_group_change(chat_id, message_id, target, actor, data)
            return
        if data in ("admin_card", "admin_more", "admin_usage", "admin_binding"):
            await self._admin_show_user(chat_id, target, actor)
            return
        if data == "admin_renew":
            nonce = secrets.token_hex(6)
            self._pending[self._pkey(chat_id)] = (
                "admin_renew_days", time.time() + PENDING_TTL,
                {"user_id": user_id, "actor": actor, "message_id": message_id, "nonce": nonce})
            preset_rows = [
                [{"text": f"+{d}天", "callback_data": f"admin_renew_pick:{nonce}:{d}"} for d in (7, 15, 30)],
                [{"text": f"+{d}天", "callback_data": f"admin_renew_pick:{nonce}:{d}"} for d in (90, 180, 365)],
            ]
            await self._edit(
                chat_id, message_id,
                f"⏳ 给 <b>{escape(str(target.get('username')))}</b> 续期多少天？\n"
                "可点击下方快捷天数，或"
                + ("回复本条消息发送数字；/cancel 可取消。" if _GROUP.get() else "直接发送数字。"),
                preset_rows + self._target_back())
            return
        if data.startswith("admin_renew_pick:"):
            parts = data.split(":")
            waiting = self._pending.get(self._pkey(chat_id))
            if (len(parts) != 3 or not parts[2].isdigit() or not waiting
                    or waiting[0] != "admin_renew_days" or waiting[1] <= time.time()
                    or waiting[2].get("nonce") != parts[1]
                    or waiting[2].get("message_id") != message_id
                    or waiting[2].get("user_id") != user_id):
                await self._edit(chat_id, message_id, "这个续期选择已过期，请重新点击续期。", self._target_back())
                return
            self._pending.pop(self._pkey(chat_id), None)
            panel = self._admin_panel(chat_id, message_id)
            if panel:
                panel["pending"] = None
            try:
                updated = self._members.renew(user_id, int(parts[2]), actor=actor)
            except (ValueError, KeyError, ConfigError) as exc:
                await self._show(chat_id, "❌ " + _public_error(exc), self._target_back())
                return
            notice = await self._after_member_change(target)
            await self._admin_show_user(chat_id, updated or target, actor, notice)
            return
        if data == "admin_pro":
            if self._groups is not None:
                with contextlib.suppress(Exception):
                    self._groups.ensure_whitelist()
            await self._preview_group_change(chat_id, target, actor, WHITELIST_GROUP_ID)
            return
        if data == "admin_rev":
            default_id = self._groups.default_group_id() if self._groups else None
            if not default_id:
                await self._edit(chat_id, message_id, "没有设置默认用户组。",
                                 self._user_admin_keyboard(user_id))
                return
            await self._preview_group_change(chat_id, target, actor, default_id)
            return
        if data == "admin_score":
            nonce = secrets.token_hex(6)
            self._pending[self._pkey(chat_id)] = (
                "admin_score_delta", time.time() + PENDING_TTL,
                {"user_id": user_id, "actor": actor, "message_id": message_id, "nonce": nonce})
            preset_rows = [
                [{"text": f"+{v}", "callback_data": f"admin_score_pick:{nonce}:{v}"} for v in (100, 300, 500, 1000)],
                [{"text": f"+{v}" if v > 0 else str(v), "callback_data": f"admin_score_pick:{nonce}:{v}"} for v in (2000, 5000, -100, -500)],
            ]
            await self._edit(
                chat_id, message_id,
                f"💰 给 <b>{escape(str(target.get('username')))}</b> 加减多少积分？\n"
                "可点击下方常用档位，或发送整数（例如 <code>+50</code> 或 <code>-10</code>）。"
                + ("\n请回复本条消息输入；/cancel 可取消。" if _GROUP.get() else ""),
                preset_rows + self._target_back())
            return
        if data.startswith("admin_score_pick:"):
            parts = data.split(":")
            waiting = self._pending.get(self._pkey(chat_id))
            if (len(parts) != 3 or not parts[2].lstrip("+-").isdigit() or not waiting
                    or waiting[0] != "admin_score_delta" or waiting[1] <= time.time()
                    or waiting[2].get("nonce") != parts[1]
                    or waiting[2].get("message_id") != message_id
                    or waiting[2].get("user_id") != user_id):
                await self._edit(chat_id, message_id, "这个积分选择已过期，请重新点击调整积分。", self._target_back())
                return
            self._pending.pop(self._pkey(chat_id), None)
            panel = self._admin_panel(chat_id, message_id)
            if panel:
                panel["pending"] = None
            if self._points is None:
                await self._show(chat_id, "无法调整积分。", self.admin_menu())
                return
            delta = int(parts[2])
            try:
                self._points.add(user_id, delta, "admin.adjust", ref="tg", actor=actor)
                self._members.audit(actor, "points.adjust", user_id, f"delta={delta}")
            except ValueError as exc:
                await self._show(chat_id, f"❌ {_public_error(exc)}", self._target_back())
                return
            fresh = self._members.get(user_id) or target
            await self._admin_show_user(chat_id, fresh, actor)
            return
        if data == "admin_rm":
            await self._cmd_rm(chat_id, actor, [str(target.get("username") or "")])

    async def _admin_manual_access(self, chat_id: Any, message_id: int,
                                   member: dict[str, Any], target: dict[str, Any],
                                   actor: str, data: str) -> None:
        panel = self._admin_panel(chat_id, message_id)
        uid = str(target.get('emby_user_id') or '')
        tg_id = _ACTOR.get() or str(chat_id)
        if (not panel or panel['user_id'] != uid or not self._admin_panel_authorized(panel, tg_id)
                or self._restrictions is None):
            await self._edit(chat_id, message_id, '管理卡或权限已失效，请重新 /kk 查询。')
            return
        current_access = await self._admin_read_access(target)
        intended = (data if data in ('admin_disable', 'admin_enable') else
                    'admin_' + (self._pending.get(self._pkey(chat_id), ('', 0, {}))[2].get('action', '')))
        if self._admin_access_action(current_access) != intended:
            self._pending.pop(self._pkey(chat_id), None)
            panel['pending'] = None
            await self._admin_show_user(chat_id, target, actor, '\n状态已变化或未知；未执行，请核实。')
            return
        if data in ('admin_disable', 'admin_enable'):
            action = 'disable' if data == 'admin_disable' else 'enable'
            nonce = secrets.token_hex(12)
            self._pending[self._pkey(chat_id)] = (
                'admin_access_confirm', time.time() + PENDING_TTL,
                {'nonce': nonce, 'action': action, 'user_id': uid, 'message_id': message_id})
            self._save_admin_pending(chat_id)
            label = '禁用账号' if action == 'disable' else '解除禁用'
            await self._edit(chat_id, message_id,
                f"确认{label} <b>{escape(str(target.get('username') or uid))}</b>？\n"
                '管理员手动操作将立即同步本地与 Emby，不受自动执行开关影响。\n'
                '解除不会续期，也不修改分组和角色；到期、待开通的限制仍然有效。',
                [[{'text': '确认' + label, 'callback_data': 'admin_access_ok:' + nonce}],
                 *self._target_back()])
            return
        waiting = self._pending.get(self._pkey(chat_id))
        if (not waiting or waiting[0] != 'admin_access_confirm' or waiting[1] <= time.time()
                or data != 'admin_access_ok:' + waiting[2].get('nonce', '')
                or waiting[2].get('user_id') != uid or waiting[2].get('message_id') != message_id):
            await self._edit(chat_id, message_id, '确认已过期或已使用，未执行操作。', self._target_back())
            return
        saved = waiting[2]
        # Consume before the first await, including the panel's saved copy.
        self._pending.pop(self._pkey(chat_id), None)
        panel['pending'] = None

        def authorize():
            return (self._admin_panel(chat_id, message_id) is panel
                    and panel['expires'] > time.time() and panel['user_id'] == uid
                    and self._admin_panel_authorized(panel, tg_id)
                    and self._members.get(uid) is not None)

        result = await self._restrictions.manual(
            uid, saved['action'], actor=actor, actor_user_id=str(member.get('emby_user_id') or ''),
            request_id='tg:' + saved['nonce'], authorize=authorize)
        fresh = self._members.get(uid)
        if fresh and authorize():
            notice = '\n' + ('✅ ' if result['ok'] else '❌ ') + escape(result['result'])
            if result['retryable']:
                notice += '\n请刷新核实后重新选择明确动作并确认，可重试。'
            await self._admin_show_user(chat_id, fresh, actor, notice)

    def _find_target(self, token: str) -> dict[str, Any] | None:
        """Resolve Telegram id, @handle or Emby username to a member."""
        raw = str(token or "").strip()
        name = raw.lstrip("@")
        if not name:
            return None
        if not raw.startswith('@') and name.isascii() and name.isdigit():
            found = self._members.find_by_telegram(name)
            if found:
                return found
        if not raw.startswith('@'):
            found = self._members.find_by_username(name)
            if found:
                return found
        if self._db is None:
            return None
        rows = self._db.query(
            'SELECT emby_user_id FROM members WHERE tg_username=? COLLATE NOCASE AND tg_user_id<>\'\'',
            (name,))
        ids = {r['emby_user_id'] for r in rows}
        if len(ids) != 1:
            return None
        return self._members.get(ids.pop())

    def _admin_actor(self, member: dict[str, Any], tg_username: str) -> str:
        label = tg_username or member.get("username") or "admin"
        return f"tg:{label}"

    async def _open_start(self, chat_id: Any, tg_user_id: str, tg_name: str,
                           payload: str = "") -> None:
        """Home screen, or skip into registration when /start carries a code."""
        self._pending.pop(self._pkey(chat_id), None)
        if _GROUP.get():
            await self._group_start(chat_id, payload)
            return
        token = str(payload or "").strip()
        if (token and looks_like_credential(token)
                and not self._member_for_chat(tg_user_id)):
            await self._start_registration(chat_id, tg_user_id, credential=token)
            return
        await self._show_home(chat_id, tg_user_id, tg_name)

    async def _group_start(self, chat_id: Any, payload: str = "") -> bool:
        supported = payload in ('account', 'manage') or bool(re.fullmatch(r'(manage_[A-Za-z0-9_-]+|person_[0-9]+)', payload))
        link = self._private_link(payload if looks_like_credential(payload) or supported else "")
        keyboard = [[{"text": "打开私聊", "url": link}]] if link else None
        return await self._show(
            chat_id,
            "请私聊我打开菜单。" + (f"\n{escape(link)}" if link else ""),
            keyboard)

    def _group_help_text(self, member: dict[str, Any] | None) -> str:
        lines = [
            "❓ <b>群内命令</b>",
            "",
            "· /me 我的账号卡",
            "· /usage 权益与观看",
            RANK_HELP,
            "· /rules 行为准则",
            "· /start 打开私聊菜单",
        ]
        if self.is_admin(member):
            lines += [
                "",
                "管理（回复对方或带参数）：/kk /renew /score /prouser /revuser /rm",
                "卡密、全员续期/加分请私聊；赠送开号可用 /kk 查找未注册 TG。",
            ]
        return "\n".join(lines)

    def _account_card(self, member: dict[str, Any]) -> str:
        if member.get('activity_level'):
            try:
                lines, _ = self._activity_summary(member)
                return '\n'.join(lines)
            except Exception:  # noqa: BLE001, S110 - fall through to explicit unavailable feedback
                pass
        name = escape(str(member.get('username') or '—'))
        badge = self._whitelist_decoration(member) or '👤 '
        heading = badge + f'<b>{name}</b>'
        expiry = member.get('expires_at_effective', member.get('expires_at'))
        term = ((datetime.fromtimestamp(expiry, BEIJING).strftime('%Y-%m-%d %H:%M 到期')
                 if member.get('activity_level') else time.strftime('%Y-%m-%d 到期', time.localtime(expiry))) if expiry else
                '♾ 永久' if 'expires_at_effective' in member or 'expires_at' in member else '暂不可用')
        if member.get('activity_exempt'):
            term = '🛡️ 白名单 · ♾ 永久'
        lines = [heading,
                 self._group_label(member) + ' · ' + self._status_label(member),
                 '有效期：' + term, '',
                 *quota_lines(member), *bandwidth_lines(member)]
        streams = member.get('max_streams')
        stream_text = ('暂不可用' if streams in (None, '') else
                       f'{int(streams)} 路' if int(streams) else '不限')
        lines.append('同时播放：' + stream_text)
        for field, label in (('allow_download', '下载权限'), ('allow_transcode', '转码权限')):
            if field in member:
                value = member[field]
                lines.append(label + '：' + ('暂不可用' if value is None else '允许' if value else '不允许'))
        if member.get('note'):
            lines.append('备注：' + escape(str(member['note'])))
        balance = None
        if self._points is not None:
            with contextlib.suppress(Exception):
                balance = int(self._points.balance(str(member['emby_user_id'])))
        summary = None
        if self._stats is not None and hasattr(self._stats, 'watch_summary'):
            with contextlib.suppress(Exception):
                summary = self._stats.watch_summary(str(member['emby_user_id']))
        lines.extend(['', '<b>观看记录</b>',
                      '近24小时：<b>' + duration((summary or {}).get('seconds_24h')) + '</b>',
                      '近30天：<b>' + duration((summary or {}).get('seconds_30d')) + '</b>',
                      '累计观看：<b>' + duration((summary or {}).get('recorded_seconds')) + '</b>'])
        lines += ['', '<b>积分：' + (str(balance) if balance is not None else '暂不可用') + '</b>']
        levels = getattr(self._members, '_levels', None)
        if levels is not None and member.get('activity_level'):
            try:
                info = levels.status(str(member['emby_user_id']))
                level = info['level']
                worn = levels.db.one('SELECT tag FROM member_titles WHERE emby_user_id=? AND worn=1 AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at>?)',
                                     (member['emby_user_id'], time.time()))
                lines[1] = self._group_label(member, title=worn['tag'] if worn else level['title']) + ' · ' + self._status_label(member)
                lines += [growth_line(level), *self._settled_reward_lines(info)]
                if not info['exempt']:
                    lines += [f"🔁 续期 {info['renewal_price']} 积分 / 30 天"
                              + (f" · 还差 {info['shortfall']}" if info['shortfall'] else '')]
            except Exception:  # noqa: BLE001 - explicitly unknown, never invent a price or balance
                lines.append('等级与续期信息暂不可读取')
        lines = [line.replace('本周期暂无播放记录', '暂无记录') for line in lines]
        for old, new in (('同时播放：', '同播：'), ('下载权限：', '下载：'), ('转码权限：', '转码：')):
            lines = [new + line[len(old):] if line.startswith(old) else line for line in lines]
        icons = (('有效期：', '⏳'), ('<b>本月流量', '📊'), ('带宽：', '🚀'),
                 ('同播：', '📺'), ('下载：', '📥'),
                 ('转码：', '🎞️'), ('<b>观看记录', '🎬'), ('<b>积分：', '🪙'), ('备注：', '📝'))
        lines = [next((icon + ' ' + line for prefix, icon in icons if line.startswith(prefix)), line)
                 for line in lines]
        # Compact pairs retain known/unknown values and their original units.
        for left, right in (('已用：', '剩余：'), ('📥 下载：', '🎞️ 转码：'), ('近24小时：', '近30天：')):
            for i in range(len(lines) - 1):
                if lines[i].startswith(left) and lines[i + 1].startswith(right):
                    pair = lines[i] + ' · ' + lines[i + 1]
                    width = sum(2 if unicodedata.east_asian_width(c) in ('W', 'F') else 1
                                for c in re.sub(r'<[^>]*>', '', pair))
                    if width <= 32:
                        lines[i:i + 2] = [pair]
                    break
        return '\n'.join(lines)

    def _brief_card(self, member: dict[str, Any]) -> str:
        return self._member_group_card(member)

    def _group_account_menu(self) -> list[list[dict[str, str]]]:
        return [[{'text': '刷新', 'callback_data': 'me'},
                 {'text': '关闭', 'callback_data': 'panel_close'}],
                *self._private_button('account', '私聊账号')]

    def _queue_account_cleanup(self, chat_id, mid):
        from app.modules.checkin_cleanup import AccountCardCleanup
        if self._db is not None and _GROUP.get() and type(mid) is int and mid > 0:
            self._check_bot_identity()
            AccountCardCleanup(self._db).enqueue(self._active_bot_id, int(chat_id), _THREAD.get() or 0,
                                                 mid, 'feedback', _ACTOR.get())

    def _plaque_showcase_card(self, member: dict[str, Any]) -> str:
        """Compact jade-tablet plaque showcase for `/card` (never leaks Emby account name in group)."""
        info = self._member_level_info(member)
        title = (info['worn_title'] or info['level']['title']) if isinstance(info, dict) else None
        if _GROUP.get():
            name = self._member_nickname(member, link=True, fallback="仙友") or "<b>仙友</b>"
        else:
            name = f"<b>{escape(str(member.get('username') or '—'))}</b>"
        plaque_lines = self._identity_plaque_lines(member, title=title)
        stats_bits = []
        if isinstance(info, dict):
            lv = info['level']
            stats_bits.append(f"🪙 积分 <b>{info['balance']}</b>")
            stats_bits.append(f"✨ 修为 <b>{lv.get('growth', 0)}</b>")
        if stats_bits:
            plaque_lines.append(" · ".join(stats_bits))
        lead = tg_realm_emoji("wl", "💠") + " " if member.get("group_id") == WHITELIST_GROUP_ID else tg_realm_emoji("orn", "✨") + " "
        return f"{lead}{name} · <b>仙道玉简</b>\n<blockquote>" + "\n".join(plaque_lines) + "</blockquote>"

    async def _show_plaque_card(self, chat_id: Any, member: dict[str, Any]) -> bool:
        body = self._plaque_showcase_card(member)
        if _GROUP.get():
            shown = await self._show(chat_id, body)
            if shown:
                self._queue_account_cleanup(chat_id, self._panel.get(self._pkey(chat_id)))
            return shown
        kb = [[{"text": "收藏本服境界表情包", "icon_custom_emoji_id": custom_emoji_id("orn"), "url": PACK_URL}],
              [{"text": "◀ 返回首页", "callback_data": "home"}]]
        return await self._show(chat_id, body, kb)

    async def notify_realm_breakthrough(self, member: dict[str, Any], old_level: int, new_level: int,
                                        *, granted_special: bool = False) -> None:
        """Send a ceremonial breakthrough card via DM (and group bulletin for high/special realms)."""
        if not member or new_level <= old_level:
            return
        level = member.get("activity_level") or {}
        if int(level.get("level") or 0) != int(new_level):
            return
        info = self._member_level_info(member)
        worn = (info['worn_title'] or level.get('title')) if isinstance(info, dict) else level.get('title')
        plaque = self._identity_plaque_lines(member, title=worn)
        celeb = tg_realm_emoji("celebrate", "🎉")
        lv_ic = tg_level_emoji(new_level, str(level.get("icon") or ""))
        lv_name = escape(str(level.get("name") or f"Lv{new_level}"))
        heading = (
            f"{celeb} <b>圣谕敕封 · 荣登 {lv_ic} Lv{new_level} {lv_name}</b>"
            if granted_special
            else f"{celeb} <b>恭喜破境飞升 · 晋升 {lv_ic} Lv{new_level} {lv_name}</b>"
        )
        perks = []
        bw = level.get("bandwidth_limit_kbps")
        if bw:
            perks.append(f"🚀 带宽 {round(int(bw) / 1000)} Mbps")
        if level.get("max_streams"):
            perks.append(f"📺 同播 {level['max_streams']} 路")
        if level.get("request_quota"):
            perks.append(f"🎬 求片 {level['request_quota']} 次/月")
        if level.get("max_devices"):
            perks.append(f"📱 设备上限 {level['max_devices']} 台")
        jade = [*plaque]
        if perks:
            jade.append(" · ".join(perks))
        dm_body = f"{heading}\n<blockquote>" + "\n".join(jade) + "</blockquote>"
        tg_id = str(member.get("tg_user_id") or "").strip()
        if tg_id:
            with contextlib.suppress(Exception):
                await self.send(tg_id, dm_body, [
                    [{"text": "收藏全套境界表情包", "icon_custom_emoji_id": custom_emoji_id("orn"), "url": PACK_URL}],
                ])
        if granted_special or new_level >= 5:
            group_chat = str(self._cfg().get("registration_notify_chat_id") or "").strip()
            if group_chat and not quiet_target(group_chat):
                who = self._member_nickname(member, link=True, fallback="道友") or "<b>一位道友</b>"
                grp_head = (
                    f"{celeb} <b>圣谕敕封喜报</b> · 恭贺 {who} 获封 {lv_ic} <b>Lv{new_level} {lv_name}</b>！"
                    if granted_special
                    else f"{celeb} <b>破境飞升喜报</b> · 恭贺 {who} 突破至 {lv_ic} <b>Lv{new_level} {lv_name}</b>！"
                )
                grp_body = f"{grp_head}\n<blockquote>" + "\n".join(plaque) + "</blockquote>"
                with contextlib.suppress(Exception):
                    await self.send_message(group_chat, grp_body)

    async def _show_account_card(self, chat_id, member):
        if _GROUP.get():
            shown = await self._show(chat_id, self._brief_card(member))
            if shown:
                self._queue_account_cleanup(chat_id, self._panel.get(self._pkey(chat_id)))
            return shown
        mid = self._panel.get(self._pkey(chat_id))
        if mid:
            return await self._edit(chat_id, mid, self._account_card(member), self.info_menu())
        mid = await self.send_message(chat_id, self._account_card(member), self.info_menu())
        if mid:
            self._touch_panel(chat_id, mid)
            self._menu_panel[self._pkey(chat_id)] = mid
        return bool(mid)

    def _usage_brief(self, member: dict[str, Any]) -> str:
        return '\n'.join([*quota_lines(member), *bandwidth_lines(member)])

    def _cancel_brief_cleanup(self, chat_id: Any, message_id: int) -> None:
        entry = self._brief_cleanups.pop((str(chat_id), int(message_id)), None)
        if entry:
            entry[1].cancel()

    async def _expire_own_card(self, chat_id: Any, message_id: int,
                               delay: float = GROUP_BRIEF_TTL, *,
                               generation: object | None = None,
                               session: str | None = None) -> None:
        key = (str(chat_id), int(message_id))
        await asyncio.sleep(delay)
        async with self._lock_for(str(chat_id)):
            if generation is not None:
                entry = self._brief_cleanups.get(key)
                if not entry or entry[0] is not generation:
                    return
            deleted = await self._delete_trigger_command(chat_id, message_id)
            if generation is not None:
                entry = self._brief_cleanups.get(key)
                if not entry or entry[0] is not generation:
                    return
                self._brief_cleanups.pop(key, None)
            if not deleted:
                return  # permission/transport refusal is not successful retirement
            self._retired_panels[key] = time.time() + PENDING_TTL
            self._card_actor.pop(f'{chat_id}:{message_id}', None)
            for panels in (self._panel, self._menu_panel):
                if session and panels.get(session) == message_id:
                    panels.pop(session, None)

    def _schedule_brief_cleanup(self, chat_id: Any) -> None:
        session = self._pkey(chat_id)
        mid = self._panel.get(session)
        if not mid or not _GROUP.get() or self._admin_panel(chat_id, mid):
            return
        self._cancel_brief_cleanup(chat_id, mid)
        generation = object()
        task = asyncio.create_task(self._expire_own_card(
            chat_id, mid, generation=generation, session=session))
        self._brief_cleanups[(str(chat_id), int(mid))] = (generation, task)
        self._in_flight.add(task)
        task.add_done_callback(self._in_flight.discard)
        def finished(done: asyncio.Task) -> None:
            key = (str(chat_id), int(mid))
            entry = self._brief_cleanups.get(key)
            if entry and entry[0] is generation:
                self._brief_cleanups.pop(key, None)
        task.add_done_callback(finished)

    @staticmethod
    def _rank_hours(hours: int) -> int:
        return 168 if int(hours) >= 48 else 24

    def _watch_rankings_text(self, hours: int = 24) -> str:
        hours = self._rank_hours(hours)
        window = "今日" if hours <= 24 else "本周"
        lines = [f"🏆 <b>{window}观影榜</b>\n"]
        rows: list[dict[str, Any]] = []
        if self._stats is not None:
            with contextlib.suppress(Exception):
                rows = self._stats.top_watchers(hours=hours, limit=10)
        for row in rows:
            profile = self._tg_profiles.get(str(row.get("tg_user_id") or ""))
            if not profile:
                continue
            row["tg_username"] = profile.get("username", "")
            if profile.get("display_name"):
                row["tg_display_name"] = profile["display_name"]
        if not rows:
            lines.append("📭 暂无排行数据")
            return "\n".join(lines)
        medals = ("🥇", "🥈", "🥉")
        for i, row in enumerate(rows, 1):
            medal = medals[i - 1] if i <= 3 else "🏅"
            name = watch_rank_mention(row)
            if str(row.get("group_id") or "") == WHITELIST_GROUP_ID:
                name += f" · {tg_realm_emoji('wl', '💠')}白名单"
            lines.append(
                f"{medal} {i}. {name} · {duration(row.get('seconds', int((row.get('hours') or 0)*3600)))}")
        return "\n".join(lines)

    def _heat_rankings_text(self, days: int = 1) -> str:
        days = 7 if int(days) >= 3 else 1
        window = "今日" if days <= 1 else "本周"
        lines = [f"🎞 <b>{window}热度排行</b>\n"]
        movies: list[dict[str, Any]] = []
        shows: list[dict[str, Any]] = []
        if self._stats is not None:
            with contextlib.suppress(Exception):
                movies, shows = self._stats.top_titles_split(days=days, limit=10)
        if not movies and not shows:
            lines.append("📭 暂无排行数据")
            return "\n".join(lines)
        if movies:
            lines.append("🎬 <b>电影</b>")
            for i, row in enumerate(movies, 1):
                lines.append(
                    f"{i}. {escape(short_label(row.get('title')))} · {self._title_watch_time(row)} · "
                    f"{int(row.get('plays') or 0)} 次")
            lines.append("")
        if shows:
            lines.append("📺 <b>电视剧</b>")
            for i, row in enumerate(shows, 1):
                lines.append(
                    f"{i}. {escape(short_label(row.get('title')))} · {self._title_watch_time(row)} · "
                    f"{int(row.get('plays') or 0)} 次")
        while lines and not lines[-1]:
            lines.pop()
        return "\n".join(lines)

    def _watch_rankings_keyboard(self, hours: int, *, heat: bool = False
                                  ) -> list[list[dict[str, str]]]:
        hours = self._rank_hours(hours)
        rows = []
        if not _GROUP.get():
            top = [{"text": "💰 积分榜", "callback_data": "points_board" if self._plugin_on("points_ranking") else "points_rank"}]
            rows.append(top)
            rows += BACK_HOME
        return rows

    @staticmethod
    def _private_chat(message: dict[str, Any]) -> bool:
        kind = str((message.get("chat") or {}).get("type") or "private")
        return kind == "private"

    async def _handle_command(self, chat_id: Any, tg_user_id: str,
                              tg_username: str, text: str,
                              display_name: str = "") -> bool | None:
        # A command starts a NEW operation. Text inputs/buttons within that
        # operation still edit its panel. Never delete before a new menu exists.
        self._check_bot_identity()
        key = self._pkey(chat_id)
        old = self._saved_menu(chat_id)
        if text.split('@', 1)[0] == '/cancel' and self._admin_panel(chat_id):
            await self._return_admin_target(chat_id, int(self._panel[key]), '\n已取消，未执行本次修改。')
            return
        previous = self._admin_panel(chat_id)
        if previous:
            # A new command cancels this draft/confirmation, not its target.
            # The old card can still be reopened, but cannot replay a grant.
            previous['pending'] = None
        old_panel = self._panel.pop(key, None)
        self._pending.pop(key, None)
        self._rq_abandon(chat_id)
        for claim_key, claim in list(self._gift_claims.items()):
            if claim_key[0] == str(chat_id) and claim[1] == tg_user_id:
                self._gift_claims.pop(claim_key, None)
        try:
            return await self._dispatch_command(chat_id, tg_user_id, tg_username,
                                                text, display_name)
        finally:
            new = self._menu_panel.get(key)
            if old and new and new != old and not self._admin_panel(chat_id, old):
                await self._retire_menu(chat_id, old)
            elif key not in self._panel and old_panel:
                self._panel[key] = old_panel

    async def _dispatch_command(self, chat_id: Any, tg_user_id: str,
                                tg_username: str, text: str,
                                display_name: str = "") -> bool | None:
        """Dispatch an admin '/' command.

        Every command re-checks the role: a member could have been demoted
        between two messages, and the bot must not act on the authority they
        used to have.
        """
        parts = text.split()
        command = parts[0].lower().lstrip("/")
        command = command.split("@", 1)[0]
        args = parts[1:]
        display = (display_name or tg_username or "朋友").strip() or "朋友"
        if command in ('transfer', '转账') and not _GROUP.get():
            if not self._plugin_on('points_transfer'):
                return await self._show(chat_id, '普通积分转账未开启。')
            return await self._show(chat_id,
                '私聊仍为扣本人余额的普通转账（管理员也不例外）。请选择下方入口；群内回复收款人消息用 /transfer 100。',
                [[{'text': '💸 普通积分转账', 'callback_data': 'transfer'}]])
        if command == "myinfo":
            command = "me"
        if command == "rmemby":
            command = "rm"

        member = self._member_for_chat(tg_user_id)
        in_group = _GROUP.get()
        # /start is how anybody opens the bot -- it is the very first message
        # every ordinary member ever sends. Routing it through the admin gate
        # answered that message with "no permission", and admins fared no
        # better: with no _cmd_start they were told the command was unknown.
        # A payload on /start is an invite or a card; /start itself cancels
        # whatever conversation was in flight.
        if command in ('requests', 'request', 'req', 'uploader') or (command == 'start' and args and (args[0] in ('requests', 'uploader') or args[0].startswith('request_'))):
            payload = args[0] if command == 'start' else command
            if in_group:
                link = self._private_link('requests')
                return await self._show(chat_id, '求片请在私聊完成。', [[{'text':'求片私聊', 'url':link}]] if link else None)
            if not member or not self._requests_ready():
                await self._show(chat_id, '当前 Telegram 未绑定账号或求片未开启。', BACK_HOME)
                return
            if payload in ('uploader', 'req'):
                if not self._rq_staff(member):
                    await self._show(chat_id, '你不是上片员。', BACK_HOME)
                    return
                await self._rq_list(chat_id, None, member, {'mode':'staff', 'status':args[0] if command != 'start' and args and args[0] in ('open','accepted','rejected','cancelled') else 'open', 'page':0})
            elif payload.startswith('request_') and payload[8:].isdigit():
                try:
                    await self._rq_detail(chat_id, None, member, int(payload[8:]))
                except RequestError as exc:
                    await self._show(chat_id, escape(str(exc)), BACK_HOME)
            else:
                await self._rq_home(chat_id, None, member)
            return
        if command == "start":
            payload = args[0] if args else ""
            if in_group:
                return await self._group_start(chat_id, payload)
            if self._lottery is not None and re.fullmatch(r'lottery_[0-9a-f]{24}', payload):
                try:
                    lottery = self._lottery.row(payload[8:])
                except KeyError:
                    lottery = None
                if lottery and lottery['state'] != 'draft':
                    await self._show(chat_id, '已开启抽奖通知，返回活动报名。', [[{
                        'text': '返回抽奖', 'url': f'https://t.me/{lottery["bot_username"]}?startapp={payload}'}]])
                    return
            if not in_group and payload == 'account':
                await self._show(chat_id, self._account_card(member) if member else self._guest_home(display),
                                 self.info_menu() if member else self.guest_menu())
                return
            if not in_group and (payload == 'manage' or payload.startswith(('manage_', 'person_'))):
                if not self.is_admin(member):
                    await self._show(chat_id, '⛔ 仅管理员可以打开目标管理。', BACK_HOME)
                    return
                actor = self._admin_actor(member, tg_username)
                if payload.startswith('manage_'):
                    target = self._members.get(payload[7:])
                    if target:
                        await self._admin_show_user(chat_id, target, actor)
                    else:
                        await self._show(chat_id, '目标账号不存在，请重新查找。', self.admin_menu())
                elif payload.startswith('person_'):
                    await self._admin_lookup(chat_id, payload[7:], actor)
                else:
                    await self._show(chat_id, '🛠 <b>用户管理</b>\n\n请先查找目标账号。', self.admin_menu())
                return
            if not in_group and payload.startswith("rebind_"):
                await self._open_rebind_handoff(chat_id, tg_user_id, payload[7:])
            elif not in_group and payload == "rebind":
                await self._start_rebind(chat_id, tg_user_id)
            else:
                await self._open_start(chat_id, tg_user_id, display, payload)
            return
        if command in PRIVATE_ONLY_COMMANDS and in_group:
            link = self._private_link()
            keyboard = [[{"text": "打开私聊", "url": link}]] if link else None
            return await self._show(chat_id, "请私聊我完成这项操作。", keyboard)
        if command == "claim":
            await self._show(chat_id, "认领功能已停用，现有绑定用户直接使用即可。", self.guest_menu())
            return
        if command == "rebind":
            await self._start_rebind(chat_id, tg_user_id)
            return
        if command == "cancel":
            await self._show(chat_id, "已取消，未执行任何变更。", BACK_HOME)
            return
        if command in ('rank', 'today'):
            titles = bool(args and args[0].casefold() in ('影片', 'titles'))
            period_args = args[1:] if titles else args
            period = (1, True) if command == 'today' and not period_args else (
                self._rank_command_period(period_args) if command == 'rank' else None)
            if period is None:
                await self._show(chat_id, '口令参数无效，请按下方用法查询。\n\n' + RANK_HELP)
                return
            days, today = period
            if titles:
                return await self.broadcast_rankings(chat_id, days, **({'today': True} if today else {}))
            if today:
                return await self.broadcast_watch_rank(chat_id, days, today=True)
            return await self._present_watch_rank(chat_id, 168 if days == 7 else 24)
        if command == "manage" and self.is_admin(member):
            if in_group:
                return await self._show(chat_id, "请私聊打开管理菜单，或使用 /kk /renew。")
            await self._show(chat_id, "🛠 <b>用户管理</b>\n\n请选择操作。", self.admin_menu())
            return
        if command == "help" and self.is_admin(member) and not in_group:
            await self._show(chat_id, ADMIN_HELP + '\n\n' + RANK_HELP, self.admin_menu())
            return
        if command in ("help", "rules"):
            if in_group:
                body = RULES_TEXT if command == "rules" else self._group_help_text(member)
                return await self._show(chat_id, body)
            body = RULES_TEXT if command == "rules" else self._help_text(member)
            keyboard = (self.help_menu() if command == "help" else
                        [[{"text": "◀ 帮助", "callback_data": "help"}]])
            await self._show(chat_id, body, keyboard)
            return
        if command == "usage":
            if member:
                return await self._show(chat_id, self._usage_text(member), BACK_HOME if not in_group else None)
            elif not in_group:
                await self._show(chat_id, "当前 Telegram 没有绑定账号。", self.guest_menu())
            return
        if command == "me":
            if args:
                await self._show(chat_id, '用法：/me（不带参数）')
                return
            if not member:
                if in_group:
                    return
                await self._show(chat_id, "这个 Telegram 还没有账号。",
                                 self.guest_menu())
                return
            return await self._show_account_card(chat_id, member)
        if command == "card":
            if not member:
                if not in_group:
                    await self._show(chat_id, "这个 Telegram 还没有账号。", self.guest_menu())
                return
            return await self._show_plaque_card(chat_id, member)
        if not self.is_admin(member):
            if in_group:
                return
            await self._show(
                chat_id,
                "请使用下方按钮，或发送 /start。",
                self._with_admin_row(self.member_menu(), member)
                if member else self.guest_menu())
            return

        if in_group and command not in GROUP_ADMIN_COMMANDS:
            await self._show(
                chat_id,
                "群里管理只用 /kk /renew /score /prouser /revuser /rm。\n"
                "卡密、全员续期/加分请私聊；赠送开号可用 /kk 查找未注册 TG。")
            return
        actor = self._admin_actor(member, tg_username)
        handler = getattr(self, f"_cmd_{command}", None)
        if handler is None:
            if in_group:
                return
            await self._show(chat_id, f"未知命令 /{escape(command)}，请使用下方菜单或 /help。",
                             self.admin_menu())
            return
        try:
            return await handler(chat_id, actor, args)
        except (ConfigError, ShopError, RequestError, RewardError) as exc:
            await self.send(chat_id, f"❌ {_public_error(exc)}")
        except Exception as exc:  # noqa: BLE001 - reported, never swallowed
            self._last_error = f"{type(exc).__name__}"
            await self.send(chat_id, f"❌ 命令执行失败：{type(exc).__name__}")

    async def _need_target(self, chat_id: Any, args: list[str]
                           ) -> dict[str, Any] | None:
        if not args:
            await self.send(chat_id, "请指定用户，例如 <code>/kk alice</code>")
            return None
        target = self._find_target(args[0])
        if not target:
            await self.send(chat_id, "找不到该用户。")
            return None
        return target

    async def _cmd_help(self, chat_id: Any, actor: str,
                        args: list[str]) -> None:
        await self.send(chat_id, ADMIN_HELP)

    async def _cmd_kk(self, chat_id: Any, actor: str,
                      args: list[str]) -> bool | None:
        if len(args) > 1:
            await self._show(chat_id, '🔍 /kk 账号名或TG数字ID\n↩️ 也可回复对方消息')
            return
        if not args:
            if _GROUP.get():
                await self._show(chat_id, "↩️ 请回复对方消息，或输入 TG数字ID")
                return
            self._pending[self._pkey(chat_id)] = ("admin_find", time.time() + PENDING_TTL, {})
            await self._show(chat_id, "🔍 请指定用户：账号名 / TG数字ID\n↪️ 支持 @用户名、转发消息",
                             [[{"text": "◀ 返回管理", "callback_data": "admin"}]])
            return
        return await self._admin_lookup(chat_id, args[0], actor)

    async def _preview_group_change(self, chat_id: Any, target: dict, actor: str, group_id: str) -> None:
        from app.modules.member_ops import group_preview
        try:
            preview = group_preview(self._members, str(target['emby_user_id']), group_id)
        except (ValueError, KeyError, ConfigError) as exc:
            await self._show(chat_id, escape(str(exc)), self.admin_menu())
            return
        nonce = secrets.token_hex(5)
        group = self._groups.get(group_id)
        signature = hashlib.sha256(json.dumps(group, sort_keys=True).encode()).hexdigest()
        lines = [f"👥 <b>确认换组 · {escape(str(target.get('username') or '—'))}</b>\n",
                 f"目标组：{escape(str(group['name']))}",
                 f"原有效期：{_fmt_expiry(preview['current_expires_at_effective'])}",
                 f"保留方案：{_fmt_expiry(preview['policies']['keep']['expires_at'])}",
                 f"按组重算：{_fmt_expiry(preview['policies']['apply_group']['expires_at'])}",
                 *[escape(w) for w in preview['warnings']],
                 "历史用量、积分及其他个人权限保留。"]
        buttons = [{'text':'确认 · 保留期限/取消计时','callback_data':f'admin_group_apply:keep:{nonce}'}]
        effective = (self._members.effective_group(group_id)
                     if hasattr(self._members, 'effective_group') else group)
        if (effective or group)['billing_mode'] in ('time','both'):
            buttons.append({'text':'确认 · 按组重算期限','callback_data':f'admin_group_apply:apply_group:{nonce}'})
        await self._show(chat_id, '\n'.join(lines), [[b] for b in buttons]+[[{'text':'取消','callback_data':'admin_card'}]])
        self._hold_admin_user(chat_id, target, actor)
        self._pending[self._pkey(chat_id)][2]['group_confirm'] = {
            'group_id':group_id, 'nonce':nonce, 'signature':signature,
            'from_group':target.get('group_id'), 'from_expiry':target.get('expires_at_effective')}
        self._remember_admin_panel(chat_id, target, actor)

    async def _apply_group_change(self, chat_id: Any, message_id: int, target: dict, actor: str, data: str) -> None:
        waiting = self._pending.get(self._pkey(chat_id))
        if not waiting or waiting[0] != 'admin_user' or waiting[1] <= time.time():
            return
        extra = waiting[2]
        saved = extra.get('group_confirm') or {}
        parts = data.split(':')
        if len(parts)!=3 or parts[1] not in ('keep','apply_group') or parts[2]!=saved.get('nonce'):
            return
        if extra.get('message_id') is not None and extra['message_id']!=message_id:
            return
        group = self._groups.get(saved.get('group_id') or '') if self._groups else None
        signature = hashlib.sha256(json.dumps(group, sort_keys=True).encode()).hexdigest()
        if (not group or signature!=saved.get('signature') or target.get('group_id')!=saved.get('from_group')
                or target.get('expires_at_effective')!=saved.get('from_expiry')):
            extra.pop('group_confirm',None)
            await self._show(chat_id, '用户或用户组已变化，请重新预览。', self._user_admin_keyboard(str(target['emby_user_id'])))
            return
        extra.pop('group_confirm',None)
        updated = self._members.upsert(str(target['emby_user_id']), str(target['username']),
                                      {'group_id':group['id'],'expiry_policy':parts[1]},actor=actor)
        notice = await self._after_member_change(target)
        await self._admin_show_user(chat_id, updated, actor, notice)

    async def _move_group(self, chat_id: Any, actor: str, args: list[str],
                          group_id: str, label: str) -> None:
        target = await self._need_target(chat_id, args)
        if not target:
            return
        if self._groups is not None:
            # /prouser names a specific group, so make sure it is there even
            # on a panel whose owner tidied their group list.
            with contextlib.suppress(Exception):
                self._groups.ensure_whitelist()
            if not self._groups.get(group_id):
                await self.send(chat_id, f"用户组 {group_id} 不存在。")
                return
        await self._preview_group_change(chat_id, target, actor, group_id)

    def _prouser_target(self, query: str) -> dict[str, Any] | None:
        """Same supported identifiers as /kk, but never pick an ambiguous grant."""
        value = query.strip().lstrip('@')
        if not value:
            return None
        if self._db is None:
            return self._find_target(query)
        if query.startswith('@'):
            rows = self._db.query('SELECT emby_user_id FROM members WHERE tg_username=? COLLATE NOCASE', (value,))
        else:
            numeric = str(int(value)) if value.isascii() and value.isdigit() and len(value) <= 19 else value
            rows = self._db.query(
                'SELECT emby_user_id FROM members WHERE username=? COLLATE NOCASE OR tg_username=? COLLATE NOCASE OR tg_user_id=?',
                (value, value, numeric))
        ids = {r['emby_user_id'] for r in rows}
        if len(ids) > 1:
            raise ConfigError('目标存在歧义，请使用能唯一定位的 Telegram ID 或 @用户名。')
        return self._members.get(ids.pop()) if ids else None

    async def _grant_whitelist(self, chat_id: Any, actor: str,
                                target: dict[str, Any]) -> None:
        reviewer = self._member_for_chat(_ACTOR.get() or str(chat_id))
        if not self.is_admin(reviewer):
            await self._show(chat_id, '⛔ 仅有效管理员可以授予白名单。')
            return
        uid = str(target.get('emby_user_id') or '')
        target = self._members.get(uid) if uid else None
        if not target or target.get('emby_missing_since'):
            await self._show(chat_id, '账号不存在或已标记缺失，未授予白名单；不会自动注册。')
            return
        if (target.get('group_id') == WHITELIST_GROUP_ID
                and 'whitelist_card_expires_at' not in target):
            body = 'ℹ ' + member_mention(target) + ' 已在白名单，未重复授予。'
            updated = target
        else:
            try:
                if self._groups is None:
                    raise ConfigError('用户组服务不可用')
                self._groups.ensure_whitelist()
                updated = self._members.upsert(uid, str(target.get('username') or ''),
                                               {'group_id': WHITELIST_GROUP_ID}, actor=actor)
            except Exception as exc:  # noqa: BLE001 - local failure cannot be announced as a grant
                await self._show(chat_id, '❌ 白名单授予未确认：' + _public_error(exc) + '\n请查询账号状态后再试。')
                return
            self._members.audit(actor, 'telegram.prouser', uid,
                                'group=' + WHITELIST_GROUP_ID + '; status and roles preserved')
            notice = await self._after_member_change(target)
            if notice:
                body = '⚠ ' + member_mention(updated) + '：白名单已写入本地，远端未确认，请管理员重试同步。'
            else:
                body = (poetry_line() + f"\n\n{tg_realm_emoji('celebrate', '🎉')} 恭喜 " + member_mention(updated)
                        + f"\n获得 {member_mention(reviewer)} 签发的 {tg_realm_emoji('wl', '💠')} <b>尊享白名单</b>！")
        self._hold_admin_user(chat_id, updated, actor)
        await self._show(chat_id, body)
        self._remember_admin_panel(chat_id, updated, actor)

    async def _cmd_prouser(self, chat_id: Any, actor: str,
                           args: list[str]) -> None:
        if not args:
            await self._show(chat_id, '请指定用户。用法：<code>/prouser TelegramID或账号名</code>，也可回复对方消息使用。\n仅授予现存账号白名单，不自动注册。')
            return
        try:
            target = self._prouser_target(' '.join(args))
        except ConfigError as exc:
            await self._show(chat_id, _public_error(exc))
            return
        if not target:
            await self._show(chat_id, '找不到该用户，未授予白名单；请核对标识或先注册。')
            return
        await self._grant_whitelist(chat_id, actor, target)

    async def _cmd_revuser(self, chat_id: Any, actor: str,
                           args: list[str]) -> None:
        default_id = None
        if self._groups is not None:
            default_id = self._groups.default_group_id()
        if not default_id:
            await self.send(chat_id, "没有设置默认用户组。")
            return
        await self._move_group(chat_id, actor, args, default_id, "默认组")

    async def _cmd_renew(self, chat_id: Any, actor: str,
                         args: list[str]) -> None:
        target = await self._need_target(chat_id, args)
        if not target:
            return
        if len(args) < 2 or not args[1].lstrip("-").isdigit():
            await self.send(chat_id, "用法：<code>/renew 用户名 天数</code>")
            return
        days = int(args[1])
        if _GROUP.get():
            nonce = secrets.token_hex(6)
            self._pending[self._pkey(chat_id)] = (
                "admin_confirm", time.time() + PENDING_TTL,
                {"action": "renew_one", "user_id": str(target.get("emby_user_id")),
                 "days": days, "actor": actor, "nonce": nonce,
                 "username": target.get("username")})
            shown = await self._show(
                chat_id,
                f"⚠ 确认给 <b>{escape(str(target.get('username')))}</b> 续期 {days} 天？",
                [[{"text": "✅ 确认续期", "callback_data": f"admin_ok:{nonce}"},
                  {"text": "✖ 取消", "callback_data": "admin_cancel"}]])
            if shown:
                self._pending[self._pkey(chat_id)][2]["message_id"] = self._panel.get(self._pkey(chat_id))
                self._remember_admin_panel(chat_id, target, actor)
            else:
                self._pending.pop(self._pkey(chat_id), None)
            return shown
        updated = self._members.renew(str(target.get("emby_user_id")), days,
                                      actor=actor)
        notice = await self._after_member_change(target)
        return await self._show(
            chat_id,
            f"✅ <b>{escape(str(target.get('username')))}</b> 已续期 {days} 天，"
            f"现在{_fmt_expiry(updated.get('expires_at_effective', updated.get('expires_at')))}。{notice}")

    async def _cmd_renewall(self, chat_id: Any, actor: str,
                            args: list[str]) -> None:
        if not args or not args[0].lstrip("-").isdigit():
            await self.send(chat_id, "用法：<code>/renewall 天数</code>")
            return
        days = int(args[0])
        user_ids = [str(m["emby_user_id"]) for m in self._members.list(limit=5000)]
        total = len(user_ids)
        # Everyone at once is not undoable, so it is confirmed before it runs.
        nonce = secrets.token_hex(6)
        self._pending[self._pkey(chat_id)] = (
            "admin_confirm", time.time() + PENDING_TTL,
            {"action": "renewall", "days": days, "actor": actor, "user_ids": user_ids,
             "nonce": nonce})
        await self.send(
            chat_id,
            f"⚠ <b>全员续期</b>\n\n将给 <b>{total}</b> 个账号各加 {days} 天。\n\n确认执行？",
            [[{"text": "✅ 确认", "callback_data": f"admin_ok:{nonce}"},
              {"text": "✖ 取消", "callback_data": "admin_cancel"}]])
        self._pending[self._pkey(chat_id)][2]["message_id"] = self._panel.get(self._pkey(chat_id))

    async def _cmd_rm(self, chat_id: Any, actor: str,
                      args: list[str]) -> None:
        target = await self._need_target(chat_id, args)
        if not target:
            return
        user_id = str(target.get("emby_user_id"))
        preview = self._members.delete_preview(user_id, cascade=False)
        available = preview.get("available_cascade") or []
        lines = [
            "⚠ <b>确认删除</b>\n",
            f"账号：<b>{escape(str(preview['target'].get('username') or user_id))}</b>",
            f"注册渠道：{escape(str(preview['target'].get('register_via') or 'legacy'))}",
        ]
        if available:
            lines.append("\n连带邀请人是单独操作，不会随「只删本人」一起执行：")
            lines.extend(
                f"· {escape(str(row.get('username') or row.get('emby_user_id')))}"
                f"（{escape(str(row.get('reason') or ''))}）" for row in available)
        lines.append("\n同时会删除 Emby 账号，且<b>不可恢复</b>。")
        nonce = secrets.token_hex(6)
        self._pending[self._pkey(chat_id)] = (
            "admin_confirm", time.time() + PENDING_TTL,
            {"action": "rm", "user_id": user_id, "actor": actor, "nonce": nonce,
             "username": target.get("username") or user_id,
             "self_ids": [user_id],
             "cascade_ids": [user_id] + [str(r['emby_user_id']) for r in available]})
        buttons = [[{"text": "🗑 只删本人", "callback_data": f"rm_self:{nonce}"}]]
        if available:
            buttons.append([{"text": "⚠ 连带邀请人", "callback_data": f"rm_cascade:{nonce}"}])
        buttons.append([{"text": "✖ 取消", "callback_data": "admin_cancel"}])
        await self._show(chat_id, "\n".join(lines), buttons)
        self._pending[self._pkey(chat_id)][2]["message_id"] = self._panel.get(self._pkey(chat_id))
        self._remember_admin_panel(chat_id, target, actor)

    async def _cmd_score(self, chat_id: Any, actor: str,
                         args: list[str]) -> None:
        target = await self._need_target(chat_id, args)
        if not target:
            return
        if len(args) < 2:
            await self.send(chat_id, "用法：<code>/score 用户名 ±数量</code>")
            return
        raw = args[1].lstrip("+")
        if not raw.lstrip("-").isdigit():
            await self.send(chat_id, "积分数量必须是整数。")
            return
        delta = int(raw)
        if self._points is None:
            await self.send(chat_id, "积分服务不可用。")
            return
        user_id = str(target.get("emby_user_id"))
        if _GROUP.get():
            nonce = secrets.token_hex(6)
            self._pending[self._pkey(chat_id)] = (
                "admin_confirm", time.time() + PENDING_TTL,
                {"action": "score_one", "user_id": user_id, "delta": delta,
                 "actor": actor, "nonce": nonce, "username": target.get("username")})
            shown = await self._show(
                chat_id,
                f"⚠ 确认给 <b>{escape(str(target.get('username')))}</b> 积分 {delta:+d}？",
                [[{"text": "✅ 确认", "callback_data": f"admin_ok:{nonce}"},
                  {"text": "✖ 取消", "callback_data": "admin_cancel"}]])
            if shown:
                self._pending[self._pkey(chat_id)][2]["message_id"] = self._panel.get(self._pkey(chat_id))
                self._remember_admin_panel(chat_id, target, actor)
            else:
                self._pending.pop(self._pkey(chat_id), None)
            return shown
        try:
            balance = self._points.add(user_id, delta, "admin.adjust",
                                       ref="tg", actor=actor)
        except ValueError as exc:
            await self.send(chat_id, f"❌ {_public_error(exc)}")
            return
        self._members.audit(actor, "points.adjust", user_id, f"delta={delta}")
        return await self._show(
            chat_id,
            f"✅ <b>{escape(str(target.get('username')))}</b> 积分 {delta:+d}，当前 {balance}。")

    async def _cmd_scoreall(self, chat_id: Any, actor: str,
                            args: list[str]) -> None:
        if not args or not args[0].lstrip("+-").isdigit():
            await self.send(chat_id, "用法：<code>/scoreall 数量</code>")
            return
        amount = int(args[0].lstrip("+"))
        user_ids = [str(m["emby_user_id"]) for m in self._members.list(limit=5000)]
        total = len(user_ids)
        nonce = secrets.token_hex(6)
        self._pending[self._pkey(chat_id)] = (
            "admin_confirm", time.time() + PENDING_TTL,
            {"action": "scoreall", "amount": amount, "actor": actor, "user_ids": user_ids,
             "nonce": nonce})
        await self.send(
            chat_id,
            f"⚠ <b>全员积分</b>\n\n将给 <b>{total}</b> 个账号各 {amount:+d} 分。\n\n确认执行？",
            [[{"text": "✅ 确认", "callback_data": f"admin_ok:{nonce}"},
              {"text": "✖ 取消", "callback_data": "admin_cancel"}]])
        self._pending[self._pkey(chat_id)][2]["message_id"] = self._panel.get(self._pkey(chat_id))

    async def _cmd_gift(self, chat_id: Any, actor: str,
                        args: list[str]) -> None:
        target = await self._need_target(chat_id, args)
        if not target:
            return
        if len(args) < 3:
            await self.send(
                chat_id,
                "用法：<code>/gift 用户名 days|bandwidth|invite 数量</code>")
            return
        kind = args[1].lower()
        if not args[2].isdigit():
            await self.send(chat_id, "数量必须是正整数。")
            return
        if self._shop is None:
            await self.send(chat_id, "商城服务不可用。")
            return
        # Shared administrator reward, deliberately outside catalogue fulfilment.
        note = grant_reward(self._members._db, self._members,
                            str(target.get("emby_user_id")), kind, int(args[2]), actor)
        notice = await self._after_member_change(target)
        await self.send(chat_id, f"🎁 已发放给 <b>{escape(str(target.get('username')))}</b>：{note}{notice}")

    async def _code_prompt(self, chat_id: Any, message_id: int, *,
                           include_links: bool = False, nonce: str = "",
                           group_id: str = "standard", days: int = 30, count: int = 1) -> None:
        nonce = nonce or secrets.token_hex(6)
        self._pending[self._pkey(chat_id)] = (
            "admin_code", time.time() + PENDING_TTL,
            {"include_links": include_links, "nonce": nonce, "message_id": message_id,
             "group_id": group_id, "days": days, "count": count})
        groups = [g["id"] for g in (self._groups.list() if self._groups else [])][:3] or ["standard", WHITELIST_GROUP_ID]
        if WHITELIST_GROUP_ID not in groups:
            groups.append(WHITELIST_GROUP_ID)
        group_row = [
            {"text": ("✓ " if group_id == gid else "") + ("💠 白名单" if gid == WHITELIST_GROUP_ID else f"👤 {gid}"),
             "callback_data": f"admin_code_set:{nonce}:g:{gid}"}
            for gid in groups[:3]
        ]
        days_row = [
            {"text": ("✓ " if days == d else "") + ("永久" if d == 0 else f"{d}天"),
             "callback_data": f"admin_code_set:{nonce}:d:{d}"}
            for d in (7, 30, 90, 365, 0)
        ]
        count_row = [
            {"text": ("✓ " if count == c else "") + f"{c}张",
             "callback_data": f"admin_code_set:{nonce}:c:{c}"}
            for c in (1, 5, 10, 20)
        ]
        keyboard = [
            group_row,
            days_row[:3],
            days_row[3:] + count_row[:2],
            count_row[2:] + [{"text": f"🚀 立即生成 ({count}张)", "callback_data": f"admin_code_mint:{nonce}"}],
            [
                {"text": ("✓ " if not include_links else "") + "仅卡密",
                 "callback_data": f"admin_code_mode:{nonce}:plain"},
                {"text": ("✓ " if include_links else "") + "卡密＋领取链接",
                 "callback_data": f"admin_code_mode:{nonce}:links"},
            ],
            [{"text": "◀ 返回管理", "callback_data": "admin"}],
        ]
        mode = "卡密＋领取链接" if include_links else "仅卡密"
        days_label = "永久" if days == 0 else f"{days} 天"
        await self._edit(
            chat_id, message_id,
            f"🎟 <b>生成卡密</b>\n\n"
            f"当前选择：<b>{escape(group_id)} · {days_label} · {count} 张</b>\n"
            f"输出格式：<b>{mode}</b>\n\n"
            "可直接点选下方参数并点击「🚀 立即生成」，或发送：<code>套餐id 天数 数量</code>\n"
            "例如 <code>standard 30 5</code>", keyboard)

    async def _cmd_code(self, chat_id: Any, actor: str,
                        args: list[str], *, include_links: bool = False) -> None:
        if _GROUP.get():
            await self.send(chat_id, "请私聊生成卡密。")
            return
        if (len(args) not in (3, 4) or not args[1].isdigit() or not args[2].isdigit()
                or (len(args) == 4 and args[3].lower() not in ("links", "plain"))):
            await self.send(chat_id, "用法：<code>/code 套餐id 天数 数量 [links]</code>\n"
                            "加上 <code>links</code> 可附领取链接；管理菜单也可直接选择格式。")
            return
        if self._registration is None:
            await self.send(chat_id, "注册服务不可用。")
            return
        if len(args) == 4:
            include_links = args[3].lower() == "links"
        if include_links:
            self._check_bot_identity()
            if not self.enabled or not self._start_link("preview"):
                await self.send(chat_id, "机器人链接尚未就绪，未生成卡密。请稍后重新打开生成卡密。")
                return
        try:
            issued = self._registration.generate_redeem(
                args[0], int(args[1]), int(args[2]), note=f"tg:{actor}")
        except ConfigError as exc:
            await self.send(chat_id, f"❌ {_public_error(exc)}")
            return
        waiting = self._pending.get(self._pkey(chat_id))
        if waiting and waiting[0] == "admin_code":
            self._pending.pop(self._pkey(chat_id), None)
        self._members.audit(actor, "redeem.generate", "",
                            f"group={args[0]} days={args[1]} count={args[2]} links={include_links}")
        heading = f"🎟 已生成 {len(issued)} 张卡密（{args[1]} 天）：\n"
        entries, plain_entries = [], []
        for row in issued:
            code = str(row["code"])
            link = self._start_link(code) if include_links else ""
            entries.append(f"<code>{escape(code)}</code>" + ("\n" + escape(link) if link else ""))
            plain_entries.append(code + ("\n" + link if link else ""))
        body = heading + "\n" + "\n\n".join(entries)
        if len(body) <= 3800:
            sent = await self.send(chat_id, body)
        else:
            # One document avoids truncating credentials/links or flooding the
            # chat with a large batch of separate Telegram messages.
            name = "cards-with-links.txt" if include_links else "cards.txt"
            caption = heading.strip() + "\n完整结果见附件" + ("（含领取链接）" if include_links else "")
            result = await self._call_multipart(
                "sendDocument", {"chat_id": str(chat_id), "caption": caption},
                {"document": (name, "\n\n".join(plain_entries).encode(), "text/plain; charset=utf-8")})
            sent = isinstance(result, dict) and bool(result.get("message_id"))
        if not sent:
            batch = escape(str(issued[0].get("batch") or "")) if issued else ""
            await self.send(chat_id, "卡密已生成，但结果未确认送达。请在网页卡密管理导出该批次，勿重复生成。\n"
                            f"批次：<code>{batch}</code>")

    async def _cmd_invite(self, chat_id: Any, actor: str,
                          args: list[str]) -> None:
        target = await self._need_target(chat_id, args)
        if not target:
            return
        if len(args) < 2 or not args[1].lstrip("-").isdigit():
            await self.send(chat_id, "用法：<code>/invite 用户名 次数</code>")
            return
        amount = int(args[1])
        user_id = str(target.get("emby_user_id"))
        self._db.execute(
            "UPDATE members SET invite_quota=MAX(0,COALESCE(invite_quota,0)+?),"
            "updated_at=? WHERE emby_user_id=?",
            (amount, int(time.time()), user_id))
        self._members.audit(actor, "member.invite_quota", user_id,
                            f"delta={amount}")
        after = self._members.get(user_id) or {}
        await self.send(
            chat_id,
            f"✅ <b>{escape(str(target.get('username')))}</b> 邀请名额 {amount:+d}，"
            f"当前 {after.get('invite_quota') or 0} 个。")

    async def _cmd_auth(self, chat_id: Any, actor: str,
                        args: list[str]) -> None:
        if not args:
            await self.send(chat_id, "用法：<code>/auth Telegram数字ID</code>")
            return
        if self._registration is None:
            await self.send(chat_id, "注册服务不可用。")
            return
        self._registration.grant_admin(args[0], granted_by=actor)
        self._members.audit(actor, "registration.grant", str(args[0]),
                            "admin grant via bot")
        await self.send(
            chat_id,
            f"✅ 已授权 <code>{args[0]}</code>，该 Telegram 现在可以直接注册。")

    # -- destructive confirmations -------------------------------------------

    async def _admin_confirm(self, chat_id: Any, message_id: int,
                             member: dict[str, Any]) -> None:
        """Run the action the operator just confirmed.

        Re-checks the role at execution time: the confirmation may have sat on
        screen while the person tapping it was demoted.
        """
        waiting = self._pending.pop(self._pkey(chat_id), None)
        if (not waiting or waiting[0] != "admin_confirm" or waiting[1] < time.time()
                or (waiting[2].get("message_id") is not None
                    and waiting[2]["message_id"] != message_id)):
            await self._edit(chat_id, message_id, "这个确认已经过期了。")
            return
        if not self.is_admin(member):
            await self._edit(chat_id, message_id, "⛔ 无权限。")
            return
        extra = waiting[2]
        action = str(extra.get("action") or "")
        if action in ('renew_one', 'score_one'):
            if extra.get('consumed'):
                return
            # Cards hold the same draft object: consume before any remote
            # await, so a restored old card cannot replay the single-user op.
            extra['consumed'] = True
        actor = str(extra.get("actor") or "tg:admin")

        if action == "renew_one":
            days = int(extra.get("days") or 0)
            uid = str(extra.get("user_id") or "")
            row = self._members.get(uid)
            if not row:
                await self._edit(chat_id, message_id, "这个用户已经不在了。")
                return
            try:
                updated = self._members.renew(uid, days, actor=actor)
            except (ValueError, KeyError) as exc:
                await self._edit(chat_id, message_id, f"❌ {_public_error(exc)}")
                return
            notice = await self._after_member_change(row)
            await self._edit(
                chat_id, message_id,
                f"✅ <b>{escape(str(row.get('username')))}</b> 已续期 {days} 天，"
                f"现在{_fmt_expiry(updated.get('expires_at_effective', updated.get('expires_at')))}。{notice}")
            return

        if action == "score_one":
            delta = int(extra.get("delta") or 0)
            uid = str(extra.get("user_id") or "")
            if not self._members.get(uid):
                await self._edit(chat_id, message_id, "这个用户已经不在了。")
                return
            if self._points is None:
                await self._edit(chat_id, message_id, "积分服务不可用。")
                return
            try:
                balance = self._points.add(uid, delta, "admin.adjust", ref="tg", actor=actor)
            except ValueError as exc:
                await self._edit(chat_id, message_id, f"❌ {_public_error(exc)}")
                return
            self._members.audit(actor, "points.adjust", uid, f"delta={delta}")
            await self._edit(
                chat_id, message_id,
                f"✅ <b>{escape(str(extra.get('username') or uid))}</b> 积分 {delta:+d}，当前 {balance}。")
            return

        if action == "renewall":
            days = int(extra.get("days") or 0)
            done, unconfirmed = 0, 0
            authority_notice = ''
            reviewer_tg = _ACTOR.get() or str(member.get('tg_user_id') or chat_id)
            for uid in extra.get("user_ids", []):
                reviewer = self._member_for_chat(reviewer_tg)
                if not self.is_admin(reviewer) or reviewer['emby_user_id'] != member['emby_user_id']:
                    authority_notice = '\n⚠ 管理员身份或权限已变化，剩余未执行。'
                    break
                row = self._members.get(uid)
                if not row:
                    continue
                with contextlib.suppress(Exception):
                    self._members.renew(str(row.get("emby_user_id")), days,
                                        actor=actor)
                    done += 1
                    unconfirmed += bool(await self._after_member_change(row))
            notice = f'\n⚠ 本地已更新，其中 {unconfirmed} 个账号远端未确认，请重试同步。' if unconfirmed else ''
            await self._edit(chat_id, message_id,
                             f"✅ 已为 {done} 个账号各续期 {days} 天。{notice}{authority_notice}")
            return

        if action == "scoreall":
            amount = int(extra.get("amount") or 0)
            done = 0
            for uid in extra.get("user_ids", []):
                row = self._members.get(uid)
                if not row:
                    continue
                with contextlib.suppress(Exception):
                    self._points.add(str(row.get("emby_user_id")), amount,
                                     "admin.adjust", ref="scoreall",
                                     actor=actor)
                    done += 1
            await self._edit(chat_id, message_id,
                             f"✅ 已为 {done} 个账号各调整 {amount:+d} 分。")
            return

        if action == "rm":
            user_id = str(extra.get("user_id") or "")
            cascade = bool(extra.get("cascade"))
            from app.modules import member_ops
            confirm_ids = extra.get('cascade_ids' if cascade else 'self_ids')
            reviewer_tg = _ACTOR.get() or str(member.get('tg_user_id') or chat_id)
            def authorized() -> bool:
                current = self._member_for_chat(reviewer_tg)
                return self.is_admin(current) and current['emby_user_id'] == member['emby_user_id']
            try:
                result = await member_ops.execute_delete(
                    self._members, self._emby, user_id, actor=actor,
                    cascade=cascade, delete_emby=True, confirm_ids=confirm_ids,
                    authorize=authorized, review_source='admin')
                if result.get('invite_case_id'):
                    self.announce_invite_cases()
            except (KeyError, ConfigError, ConflictError) as exc:
                await self._edit(chat_id, message_id, '❌ 删除未执行：' + escape(str(exc)))
                return
            removed = result.get("removed") or []
            failed = result.get("emby_failed") or []
            note = ""
            if failed:
                await self._edit(chat_id, message_id,
                    f'❌ 删除未全部完成：已移除 {len(removed)} 个，保留 {len(result.get("retained") or [])} 个，请核查后重试。')
                return
            if cascade:
                extra_n = max(0, len(removed) - 1)
                await self._edit(
                    chat_id, message_id,
                    f"🗑 已删除 <b>{escape(str(extra.get('username')))}</b>"
                    f"（连带 {extra_n} 个账号）{note}。")
            else:
                await self._edit(
                    chat_id, message_id,
                    f"🗑 已删除 <b>{escape(str(extra.get('username')))}</b>"
                    f"（仅本人）{note}。")
            return

        await self._edit(chat_id, message_id, "未知操作。")

    # -- update handling ------------------------------------------------------

    def _reply_target_id(self, message: dict[str, Any]) -> str | None:
        reply = message.get("reply_to_message") or {}
        origin = reply.get("forward_origin") or {}
        sender = origin.get("sender_user") if origin.get("type") == "user" else reply.get("from")
        if sender and not sender.get("is_bot") and sender.get("id"):
            return str(sender["id"])
        return None

    @staticmethod
    def _is_amount_token(token: str) -> bool:
        raw = str(token or "").lstrip("+")
        return bool(raw.lstrip("-").isdigit() and len(raw.lstrip("-")) <= 5)

    def _with_reply_target(self, text: str, message: dict[str, Any]) -> str:
        if not text.startswith("/"):
            return text
        parts = text.split()
        command = parts[0].lower().lstrip("/").split("@", 1)[0]
        if command not in ADMIN_TARGET_COMMANDS:
            return text
        target = self._reply_target_id(message)
        if not target:
            return text
        args = parts[1:]
        if command in ("renew", "score"):
            if args and not self._is_amount_token(args[0]):
                return text
            return f"/{command} {target}" + ((" " + " ".join(args)) if args else "")
        if not args:
            return f"/{command} {target}"
        return text

    async def _handle_message(self, message: dict[str, Any]) -> None:
        message = await self._unmask_anonymous_admin(message)
        with self._group_command_context(message):
            await self._handle_current_message(message)
        with contextlib.suppress(Exception):
            await self._drain_group_commands()

    async def _handle_current_message(self, message: dict[str, Any]) -> None:
        chat_id = (message.get("chat") or {}).get("id")
        from_user = message.get("from") or {}
        tg_user_id = str(from_user.get("id") or "")
        tg_username = str(from_user.get("username") or "")
        tg_name = from_user.get("first_name") or tg_username or "朋友"
        text = str(message.get("text") or "").strip()
        if not chat_id or not tg_user_id:
            return
        if message.get('pinned_message'):
            await self._lottery_pin_cleanup(message)
        if await self._play_command(message):
            return
        if await self._packet_command(message):
            return
        checkin = self._checkin_command(text)
        if checkin:
            try:
                reliable_user(message)
            except GroupPointsError:
                return
            if (message.get('chat') or {}).get('type') not in ('private', 'group', 'supergroup'):
                return
            if type(message.get('message_id')) is not int or message['message_id'] <= 0:
                return
            if self._private_chat(message) and chat_id != from_user['id']:
                return
            self._check_bot_identity()
            suffix = checkin.group(1)
            if suffix and (not self._bot_username or suffix.lower() != self._bot_username.lower()):
                return
        if self._anonymous_sender(message):
            if (text and text.split()[0].lower().split('@', 1)[0] in ('/kk', '/transfer', '/转账')
                    and not self._addressed_to_other_bot(text)
                    and self._group_chat_allowed(message.get('chat') or {})):
                await self.send(chat_id, '⛔ 无法核实匿名管理身份：请给自己设一个与其他匿名管理员不同的头衔，'
                                '或使用本人账号发送 ' + ('/kk' if text.split()[0].lower().split('@', 1)[0] == '/kk'
                                                     else '/transfer') + '。')
            return
        custom_password = (self._private_chat(message) and self._password_custom_waiting(chat_id)
                           and not self._password_navigation(str(message.get("text") or "")))
        if not custom_password and self._addressed_to_other_bot(text):
            return
        in_group = not self._private_chat(message)
        if in_group and not self._group_chat_allowed(message.get("chat") or {}):
            return

        self._remember_tg_user(from_user)
        reply_user = (message.get('reply_to_message') or {}).get('from') or {}
        self._remember_tg_user(reply_user)
        tg_name = self._tg_profiles.get(tg_user_id, {}).get('display_name') or tg_name
        with self._bind_session(chat_id, tg_user_id, group=in_group,
                                thread_id=self._thread_id(message)):
            await self._handle_bound_message(
                message, chat_id, tg_user_id, tg_username, tg_name, text, in_group)

    async def _handle_bound_message(self, message: dict[str, Any], chat_id: Any,
                                    tg_user_id: str, tg_username: str, tg_name: str,
                                    text: str, in_group: bool) -> None:
        if requests_paused() and text:
            words = text.split()
            verb = words[0].lower().split('@', 1)[0] if words else ''
            if verb in ('/request', '/requests') or (verb == '/start' and words[1:2] == ['requests']):
                return
        activity_command = text.lower().split('@')[0]
        actions = {'/renew30': 'renew', '/autorenew_on': 'auto:on', '/autorenew_off': 'auto:off',
                   '/activity': 'status', '等级权益': 'status', '保号': 'status',
                   '续费': 'renew', '续费30天': 'renew', '开启自动保号': 'auto:on', '关闭自动保号': 'auto:off'}
        if activity_command in actions:
            try:
                reliable_user(message)
            except GroupPointsError:
                return
            suffix = text.partition('@')[2]
            self._check_bot_identity()
            if suffix and suffix.lower() != self._bot_username.lower():
                return
            if (not in_group and str(chat_id) != tg_user_id or self._anonymous_sender(message)
                    or type(message.get('message_id')) is not int or message['message_id'] <= 0):
                return
            await self._activity_action(chat_id, message['message_id'], self._member_for_chat(tg_user_id), actions[activity_command], actor=tg_user_id, in_group=in_group)
            return
        if self._checkin_command(text):
            with self._checkin_cleanup_context(message, command=True, actor=tg_user_id):
                member = self._member_for_chat(tg_user_id)
                if not member or await self.membership.gate(
                        chat_id, tg_user_id, fresh_message=True,
                        reply_to_message_id=message['message_id']):
                    luck = text.lstrip('/').split('@')[0].lower() in ('运气签到', 'luckcheckin')
                    await self._checkin(chat_id, message['message_id'], member, tg_name,
                                        mode='luck' if luck else 'normal')
            return
        command = text.split()[0].lower().split('@', 1)[0] if text else ''
        reply = (message.get('reply_to_message') or {}).get('message_id')
        waiting = self._pending.get(self._pkey(chat_id))
        business_input = not in_group or text.startswith('/') or bool(
            waiting and reply and waiting[2].get('message_id') == reply)
        raw_password = str(message.get("text") or "")
        if (not in_group and self._password_custom_waiting(chat_id)
                and not self._password_navigation(raw_password)):
            if await self.membership.gate(chat_id, tg_user_id):
                await self._password_flow_text(chat_id, tg_user_id, raw_password, message)
            return
        claim = None
        if not in_group:
            parts = text.split()
            token = parts[1] if command == '/start' and len(parts) == 2 else text
            if looks_like_credential(token) and token.upper().startswith(('GIFT', 'LOT')):
                # Validate recipient BEFORE the membership guide. A foreign
                # link must not fall back to the clicker's own authorisation.
                self._pending.pop(self._pkey(chat_id), None)
                for key, saved in list(self._gift_claims.items()):
                    if key[0] == str(chat_id) and saved[1] == tg_user_id:
                        self._gift_claims.pop(key, None)
                problem = self._gift_claim_problem(tg_user_id, token)
                if problem:
                    await self._show(chat_id, '❌ ' + escape(problem), BACK_HOME)
                    return
                claim = (time.time() + PENDING_TTL, tg_user_id, token)
            elif waiting and waiting[0] == 'username' and not text.startswith('/'):
                admission = waiting[2].get('admission')
                if str(getattr(admission, 'credential', '')).startswith(('GIFT', 'LOT')):
                    claim = (waiting[1], tg_user_id, admission.credential)
        if (business_input and command not in ('/help', '/rules', '/cancel')
                and not await self.membership.gate(chat_id, tg_user_id)):
            mid = self._panel.get(self._pkey(chat_id))
            if claim and mid:
                self._gift_claims[(str(chat_id), int(mid))] = claim
            return
        mid = reply or self._panel.get(self._pkey(chat_id))
        panel = self._admin_panel(chat_id, mid)
        is_input = not text.startswith('/') or text.split('@', 1)[0] == '/cancel'
        if panel and is_input:
            if not self._admin_panel_authorized(panel, tg_user_id):
                return
            if panel['expires'] <= time.time():
                self._admin_panels.pop((str(chat_id), int(mid)), None)
                self._pending.pop(self._pkey(chat_id), None)
                if in_group:
                    return
                if reply == mid or text.split('@', 1)[0] == '/cancel':
                    key = self._pkey(chat_id)
                    old = self._saved_menu(chat_id) or int(mid)
                    old_panel = self._panel.pop(key, None)
                    try:
                        await self._show(
                            chat_id,
                            '管理会话已过期，未执行修改；请重新 /kk 查询或使用下方管理入口。',
                            self.admin_menu(),
                        )
                    finally:
                        new = self._menu_panel.get(key)
                        if old and new and new != old:
                            await self._retire_menu(chat_id, old)
                        elif key not in self._panel and old_panel:
                            self._panel[key] = old_panel
                    return
                panel = None
        if panel and is_input:
            pending = panel.get('pending')
            if in_group and reply != mid and text.split('@', 1)[0] != '/cancel':
                return  # group input must answer the card; /cancel may cancel the current one
            self._touch_panel(chat_id, mid)
            if pending and pending[1] > time.time():
                self._pending[self._pkey(chat_id)] = pending
            else:
                self._pending.pop(self._pkey(chat_id), None)
            if (not pending or pending[0] == 'admin_user') and not text.startswith('/'):
                if not in_group:
                    key = self._pkey(chat_id)
                    old_mid = int(mid)
                    self._panel.pop(key, None)
                    await self._return_admin_target(
                        chat_id, old_mid,
                        '\n💡 请点击卡片上的操作按钮；查找其他用户请点「◀ 返回管理」或发送 /kk 用户名。',
                    )
                    new_mid = self._panel.get(key)
                    if new_mid and new_mid != old_mid:
                        self._admin_panels.pop((str(chat_id), old_mid), None)
                        await self._retire_menu(chat_id, old_mid)
                    elif not new_mid:
                        self._panel[key] = old_mid
                return
        try:
            await self._dispatch_bound_message(message, chat_id, tg_user_id, tg_username,
                                                tg_name, text, in_group)
        finally:
            self._save_admin_pending(chat_id)

    async def _dispatch_bound_message(self, message: dict[str, Any], chat_id: Any,
                                    tg_user_id: str, tg_username: str, tg_name: str,
                                    text: str, in_group: bool) -> None:
        self._sweep_pending()
        if (not in_group and self._requests_ready()
                and await self._rq_text(chat_id, self._member_for_chat(tg_user_id), text, message)):
            return
        waiting = self._pending.get(self._pkey(chat_id))
        if waiting and waiting[0] == "admin_find" and message.get("forward_origin"):
            origin = message["forward_origin"]
            sender = origin.get("sender_user") or {}
            if origin.get("type") == "user" and sender.get("id"):
                text = str(sender["id"])
            else:
                if in_group:
                    return
                await self._show(chat_id, "这条转发隐藏了发送者身份，请发送对方的 Telegram 数字 ID。",
                                 [[{"text": "◀ 返回管理", "callback_data": "admin"}]])
                return
        if in_group and await self._group_points_command(message):
            return
        text = self._with_reply_target(text, message)
        if waiting and text and not text.startswith("/"):
            if in_group:
                extra = waiting[2] or {}
                reply_id = ((message.get("reply_to_message") or {}).get("message_id"))
                if extra.get("message_id") and reply_id != extra.get("message_id"):
                    return
                if waiting[0] not in ("admin_renew_days", "admin_score_delta", "admin_find"):
                    return
            kind, _, extra = waiting
            try:
                if kind == "credential":
                    await self._submit_credential(chat_id, tg_user_id, text)
                    return
                if kind == "username":
                    await self._registration_password_start(
                        chat_id, tg_user_id, tg_username, text,
                        admission=extra.get("admission"))
                    return
                if kind == "title_create":
                    member = self._member_for_chat(tg_user_id)
                    if not member or member['emby_user_id'] != extra['user_id']:
                        self._pending.pop(self._pkey(chat_id),None)
                        return
                    try:
                        self._inventory.use(member['emby_user_id'],extra['card_id'],title=text)
                    except ValueError as exc:
                        await self._show(chat_id,escape(str(exc)),self.bag_menu())
                        return
                    self._pending.pop(self._pkey(chat_id),None)
                    await self._show(chat_id,'称号已创建，可免费佩戴。',[[{'text':'选择称号','callback_data':'titles'}]])
                    return
                if kind in ("transfer_to", "transfer_amount"):
                    member = self._member_for_chat(tg_user_id)
                    if not member:
                        self._pending.pop(self._pkey(chat_id), None)
                        await self.send(chat_id, "这个 Telegram 还没有账号。",
                                        self.guest_menu())
                        return
                    if kind == "transfer_to":
                        await self._transfer_pick_target(chat_id, member, text)
                    else:
                        await self._transfer_pick_amount(chat_id, member, extra, text)
                    return
                if kind in ("admin_find", "admin_renew_days", "admin_score_delta",
                            "admin_code", "admin_auth"):
                    member = self._member_for_chat(tg_user_id)
                    buried_mid: int | None = None
                    if not in_group and kind == "admin_find":
                        key = self._pkey(chat_id)
                        cur_mid = self._panel.get(key)
                        if cur_mid and self._last_chat_mid.get(str(chat_id), 0) > int(cur_mid):
                            buried_mid = int(cur_mid)
                            self._panel.pop(key, None)
                    await self._admin_handle_text(chat_id, member, kind, extra, text)
                    if buried_mid is not None:
                        new_mid = self._panel.get(self._pkey(chat_id))
                        if new_mid and new_mid != buried_mid:
                            self._admin_panels.pop((str(chat_id), buried_mid), None)
                            await self._retire_menu(chat_id, buried_mid)
                        elif not new_mid:
                            self._panel[self._pkey(chat_id)] = buried_mid
                    return
                if kind == "rebind_target":
                    await self._pick_rebind_target(chat_id, tg_user_id, text)
                    return
                if kind == "rebind_verify":
                    await self._submit_rebind(message, chat_id, tg_user_id, tg_username, text)
                    return
                if kind == "claim":
                    self._pending.pop(self._pkey(chat_id), None)
                    await self._show(chat_id, "认领已停用。已绑定用户直接使用；更换 TG 请申请换绑。", self.guest_menu())
                    return
            finally:
                if not in_group:
                    await self._delete_trigger_command(chat_id, message.get("message_id"))

        # Commands are dispatched after the pending-conversation check above,
        # which deliberately ignores anything starting with '/': a member who
        # typed a command instead of the answer they were asked for meant the
        # command, not a title called "/help".
        if text.startswith("/"):
            shown = await self._handle_command(
                chat_id, tg_user_id, tg_username, text, display_name=tg_name)
            command = text.split()[0].lower().split('@', 1)[0]
            if shown and in_group and command in GROUP_TEMP_COMMANDS and command not in ('/me', '/myinfo'):
                self._schedule_brief_cleanup(chat_id)
            return

        if in_group:
            return

        if looks_like_credential(text) and not self._member_for_chat(tg_user_id):
            await self._start_registration(chat_id, tg_user_id, credential=text)
            return

        await self._show_home(chat_id, tg_user_id, tg_name, fresh_panel=True)

    async def _handle_callback(self, callback: dict[str, Any]) -> None:
        data = str(callback.get("data") or "")
        message = callback.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        message_id = message.get("message_id")
        from_user = callback.get("from") or {}
        tg_user_id = str(from_user.get("id") or "")
        tg_name = from_user.get("first_name") or "朋友"
        callback_id = str(callback.get("id") or "")
        if requests_paused() and self._rq_submission_button(data):
            await self._answer_callback(callback_id)
            return
        if data.startswith(PLAY_CALLBACKS):
            await self._play_callback(data, message, from_user, callback_id)
            return
        if data.startswith(PACKET_CALLBACKS):
            await self._packet_callback(data, message, from_user, callback_id)
            return
        if data in ('checkin','luckcheckin','play_hub','points_board') or data.startswith(('activity:', 'notice:', 'card:', 'buy:', 'buyok:')):
            try:
                reliable_user({'from': from_user})
            except GroupPointsError:
                await self._answer_callback(callback_id, '无法核实真实操作者身份。')
                return
            if ((message.get('chat') or {}).get('type') not in ('private', 'group', 'supergroup')
                    or type(message_id) is not int or message_id <= 0
                    or (self._private_chat(message) and chat_id != from_user['id'])
                    or message.get('sender_chat') or message.get('is_automatic_forward')):
                await self._answer_callback(callback_id)
                return
        if data.startswith(GROUP_POINTS_CALLBACKS) and from_user.get('is_bot') is not False:
            await self._answer_callback(callback_id, '无法核实真实操作者身份。')
            return
        self._remember_tg_user(from_user)
        tg_name = self._tg_profiles.get(tg_user_id, {}).get('display_name') or tg_name
        await self._run_callback(data, chat_id, message_id, callback_id,
                                 tg_user_id, tg_name, message)

    async def _run_callback(self, data: str, chat_id: Any, message_id: Any,
                            callback_id: str, tg_user_id: str, tg_name: str,
                            message: dict[str, Any]) -> None:
        if not chat_id or not message_id:
            if callback_id:
                await self._answer_callback(callback_id)
            return
        in_group = not self._private_chat(message)
        if data.startswith(GROUP_POINTS_CALLBACKS) and (not in_group or not self._group_chat_allowed(message.get('chat') or {}) or self._anonymous_sender(message)):
            await self._answer_callback(callback_id, '仅限原授权群的确认卡操作。')
            return
        if in_group:
            if self._anonymous_sender(message) or not tg_user_id:
                if callback_id:
                    await self._answer_callback(callback_id, '无法核实操作者身份，请使用本人账号。' if data.startswith('admin_gift') else '')
                return
            if not self._group_chat_allowed(message.get("chat") or {}):
                if callback_id:
                    await self._answer_callback(callback_id, '此群未获授权，不能赠送开号。' if data.startswith('admin_gift') else '')
                return
        with self._bind_session(chat_id, tg_user_id, group=in_group,
                                thread_id=self._thread_id(message)):
            await self._run_bound_callback(
                data, chat_id, message_id, callback_id, tg_user_id, tg_name,
                message, in_group)

    async def _run_bound_callback(self, data: str, chat_id: Any, message_id: Any,
                                   callback_id: str, tg_user_id: str, tg_name: str,
                                   message: dict[str, Any], in_group: bool) -> None:
        if data.startswith(GROUP_POINTS_CALLBACKS):
            await self._group_points_callback(data, message, tg_user_id, callback_id)
            return
        if data.startswith('ic:'):
            await self._invite_case_callback(data, chat_id, message_id, callback_id, tg_user_id, tg_name)
            return
        # Committed receipt retries are recipient-only transport work, never
        # a replay of registration or an administrative operation.
        if data == 'urank_close' or data.startswith('urank:'):
            if data == 'urank_close':
                self._today_rank_boards.pop((str(chat_id), int(message_id)), None)
                await self._answer_callback(callback_id)
                await self._call("editMessageReplyMarkup", {
                    "chat_id": chat_id, "message_id": message_id,
                    "reply_markup": {"inline_keyboard": []}})
                return
            try:
                tokens = data.split(':', 1)[1].split('_')
                if len(tokens) not in (2, 3) or (len(tokens) == 3 and tokens[2] != 'today'):
                    raise ValueError('invalid pager')
                page, days = int(tokens[0]), int(tokens[1])
                today = len(tokens) == 3
            except (ValueError, IndexError):
                await self._answer_callback(callback_id, "页码无效。")
                return
            board = None
            if today:
                cached = self._today_rank_boards.get((str(chat_id), int(message_id)))
                if not cached or cached[0] <= time.time():
                    self._today_rank_boards.pop((str(chat_id), int(message_id)), None)
                    await self._answer_callback(callback_id, '此榜单快照已过期，请重新发送 /today。')
                    return
                board = cached[1]
            options = {'today': True, 'board': board} if today else {}
            await self._fill_watch_profiles(days, page, **options)
            pages = self._watch_rank_pages(days, **options)
            if page < 1 or page > len(pages):
                await self._answer_callback(callback_id, "没有这一页。")
                return
            await self._answer_callback(callback_id, f"第 {page} 页")
            keyboard = self._watch_rank_keyboard(page, len(pages), days, today=today)
            if message.get("photo") or (str(chat_id), int(message_id)) in self._photo_panels:
                await self._call("editMessageCaption", {
                    "chat_id": chat_id, "message_id": message_id,
                    "caption": pages[page - 1], "parse_mode": "HTML",
                    "reply_markup": {"inline_keyboard": keyboard}})
                return
            await self._edit(chat_id, message_id, pages[page - 1], keyboard)
            return
        if data.startswith('gift_receipt_retry:'):
            if in_group or not self._gift_receipts:
                await self._answer_callback(callback_id, '请在本人私聊查看注册群回执。')
                return
            try:
                rid = int(data.split(':', 1)[1])
                row = await self._gift_receipts.deliver(rid, retry_tg=tg_user_id)
                if row is None:
                    text = '这不是你的注册群回执。'
                elif row['status'] == 'sent':
                    text = '注册群回执已送达。'
                elif row['attempts'] >= 2:
                    text = '回执仍未送达，已保留失败记录，请联系管理员；账号注册不受影响。'
                else:
                    text = '原群或绑定状态暂不可用，请恢复后重试；账号注册不受影响。'
            except (ValueError, TypeError):
                text = '回执标识无效。'
            await self._answer_callback(callback_id, text)
            return
        # Review cards have independent persisted notice/authority checks.
        if data.startswith('tg_rebind_review:'):
            await self._dispatch_bound_callback(data, chat_id, message_id, callback_id,
                                                tg_user_id, tg_name, message, in_group)
            return
        self._sweep_pending()
        panel_key = (str(chat_id), int(message_id))
        if panel_key in self._retired_panels:
            await self._answer_callback(callback_id, '这张卡片已关闭或过期，请重新打开。')
            return
        owner = self._card_owner(chat_id, message_id)
        if in_group and owner != str(tg_user_id):
            await self._answer_callback(callback_id, '这不是你的操作卡片，请发送自己的命令。')
            return
        if data.startswith('activity:'):
            await self._answer_callback(callback_id)
            await self._activity_action(chat_id, int(message_id), self._member_for_chat(tg_user_id), data[len('activity:'):], actor=tg_user_id, in_group=in_group, callback=True)
            return
        if data in ('checkin', 'luckcheckin'):
            await self._answer_callback(callback_id)
            with self._checkin_cleanup_context(message, actor=tg_user_id):
                member = self._member_for_chat(tg_user_id)
                if not member or await self.membership.gate(
                        chat_id, tg_user_id, fresh_message=True,
                        reply_to_message_id=int(message_id)):
                    await self._checkin(chat_id, int(message_id), member, tg_name,
                                        mode='luck' if data == 'luckcheckin' else 'normal')
            return
        panel = self._admin_panel(chat_id, message_id)
        targeted = data.startswith(('admin_access_ok:', 'admin_gift', 'admin_renew', 'admin_score_pick:', 'admin_group_', 'rm_self:', 'rm_cascade:')) or (in_group and data.startswith('admin_ok:')) or data in (
            'admin_card', 'admin_more', 'admin_groups', 'admin_score', 'admin_rm', 'admin_usage',
            'admin_binding', 'admin_pro', 'admin_rev', 'admin_prouser', 'admin_disable', 'admin_enable')
        if panel:
            if not self._admin_panel_authorized(panel, tg_user_id):
                await self._answer_callback(callback_id, '管理员身份或权限已变化，请重新查询。')
                return
            pending = panel.get('pending')
            if pending and pending[1] > time.time():
                self._pending[self._pkey(chat_id)] = pending
            else:
                self._pending.pop(self._pkey(chat_id), None)
        elif targeted:
            # Never borrow the selected user from another message in this chat.
            await self._answer_callback(callback_id, '目标管理卡已失效，请重新 /kk 查询。')
            return
        if data.startswith('admin_gift') and panel and panel.get('user_id'):
            await self._answer_callback(callback_id, '对方已有账号，不能重复赠送开号。')
            return
        if data.startswith('admin_renew:'):
            # Old amount-only buttons have no one-use confirmation identity.
            await self._answer_callback(callback_id, '旧版快捷续期已失效，请重新选择续期并输入天数。')
            return
        if in_group:
            public = data in ('membership_recheck', 'me', 'me_status', 'usage', 'home', 'help', 'rules', 'rank', 'top',
                              'panel_close', 'play_hub', 'points_board', 'admin', 'admin_root', 'admin_find', 'admin_card',
                              'admin_groups', 'admin_more', 'admin_renew', 'admin_score', 'admin_usage',
                              'admin_rm', 'admin_cancel', 'admin_pro', 'admin_rev', 'admin_prouser', 'admin_gift', 'admin_disable', 'admin_enable')
            public = public or data.startswith(('admin_access_ok:', 'admin_ok:', 'admin_gift_ok:', 'admin_renew_pick:', 'admin_score_pick:', 'rank:', 'top:', 'heat:', 'admin_group_', 'rm_self:', 'rm_cascade:'))
            if not public:
                await self._answer_callback(callback_id, '请使用卡片上的私聊入口继续此操作。')
                return
        # Navigation ACKs remain prompt, but validation failures answer once
        # with their explanation instead of racing an earlier empty ACK.
        ack = None
        if not data.startswith(SELF_ANSWERING_CALLBACKS):
            ack = asyncio.create_task(self._answer_callback(callback_id))
            await asyncio.sleep(0)
        try:
            self._touch_panel(chat_id, message_id)
            if (data not in ('help', 'rules', 'panel_close', 'admin_cancel')
                    and not await self.membership.gate(chat_id, tg_user_id)):
                return
            if data == 'membership_recheck':
                current_mid = self._panel.get(self._pkey(chat_id), message_id)
                if not in_group and await self._resume_gift_claim(chat_id, current_mid, tg_user_id):
                    return
                waiting_password = self._pending.get(self._pkey(chat_id))
                if waiting_password and waiting_password[0].startswith('password_'):
                    self._pending.pop(self._pkey(chat_id), None)
                await self._show_home(chat_id, tg_user_id, tg_name)
                return
            if data in ('home', 'panel_close', 'register', 'personal_home'):
                self._gift_claims.pop(panel_key, None)
            if data == 'panel_close':
                self._pending.pop(self._pkey(chat_id), None)
                self._admin_panels.pop(panel_key, None)
                self._retired_panels[panel_key] = time.time() + PENDING_TTL
                await self._retire_menu(chat_id, int(message_id))
                self._panel.pop(self._pkey(chat_id), None)
                return
            if panel and data in ('admin_card', 'admin', 'home', 'admin_cancel',
                                  'admin_more', 'admin_usage', 'admin_binding'):
                await self._return_admin_target(chat_id, int(message_id),
                    '\n已取消，未执行本次修改。' if data == 'admin_cancel' else '')
                return
            if data == 'admin_root':
                await self._admin_home(chat_id, int(message_id), self._member_for_chat(tg_user_id))
                return
            if data == 'personal_home' and not in_group:
                self._admin_panels.pop(panel_key, None)
                self._pending.pop(self._pkey(chat_id), None)
                data = 'home'
            if in_group and data in ('me', 'me_status', 'usage', 'home'):
                member = self._member_for_chat(tg_user_id)
                if member:
                    await self._edit(chat_id, int(message_id), self._brief_card(member))
                return
            if in_group and data in ('help', 'rules'):
                body = RULES_TEXT if data == 'rules' else self._group_help_text(self._member_for_chat(tg_user_id))
                await self._edit(chat_id, int(message_id), body, self._group_account_menu())
                return
            await self._dispatch_bound_callback(data, chat_id, message_id, callback_id,
                                                tg_user_id, tg_name, message, in_group)
        finally:
            self._save_admin_pending(chat_id)
            if ack is not None:
                with contextlib.suppress(Exception):
                    await ack

    async def _dispatch_bound_callback(self, data: str, chat_id: Any, message_id: Any,
                                   callback_id: str, tg_user_id: str, tg_name: str,
                                   message: dict[str, Any], in_group: bool) -> None:
        if data.startswith("tg_rebind_review:"):
            if in_group:
                await self._review_rebind_callback(data, chat_id, message_id, tg_user_id, callback_id)
            else:
                await self._answer_callback(callback_id, "请在绑定群审核。")
            return  # independent review cards must never become personal menus
        owner = self._card_owner(chat_id, message_id)
        if in_group and owner and owner != str(tg_user_id):
            return
        if in_group and (data == 'me_proxy' or data.startswith('me_proxy:')):
            return
        if in_group and data in ("register", "claim", "rebind", "resetpw", "me_nodes", "me_routing",
                                 "req_new", "request_center", "watch_recent", "transfer", "shop", "invites", "invite_confirm"):
            return
        if in_group and (data.startswith(("resetpw", "delself:", "dev_kick:", "dev_ask:", "cardask:")) or data in ("delete_account", "library_stats")):
            return
        self._touch_panel(chat_id, message_id)
        if message.get('photo'):
            self._photo_panels.add((str(chat_id), int(message_id)))

        # Re-read binding state on every tap: the member could have been
        # unlinked from the panel while this keyboard sat on their screen.
        self._sweep_pending()
        member = self._member_for_chat(tg_user_id)
        waiting = self._pending.get(self._pkey(chat_id))
        # Leaving an input/confirmation screen also abandons its hidden draft.
        # Otherwise the next ordinary message can still transfer points or
        # submit a request after the member has returned to the parent menu.
        if data in ('home', 'me', 'bag', 'bag_records', 'request_center', 'admin', 'help', 'rules',
                    'shop', 'invites', 'invite_confirm', 'orders', 'my_requests', 'usage', 'watch_recent',
                    'me_status', 'me_points', 'me_nodes', 'me_routing', 'devices', 'expiry',
                    'play_hub', 'points_board', 'me_proxy', 'library_stats') or data.startswith(('me_proxy:', 'me_points:', 'orders:', 'dev_kick:', 'dev_ask:', 'cardask:')):
            self._pending.pop(self._pkey(chat_id), None)
            self._rq_abandon(chat_id)
            waiting = None
        if (waiting and ((waiting[0].startswith("password_") and not data.startswith("pw:"))
                         or (waiting[0] == 'account_delete' and not data.startswith('delself:'))
                         or (waiting[0] == 'shop_confirm' and not data.startswith('buyok:')))):
            self._pending.pop(self._pkey(chat_id), None)
        if data == "delete_account" or data.startswith("delself:"):
            if not in_group:
                await self._account_delete_callback(data, chat_id, message_id, tg_user_id)
            return
        if data.startswith("pw:"):
            if not in_group:
                await self._password_flow_callback(data, chat_id, message_id, tg_user_id)
            return

        if data == "register":
            await self._start_registration(chat_id, tg_user_id)
            return
        if data == "claim":
            self._pending.pop(self._pkey(chat_id), None)
            await self._edit(chat_id, message_id, "认领功能已停用。已绑定用户直接使用；更换 TG 请申请换绑。", self.guest_menu())
            return
        if data.startswith("rebind_retry:") and not in_group:
            await self._retry_rebind_notice(chat_id, tg_user_id, data.split(":", 1)[1])
            return
        if data == "rebind":
            await self._start_rebind(chat_id, tg_user_id)
            return
        if data in ('play_hub','points_board'):
            from app.modules.play_money import PlayError
            try:
                await self._play_menu_open(data,chat_id,tg_user_id,tg_name,message)
            except PlayError as exc:
                await self._answer_callback(callback_id,str(exc))
            return
        if data == "help":
            await self._edit(
                chat_id, message_id, self._help_text(member),
                self.help_menu())
            return
        if data == "rules":
            await self._edit(
                chat_id, message_id, RULES_TEXT,
                [[{"text": "◀ 帮助", "callback_data": "help"}]])
            return
        if data == "home":
            self._pending.pop(self._pkey(chat_id), None)
            await self._show_home(chat_id, tg_user_id, tg_name)
            return
        if data == "admin_ok" or data.startswith("admin_ok:"):
            waiting = self._pending.get(self._pkey(chat_id))
            if waiting and waiting[2].get("action") == "rm":
                return  # legacy generic confirmations cannot authorise deletion
            nonce = (waiting[2].get("nonce") if waiting else None)
            if data.startswith('admin_ok:') and not nonce:
                return
            if nonce and data != f"admin_ok:{nonce}":
                return
            await self._admin_confirm(chat_id, message_id, member)
            return
        if data.startswith(("rm_self:", "rm_cascade:")):
            waiting = self._pending.get(self._pkey(chat_id))
            if (not waiting or waiting[0] != "admin_confirm" or waiting[1] < time.time()
                    or waiting[2].get("action") != "rm"
                    or data.split(":", 1)[1] != waiting[2].get("nonce")
                    or (waiting[2].get("message_id") is not None
                        and waiting[2]["message_id"] != message_id)):
                return
            extra = dict(waiting[2])
            extra["cascade"] = data.startswith("rm_cascade:")
            self._pending[self._pkey(chat_id)] = (waiting[0], waiting[1], extra)
            await self._admin_confirm(chat_id, message_id, member)
            return
        if data == "admin_cancel":
            self._pending.pop(self._pkey(chat_id), None)
            cancel_kb = None if in_group else (self.admin_menu() if self.is_admin(member) else BACK_HOME)
            await self._edit(chat_id, message_id, "已取消，什么都没做。", cancel_kb)
            return
        if data == "admin":
            await self._admin_home(chat_id, message_id, member)
            return
        if data == "admin_find":
            await self._admin_prompt_find(chat_id, message_id, member)
            return
        if data == "admin_gift" or data.startswith("admin_gift_ok:"):
            await self._admin_gift(chat_id, message_id, member, data)
            return
        if data == "admin_reqs":
            if not self.is_admin(member):
                await self._edit(chat_id, message_id, "⛔ 无权限。")
                return
            actor = self._admin_actor(member, "")
            await self._cmd_req(chat_id, actor, ["active"])
            return
        if data == "admin_code" or data.startswith(("admin_code_mode:", "admin_code_set:", "admin_code_mint:")):
            if not self.is_admin(member):
                await self._edit(chat_id, message_id, "⛔ 无权限。")
                return
            if data == "admin_code":
                await self._code_prompt(chat_id, message_id)
                return
            parts = data.split(":")
            waiting = self._pending.get(self._pkey(chat_id))
            if (not waiting or waiting[0] != "admin_code" or waiting[1] <= time.time()
                    or len(parts) < 2 or waiting[2].get("nonce") != parts[1]
                    or waiting[2].get("message_id") != message_id):
                await self._edit(chat_id, message_id, "这次生成操作已结束，请重新打开生成卡密。",
                                 [[{"text": "◀ 返回管理", "callback_data": "admin"}]])
                return
            saved = waiting[2]
            group_id = str(saved.get("group_id") or "standard")
            days = int(saved.get("days") if saved.get("days") is not None else 30)
            count = int(saved.get("count") or 1)
            include_links = bool(saved.get("include_links"))
            if data.startswith("admin_code_mode:"):
                if len(parts) != 3 or parts[2] not in ("plain", "links"):
                    return
                await self._code_prompt(chat_id, message_id, include_links=parts[2] == "links",
                                        nonce=parts[1], group_id=group_id, days=days, count=count)
                return
            if data.startswith("admin_code_set:"):
                if len(parts) != 4:
                    return
                field, val = parts[2], parts[3]
                if field == "g":
                    group_id = val
                elif field == "d" and val.isdigit():
                    days = int(val)
                elif field == "c" and val.isdigit() and 1 <= int(val) <= 500:
                    count = int(val)
                await self._code_prompt(chat_id, message_id, include_links=include_links,
                                        nonce=parts[1], group_id=group_id, days=days, count=count)
                return
            if data.startswith("admin_code_mint:"):
                actor = self._admin_actor(member, "")
                await self._cmd_code(chat_id, actor, [group_id, str(days), str(count)],
                                     include_links=include_links)
                return
        if data == "admin_auth":
            if not self.is_admin(member):
                await self._edit(chat_id, message_id, "⛔ 无权限。")
                return
            self._pending[self._pkey(chat_id)] = (
                "admin_auth", time.time() + PENDING_TTL, {})
            await self._edit(
                chat_id, message_id,
                "✅ <b>预授权注册</b>\n\n请发送对方的 Telegram 数字 ID。",
                [[{"text": "◀ 返回管理", "callback_data": "admin"}]])
            return
        if data.startswith(("admin_access_ok:", "admin_renew", "admin_score_pick:", "admin_group_pick:", "admin_group_apply:")) or data in (
                "admin_pro", "admin_rev", "admin_prouser", "admin_score", "admin_rm",
                "admin_usage", "admin_binding", "admin_groups", "admin_card", "admin_more", "admin_disable", "admin_enable"):
            await self._admin_user_action(chat_id, message_id, member, data)
            return
        if data == "top" or data.startswith("top:"):
            days = 1
            if data.startswith("top:"):
                tail = data.split(":", 1)[1]
                if tail.isdigit():
                    days = 7 if int(tail) >= 3 else 1
            await self._open_ranking_card(chat_id, message_id, days)
            return
        if data.startswith("heat:"):
            tail = data.split(":", 1)[1]
            days = 7 if tail.isdigit() and int(tail) >= 3 else 1
            await self._open_ranking_card(chat_id, message_id, days, heat=True)
            return
        if data in ("rank_today", "watch_today"):
            await self._open_ranking_card(chat_id, message_id, 1, today=True)
            return
        if data in ("watch_yesterday", "watch_week"):
            await self._open_ranking_card(chat_id, message_id, 7 if data == "watch_week" else 1)
            return
        if data in ('points_rank', 'titles_rank'):
            if in_group:
                return
            if data == 'titles_rank':
                await self._open_ranking_card(chat_id, message_id, 7, heat=True)
                return
            lines = ['💰 <b>积分榜</b>\n']
            rows = self._points.top(limit=10) if self._points else []
            item_lines = []
            medals = ('🥇', '🥈', '🥉')
            for i, r in enumerate(rows, 1):
                uid = str(r.get('emby_user_id') or '')
                m = None
                if self._members is not None and hasattr(self._members, 'get'):
                    with contextlib.suppress(Exception):
                        m = self._members.get(uid)
                if m:
                    profile = self._tg_profiles.get(str(m.get('tg_user_id') or '')) or {}
                    label = (
                        str(profile.get('display_name') or m.get('tg_display_name') or '').strip()
                        or (f"@{profile.get('username') or m.get('tg_username')}" if (profile.get('username') or m.get('tg_username')) else '')
                        or ('成员' if m.get('tg_user_id') else '未绑定')
                    )
                else:
                    label = '成员'
                badge = medals[i - 1] if i <= 3 else f'{i}.'
                item_lines.append(f"{badge} <b>{escape(short_label(label, 32))}</b> · <b>{int(r.get('balance') or 0)}</b> 积分")
            if item_lines:
                lines.append('<blockquote>' + '\n'.join(item_lines) + '</blockquote>')
            else:
                lines.append('暂无排行数据。')
            await self._edit(chat_id, message_id, '\n'.join(lines), [[{'text':'◀ 返回排行榜','callback_data':'rank'}]])
            return
        if data == "rank" or data.startswith("rank:"):
            hours = 24
            if data.startswith("rank:"):
                tail = data.split(":", 1)[1]
                if tail.isdigit():
                    hours = 168 if int(tail) >= 48 else 24
            await self._open_ranking_card(chat_id, message_id, 7 if hours >= 168 else 1)
            return

        if not member:
            await self._edit(chat_id, message_id,
                             "这个 Telegram 还没有账号。", self.guest_menu())
            return

        if data == "me":
            await self._edit(
                chat_id, message_id,
                self._account_card(member), self.info_menu())
            return
        if data == "me_status":
            await self._edit(
                chat_id, message_id,
                self._whitelist_decoration(member)
                + f"📋 <b>{escape(str(member.get('username') or '-'))}</b>\n\n"
                f"状态：{self._status_label(member)}\n"
                f"用户组：{self._group_label(member)}\n"
                f"有效期：{_member_expiry_label(member)}\n"
                f"备注：{escape(str(member.get('note') or '—'))}",
                self.info_menu())
            return
        if data == "me_points" or data.startswith("me_points:"):
            page = 0
            if ":" in data:
                tail = data.split(":", 1)[1]
                if tail.isdigit():
                    page = int(tail)
            body, kb = self._points_view_data(member, page=page)
            await self._edit(chat_id, message_id, body, kb)
            return
        if data == "me_nodes":
            await self._edit(chat_id, message_id, await self._nodes_text(member),
                             self.nodes_menu())
            return
        if data == "library_stats":
            await self._edit(chat_id, message_id, await self._library_stats_text(),
                             self.library_stats_menu())
            return
        if data == "me_routing":
            await self._edit(chat_id, message_id, self._routing_text(), self.routing_menu())
            return
        if data == 'me_proxy':
            await self._edit(chat_id, message_id, self._proxy_text(), self.proxy_menu())
            return
        if data.startswith('me_proxy:'):
            await self._proxy_document(chat_id, message_id, data.split(':', 1)[1])
            return
        if data == "bag_records":
            await self._edit(chat_id, message_id, "📜 <b>记录</b>",
                             [[{"text": "📜 积分流水", "callback_data": "me_points"},
                               {"text": "🧾 兑换记录", "callback_data": "orders"}],
                              *self.bag_back()])
            return
        if data == "bag":
            await self._edit(chat_id, message_id, self._bag_text(member), self.bag_menu())
            return
        if data.startswith('notice:'):
            await self._custom_notice_view(chat_id, member, data.split(':', 1)[1]); return
        if data == 'inventory' or data.startswith('invpage:'):
            await self._inventory_view(chat_id,message_id,member,0 if data=='inventory' else data.split(':')[1]); return
        if data.startswith('cardask:'):
            await self._card_ask(chat_id,message_id,member,data.split(':')[1]); return
        if data.startswith('card:'):
            await self._card_use(chat_id,message_id,member,data.split(':')[1]); return
        if data == 'titles' or data.startswith('titlespage:'):
            await self._titles_view(chat_id,message_id,member,0 if data=='titles' else data.split(':')[1]); return
        if data.startswith('wear:') or data == 'title_retry':
            try:
                if data == 'title_retry': await self._titles.sync(member['emby_user_id'])
                else:
                    tid=data.split(':')[1]
                    await self._titles.wear(member['emby_user_id'],None if tid=='none' else int(tid))
                await self._titles_view(chat_id,message_id,member)
            except Exception as exc:  # noqa: BLE001 - no raw external error or false success
                await self._edit(chat_id,message_id,'称号操作失败：'+_public_error(exc),self.bag_menu())
            return
        if data in ("checkin", "luckcheckin"):
            await self._checkin(chat_id, message_id, member, tg_name,
                                mode='luck' if data == 'luckcheckin' else 'normal')
            return
        if data == "transfer":
            await self._transfer_start(chat_id, message_id)
            return
        if data == "transfer_ok":
            await self._transfer_execute(chat_id, message_id, member)
            return
        if data == "shop":
            await self._shop_view(chat_id, message_id, member)
            return
        if data.startswith("buy:"):
            await self._shop_confirm(chat_id, message_id, data.split(":", 1)[1])
            return
        if data.startswith("buyok:"):
            await self._shop_redeem(chat_id, message_id, member,
                                    data.split(":", 1)[1])
            return
        if data == "orders" or data.startswith("orders:"):
            page = 0
            if ":" in data:
                tail = data.split(":", 1)[1]
                if tail.isdigit():
                    page = int(tail)
            await self._orders_view(chat_id, message_id, member, page=page)
            return
        if data.startswith("rq:"):
            if not in_group:
                await self._rq_callback(data, chat_id, message_id, callback_id, member)
            return
        if data in ("request_center", "request_uploader"):
            if data == "request_uploader":
                if not self._rq_staff(member):
                    await self._edit(chat_id, message_id, "你不是上片员。")
                    return
                await self._rq_list(chat_id, message_id, member, {'mode':'staff', 'status':'open', 'page':0})
            else:
                await self._rq_home(chat_id, message_id, member)
            return
        if data == "req_new":
            await self._request_start(chat_id, message_id, member)
            return
        if data == "my_requests":
            await self._my_requests(chat_id, message_id, member)
            return
        if data == "req_ok" or data.startswith(("req_claim:", "req_done:", "req_fail:")):
            if data != "req_ok":
                await self._answer_callback(callback_id, "旧版求片按钮已停用，请重新打开工作台。")
            await self._edit(chat_id, message_id, "旧版求片按钮已停用，请重新打开求片中心。", [[{"text":"求片中心", "callback_data":"request_center"}]])
            return
        if data == "expiry":
            if member.get("activity_managed") and getattr(self._members, "_levels", None) is not None:
                await self._activity_action(
                    chat_id, int(message_id), member, "status",
                    actor=tg_user_id, in_group=in_group, callback=True)
                return
            expires = member.get("expires_at_effective", member.get("expires_at"))
            when = time.strftime("%Y-%m-%d", time.localtime(expires)) if expires else "永久有效"
            tail = "" if (member.get("activity_exempt") or not expires) else "\n\n<i>需要续期请联系管理员。</i>"
            await self._edit(
                chat_id, message_id,
                f"⏳ <b>有效期</b>\n\n到期时间：{when}\n状态：{_fmt_expiry(expires)}{tail}",
                self.member_menu())
            return
        if data == "devices":
            await self._edit(chat_id, message_id, *(await self._devices_view(member)))
            return
        if data.startswith("dev_ask:"):
            await self._device_ask(chat_id, message_id, member, data.split(":", 1)[1])
            return
        if data.startswith("dev_kick:"):
            await self._device_kick(chat_id, message_id, member, data.split(":", 1)[1])
            return
        if data == "usage":
            await self._edit(chat_id, message_id, self._usage_text(member), [
                [{"text": "🎞 最近观看", "callback_data": "watch_recent"},
                 {"text": "🔄 更新数据", "callback_data": "usage"}], *BACK_HOME])
            return
        if data == "watch_recent":
            rows = self._stats.recent_watches(str(member['emby_user_id'])) if self._stats and hasattr(self._stats, 'recent_watches') else []
            lines = ["🎞 <b>最近观看</b>\n"]
            lines += [f"{escape(str(r.get('series_name') or r.get('item_name') or '未命名'))} · {duration(r['seconds'])}" for r in rows]
            await self._edit(chat_id, message_id, '\n'.join(lines) if rows else "暂无观看记录。", [[{"text": "◀ 返回权益与观看", "callback_data": "usage"}]])
            return
        if data == "invite_confirm":
            await self._invite_confirm_view(chat_id, message_id, member)
            return
        if data in ("invites", "invite_new"):
            await self._invites_view(chat_id, message_id, member, mint=data == "invite_new")
            return
        if data == "invitees" or data.startswith("invitees:"):
            tail = data.split(":", 1)[1] if ":" in data else "0"
            await self._invitees_view(chat_id, message_id, member, int(tail) if tail.isdigit() else 0)
            return
        if data == "resetpw" or data.startswith("resetpw_ok:"):
            await self._password_reset(chat_id, message_id, member, data)
            return

    # -- polling loop ---------------------------------------------------------

    def _chat_key(self, update: dict[str, Any]) -> str:
        if "message" in update:
            chat = ((update.get("message") or {}).get("chat") or {})
            return str(chat.get("id") or "")
        callback = update.get("callback_query") or {}
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        return str(chat.get("id") or callback.get("id") or "")

    def _lock_for(self, chat_key: str) -> asyncio.Lock:
        lock = self._chat_locks.get(chat_key)
        if lock is None:
            lock = asyncio.Lock()
            self._chat_locks[chat_key] = lock
        return lock

    def _command_sync_lock_for(self, chat_key: str) -> asyncio.Lock:
        lock = self._command_sync_locks.get(chat_key)
        if lock is None:
            lock = asyncio.Lock()
            self._command_sync_locks[chat_key] = lock
        return lock

    async def _dispatch_update(self, update: dict[str, Any], source_bot_id: str | None = None) -> None:
        try:
            telegram_private.observe(self._db, telegram_private.identity(self) if source_bot_id is None else source_bot_id, update)
            # Membership events must invalidate earlier leaves immediately,
            # not wait behind a slow chat callback or a scan's account lock.
            if await self.membership.handle_update(update):
                return
            sync_args: tuple[Any, str, str, bool] | None = None
            defer_game_sync = False
            async with self._lock_for(self._chat_key(update)):
                if "message" in update:
                    await self._handle_message(update["message"])
                elif "callback_query" in update:
                    await self._handle_callback(update["callback_query"])
                message = update.get("message") or (update.get("callback_query") or {}).get("message") or {}
                sender = (update.get("callback_query") or message).get("from") or {}
                chat = message.get("chat") or {}
                if chat.get("id") and sender.get("id"):
                    group = not self._private_chat(message)
                    if group and not self._group_chat_allowed(chat):
                        return
                    sync_args = (chat['id'], str(sender.get('id') or ''), str(sender.get('language_code') or ''), group)
                    callback_data = str((update.get('callback_query') or {}).get('data') or '')
                    words = str(message.get('text') or '').strip().split()
                    verb = words[0].lower().split('@', 1)[0] if words else ''
                    defer_game_sync = callback_data.startswith(('nn:', 'nnh:', 'pk:', *PACKET_CALLBACKS)) or verb in (
                        '/牛牛', '/niuniu', '/牛牛帮助', '/pk', '/pkrank', '/pk榜', '/pkme', '/pk战绩', '/红包', '/redpacket', '/packet'
                    )
                    if defer_game_sync:
                        defer_ui(self, ('commands', str(chat['id'])+':'+sync_args[1]), lambda: sync_game_commands(self, *sync_args))
            if sync_args is not None and not defer_game_sync:
                async with self._command_sync_lock_for(str(sync_args[0])):
                    await self._sync_chat_commands(*sync_args[:3], group=sync_args[3])
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - one bad update must not stop the bot
            self._last_error = f"处理更新失败: {type(exc).__name__}"

    def _spawn_update(self, update: dict[str, Any], source_bot_id: str | None = None) -> None:
        task = asyncio.create_task(self._dispatch_update(update, source_bot_id))
        self._in_flight.add(task)
        task.add_done_callback(self._in_flight.discard)

    async def _poll_once(self) -> None:
        source_bot_id = telegram_private.identity(self)  # preserve update provenance across a Bot switch
        result = await self._call(
            "getUpdates",
            {"offset": self._offset, "timeout": POLL_TIMEOUT,
             "allowed_updates": ["message", "callback_query", "chat_member", "my_chat_member"]},
            timeout=HTTP_TIMEOUT)
        self._last_poll_at = time.time()
        if not isinstance(result, list):
            raise RuntimeError("Telegram polling unavailable")  # noqa: TRY004 - failed transport, not a caller type error
        for update in result:
            self._offset = max(self._offset, int(update.get("update_id", 0)) + 1)
            self._spawn_update(update, source_bot_id)

    async def run(self) -> None:
        """Poll while enabled; idle cheaply while not.

        Disabling the bot in the panel must not require a restart, so the loop
        stays alive and simply stops reaching out.
        """
        self._started_at = time.time()
        backoff = 1.0
        while True:
            if not self.enabled:
                await self._close_http()
                await asyncio.sleep(5)
                continue
            try:
                await self._ensure_identity()
                await self.flush_request_notifications(limit=20)
                await self._poll_once()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._last_error = f"轮询失败: {type(exc).__name__}"
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(self.run())
        if self._db is not None and self._points is not None:
            packet_task = asyncio.create_task(self._packet_worker())
            self._in_flight.add(packet_task)
            packet_task.add_done_callback(self._in_flight.discard)
            play_task = asyncio.create_task(self._play_worker())
            self._in_flight.add(play_task)
            play_task.add_done_callback(self._in_flight.discard)
        if self._gift_receipts and self.enabled:
            receipt_task = asyncio.create_task(self._gift_receipts.run())
            self._in_flight.add(receipt_task)
            receipt_task.add_done_callback(self._in_flight.discard)
        if self._db is not None and self.enabled and hasattr(self._members, '_db'):
            invite_task = asyncio.create_task(self._invite_case_worker())
            self._in_flight.add(invite_task)
            invite_task.add_done_callback(self._in_flight.discard)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        pending = list(self._in_flight)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._in_flight.clear()
        self._chat_locks.clear()
        self._command_sync_locks.clear()
        if getattr(self, '_game_ui', None):
            self._game_ui['pending'].clear()
            self._game_ui['menu_locks'].clear()
        await self._close_http()

    # -- outbound notifications ----------------------------------------------

    async def post_job_progress(self, job: str, text: str) -> bool:
        """One group message per job, edited from start → running → result.

        Uses raw send/edit so a progress card never steals the personal panel.
        """
        chats = self._group_allowlist()
        if not chats or not self.enabled or not text:
            return False
        chat_id = chats[0]
        key = str(job or "").strip() or "job"
        previous = self._job_progress.get(key)
        payload = {
            "chat_id": chat_id, "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if previous:
            edited = await self._call("editMessageText", {
                **payload, "chat_id": previous[0], "message_id": previous[1],
            })
            error = str(_CALL_ERROR.get() or self._last_error or "").lower()
            if edited is not None or "not modified" in error:
                return True
        result = await self._call("sendMessage", payload)
        if isinstance(result, dict) and result.get("message_id"):
            self._job_progress[key] = (str(chat_id), int(result["message_id"]))
            return True
        return False

    async def notify_member(self, member: dict[str, Any], text: str) -> bool:
        chat_id = member.get("tg_user_id")
        if not chat_id or not self.enabled:
            return False
        return await self.send(chat_id, text)

    async def notify_member_photo(self, member: dict[str, Any], photo: bytes,
                                  caption: str = "") -> bool:
        chat_id = member.get("tg_user_id")
        if not chat_id or not self.enabled or not photo:
            return False
        result = await self._call_multipart(
            "sendPhoto",
            {"chat_id": str(chat_id), "caption": (caption or "")[:1024],
             "parse_mode": "HTML"},
            {"photo": ("viewing-report.jpg", photo, "image/jpeg")})
        return bool(isinstance(result, dict) and result.get("message_id")) or result is not None

    async def notify_expiring(self, members: list[dict[str, Any]]) -> int:
        sent = 0
        for member in members:
            if not member.get("tg_user_id") or member.get("activity_managed") or member.get("activity_exempt"):
                continue
            ok = await self.notify_member(
                member,
                "⏳ <b>有效期提醒</b>\n\n"
                f"账号 <b>{escape(str(member.get('username') or '-'))}</b> "
                f"{_member_expiry_label(member)}。\n"
                "需要续期请联系管理员。")
            sent += 1 if ok else 0
        return sent

    async def _open_ranking_card(self, chat_id: Any, message_id: int, days: int,
                                 *, heat: bool = False, today: bool = False) -> None:
        """Interactive buttons use the same poster and period as scheduled charts."""
        opts = {'today': True} if today else {}
        sent = await (self.broadcast_rankings(chat_id, days, **opts) if heat
                      else self.broadcast_watch_rank(chat_id, days, **opts))
        if sent:
            latest = self._panel.get(self._pkey(chat_id))
            if latest and int(latest) != int(message_id):
                self._retired_panels[(str(chat_id), int(message_id))] = time.time() + PENDING_TTL
                await self._retire_menu(chat_id, int(message_id))
            return
        body = self._rankings_text(days, **opts) if heat else self._watch_rank_pages(days, **opts)[0]
        kb = (self._watch_rankings_keyboard(168 if days >= 7 else 24, heat=True)
              if heat else self._watch_rank_keyboard(1, 1, days, today=today))
        await self._edit(chat_id, message_id, body, kb)

    async def broadcast_rankings(self, chat_id: str, days: int = 1, *,
                                 today: bool = False, board: dict | None = None) -> bool:
        """Scheduled heat bulletin with poster when covers can be drawn."""
        if not chat_id or not self.enabled:
            return False
        options = {'today': True, 'board': board or self._today_board()} if today else {}
        caption = self._rankings_text(days, **options)
        photo = await self._rankings_poster(days, **options)
        parts = self._split_bulletin(caption)
        keyboard = self._watch_rankings_keyboard(168 if days >= 7 else 24, heat=True) if _SESSION.get() is not None else None
        if photo:
            payload = {"chat_id": str(chat_id), "caption": parts[0], "parse_mode": "HTML"}
            if keyboard:
                payload['reply_markup'] = {'inline_keyboard': keyboard}
            if _THREAD.get() and self._in_bound_chat(chat_id):
                payload['message_thread_id'] = _THREAD.get()
            result = await self._call_multipart(
                "sendPhoto", payload,
                {"photo": ("ranks.jpg", photo, "image/jpeg")})
            if result is not None:
                if isinstance(result, dict) and result.get('message_id') and _SESSION.get() is not None:
                    self._photo_panels.add((str(chat_id), int(result['message_id'])))
                    self._touch_panel(chat_id, result['message_id'])
                    self._remember_menu(chat_id, result['message_id'], keyboard)
                rest_ok = True
                for extra in parts[1:]:
                    rest_ok = await self.send(chat_id, extra) and rest_ok
                return rest_ok
        sent = True
        for index, part in enumerate(parts):
            sent = await self.send(chat_id, part, keyboard if index == len(parts) - 1 else None) and sent
        return sent

    async def _present_watch_rank(self, chat_id: Any, hours: int = 24) -> bool:
        """Commands share the scheduled calendar board, poster and pager."""
        return await self.broadcast_watch_rank(chat_id, 7 if hours >= 168 else 1)

    async def broadcast_watch_rank(self, chat_id: str, days: int = 1, *,
                                   today: bool = False, board: dict | None = None) -> bool:
        """Scheduled watch-time board: podium photo plus a numbered pager."""
        if not chat_id or not self.enabled:
            return False
        board = (board or self._today_board()) if today else None
        options = {'today': True, 'board': board} if today else {}
        await self._fill_watch_profiles(days, 1, **options)
        pages = self._watch_rank_pages(days, **options)
        keyboard = self._watch_rank_keyboard(1, len(pages), days, today=today)
        photo = await self._watch_rank_poster(days, **options)
        if photo:
            payload = {"chat_id": str(chat_id), "caption": pages[0],
                       "parse_mode": "HTML",
                       "reply_markup": {"inline_keyboard": keyboard}}
            if _THREAD.get() and self._in_bound_chat(chat_id):
                payload['message_thread_id'] = _THREAD.get()
            result = await self._call_multipart(
                "sendPhoto", payload,
                {"photo": ("watch-rank.jpg", photo, "image/jpeg")})
            if isinstance(result, dict) and result.get("message_id"):
                self._photo_panels.add((str(chat_id), int(result["message_id"])))
                if today:
                    self._remember_today_board(chat_id, result['message_id'], board)
                if _SESSION.get() is not None:
                    self._touch_panel(chat_id, result['message_id'])
                    self._remember_menu(chat_id, result['message_id'], keyboard)
                return True
            if result is not None:
                return True
        if today:
            # Self-answering pagers deliberately do not become ordinary menus.
            # Keep the actual message id rather than looking up an unrelated panel.
            mid = await self.send_message(chat_id, pages[0], keyboard)
            if mid:
                self._remember_today_board(chat_id, mid, board)
                if _SESSION.get() is not None:
                    self._touch_panel(chat_id, mid)
            return bool(mid)
        return await self.send(chat_id, pages[0], keyboard)

    @staticmethod
    def _image_bytes(content: bytes, content_type: str = "") -> bytes | None:
        if not content:
            return None
        if content[:2] == b"\xff\xd8" or content[:8] == b"\x89PNG\r\n\x1a\n" or content[:6] in (b"GIF87a", b"GIF89a"):
            return content
        if str(content_type or "").lower().startswith("image/"):
            return content
        return None

    async def _tg_profile(self, tg_user_id: str) -> dict[str, str]:
        if not str(tg_user_id).isdigit():
            return {}
        user: dict[str, Any] = {}
        chat = await self._call("getChat", {"chat_id": int(tg_user_id)}, timeout=8)
        if isinstance(chat, dict) and (chat.get("first_name") or chat.get("username")):
            user = chat
        if not user:
            for chat_id in [*self._group_allowlist(),
                            str(self._cfg().get("require_group") or "").strip()]:
                if not chat_id:
                    continue
                member = await self._call(
                    "getChatMember",
                    {"chat_id": chat_id, "user_id": int(tg_user_id)}, timeout=8)
                found = (member or {}).get("user") if isinstance(member, dict) else None
                if isinstance(found, dict) and (found.get("first_name") or found.get("username")):
                    user = found
                    break
        first = str(user.get("first_name") or "").strip()
        last = str(user.get("last_name") or "").strip()
        handle = str(user.get("username") or "").strip().lstrip("@")
        display = " ".join(part for part in (first, last) if part)
        return {"display_name": display, "username": handle}

    def _store_tg_profile(self, tg_id: str, profile: dict[str, str]) -> None:
        if len(self._tg_profiles) >= 5000 and tg_id not in self._tg_profiles:
            oldest = next(iter(self._tg_profiles))
            self._tg_profiles.pop(oldest, None)
            self._tg_profile_until.pop(oldest, None)
        self._tg_profiles[tg_id] = profile
        self._tg_profile_until[tg_id] = time.time() + 6 * 3600
        if self._db is not None:
            self._db.execute(
                'UPDATE members SET tg_username=?,tg_display_name=? WHERE tg_user_id=? '
                'AND (tg_username<>? OR tg_display_name<>?)',
                (profile['username'], profile['display_name'], tg_id,
                 profile['username'], profile['display_name']))

    def _remember_tg_user(self, user: dict[str, Any]) -> None:
        """Only Telegram-supplied user fields, never infer a handle from login."""
        tg_id = str(user.get('id') or '')
        if user.get('is_bot') or not tg_id.isascii() or not tg_id.isdigit():
            return
        if not user.get('first_name'):
            return  # an id-only/partial object is not evidence of a removed name
        profile = {
            'display_name': ' '.join(str(user.get(k) or '').strip()
                                     for k in ('first_name', 'last_name')).strip(),
            'username': str(user.get('username') or '').strip().lstrip('@'),
        }
        self._store_tg_profile(tg_id, profile)

    async def _remember_watch_profiles(self, rows: list[dict[str, Any]]) -> None:
        seen: set[str] = set()
        for row in rows:
            tg_id = str(row.get('tg_user_id') or '')
            if not tg_id or tg_id in seen or self._tg_profile_until.get(tg_id, 0) > time.time():
                continue
            seen.add(tg_id)
            # A failed lookup gets a short negative TTL, without erasing known
            # database names or preventing later normal interactions updating them.
            self._tg_profile_until[tg_id] = time.time() + 300
            with contextlib.suppress(Exception):
                profile = await self._tg_profile(tg_id)
                if profile.get('display_name') or profile.get('username'):
                    self._store_tg_profile(tg_id, profile)

    async def _fill_rank_profiles(self, hours: int) -> None:
        rows: list[dict[str, Any]] = []
        if self._stats is not None:
            with contextlib.suppress(Exception):
                rows = self._stats.top_watchers(hours=self._rank_hours(hours), limit=10)
        await self._remember_watch_profiles(rows)

    async def _fill_watch_profiles(self, days: int, page: int, page_size: int = 10, *,
                                   today: bool = False, board: dict | None = None) -> None:
        rows: list[dict[str, Any]] = []
        if today:
            rows = (board or self._today_board())['users']
        elif self._stats is not None:
            with contextlib.suppress(Exception):
                rows = self._stats.top_users(days=days, limit=5000, calendar=True)
        size = max(1, int(page_size or 10))
        start = max(0, (max(1, int(page or 1)) - 1) * size)
        needed = rows[:10] if page <= 1 else []
        needed.extend(rows[start:start + size])
        await self._remember_watch_profiles(needed)

    async def _tg_avatar_bytes(self, tg_user_id: str) -> bytes | None:
        if not str(tg_user_id).isdigit():
            return None
        photos = await self._call(
            "getUserProfilePhotos",
            {"user_id": int(tg_user_id), "limit": 1}, timeout=10)
        sizes = ((photos or {}).get("photos") or [None])[0] if isinstance(photos, dict) else None
        file_id = str((sizes[-1] or {}).get("file_id") or "") if sizes else ""
        if not file_id:
            chat = await self._call("getChat", {"chat_id": int(tg_user_id)}, timeout=10)
            file_id = str(((chat or {}).get("photo") or {}).get("big_file_id") or "") if isinstance(chat, dict) else ""
        if not file_id:
            return None
        info = await self._call("getFile", {"file_id": file_id}, timeout=10)
        path = str((info or {}).get("file_path") or "") if isinstance(info, dict) else ""
        if not path:
            return None
        token = self._token()
        client = await self._client()
        if not token or client is None:
            return None
        try:
            r = await client.get(f"{API_ROOT}/file/bot{token}/{path}", timeout=15)
        except Exception:  # noqa: BLE001 - avatar is optional
            return None
        if r.status_code != 200:
            return None
        return self._image_bytes(r.content or b"", str(r.headers.get("content-type") or ""))

    async def _watch_rank_poster(self, days: int, *, today: bool = False,
                                 board: dict | None = None) -> bytes | None:
        days = max(1, int(days or 1))
        board = (board or self._today_board()) if today else None
        moment = board['now'] if today else time.time()
        rows: list[dict[str, Any]] = []
        if today:
            if board.get('unavailable'):
                return None
            rows = [dict(r) for r in board['users'][:10]]
        elif self._stats is not None:
            try:
                rows = self._stats.top_users(days=days, limit=10, calendar=True, now=moment)
            except Exception:  # noqa: BLE001 - unavailable is not an empty chart
                return None
        else:
            return None
        for row in rows:
            uid = str(row.get("user_id") or row.get("emby_user_id") or "")
            if uid and self._members is not None:
                m = self._members.get(uid)
                if m:
                    if m.get("activity_level"):
                        row["activity_level"] = m["activity_level"]
                    if m.get("group_id") and not row.get("group_id"):
                        row["group_id"] = m["group_id"]
            profile = self._tg_profiles.get(str(row.get("tg_user_id") or ""))
            if not profile:
                continue
            row["tg_username"] = profile.get("username", "")
            if profile.get("display_name"):
                row["tg_display_name"] = profile["display_name"]
        from app.modules.rank_poster import fetch_rank_images, render_watch_poster
        avatars, art = await asyncio.gather(
            fetch_rank_images(self._tg_avatar_bytes,
                              [{'item_id': row.get('tg_user_id')} for row in rows], limit=10),
            self._ranking_art(days, now=moment, **({'board': (board['movies'], board['shows'])} if today else {})))
        covers, backdrops = art
        try:
            return await asyncio.to_thread(render_watch_poster,
                rows, weekly=days >= 3, avatars=avatars, covers=covers,
                backdrops=backdrops, days=days, when=board['stamp'] if today else ranking_stamp(days, now=moment),
                **({'today': True} if today else {}))
        except Exception:  # noqa: BLE001 - fall back to text
            return None

    async def _ranking_covers(self, days: int) -> dict[str, bytes]:
        return (await self._ranking_art(days))[0]

    async def _ranking_art(self, days: int, board: Any = None, *, now: float | None = None) -> tuple[dict[str, bytes], dict[str, bytes]]:
        from app.modules.rank_poster import fetch_rank_images
        if board is None:
            if self._stats is None:
                return {}, {}
            try:
                board = self._stats.top_titles_split(days=days, limit=10, calendar=True, now=now)
            except Exception:  # noqa: BLE001 - art is optional
                return {}, {}
        movies, shows = board
        covers, backdrops = await asyncio.gather(
            fetch_rank_images(getattr(self._emby, 'item_primary_image', None), [*movies, *shows]),
            fetch_rank_images(getattr(self._emby, 'item_backdrop_image', None), movies[:1] + shows[:1], limit=2))
        return covers, backdrops

    async def _rankings_poster(self, days: int, *, today: bool = False,
                               board: dict | None = None) -> bytes | None:
        if self._stats is None:
            return None
        days = max(1, int(days or 1))
        board = (board or self._today_board()) if today else None
        moment = board['now'] if today else time.time()
        try:
            comparison = getattr(self._stats, 'title_rankings', None)
            if today:
                if board.get('unavailable'):
                    return None
                movies, shows = board['movies'], board['shows']
            elif callable(comparison):
                movies, shows = comparison(days=days, limit=10, now=moment)
            else:
                movies, shows = self._stats.top_titles_split(days=days, limit=10, calendar=True, now=moment)
        except Exception:  # noqa: BLE001 - poster is optional
            return None
        covers, backdrops = await self._ranking_art(days, (movies, shows))
        from app.modules.rank_poster import render_rank_poster
        try:
            return await asyncio.to_thread(render_rank_poster,
                movies, shows, weekly=days >= 3,
                covers=covers, backdrops=backdrops, days=days,
                when=board['stamp'] if today else ranking_stamp(days, now=moment),
                **({'today': True} if today else {}))
        except Exception:  # noqa: BLE001 - fall back to text bulletin
            return None

    async def audit_group_membership(self) -> dict[str, Any]:
        """Which linked members have left the required group.

        Reported, never enforced: someone who left a chat has not necessarily
        stopped paying, and silently suspending them would be the panel making
        a call that belongs to a person.
        """
        chat = str(self._cfg().get("require_group") or "").strip()
        if not chat or not self.enabled:
            return {"checked": 0, "left": [], "unavailable": True}
        left: list[dict[str, Any]] = []
        checked = 0
        unknown = 0
        # linked_telegram(), not list(): the latter caps at 500 rows, so a
        # larger install would silently skip everyone past the cap and still
        # report "all present". An audit that under-reports is worse than none,
        # because it is believed.
        for member in self._members.linked_telegram():
            tg_id = member.get("tg_user_id")
            if not tg_id:
                continue
            checked += 1
            allowed, status = await self.in_required_group(str(tg_id))
            if status == "group-check-unavailable":
                unknown += 1
            if not allowed:
                left.append({
                    "emby_user_id": member.get("emby_user_id"),
                    "username": member.get("username"),
                    "tg_user_id": tg_id,
                    "status": status,
                })
        return {"checked": checked, "left": left, "unavailable": bool(unknown), "unknown": unknown}
