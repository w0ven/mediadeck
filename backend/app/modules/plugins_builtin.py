"""The task plugins that ship with the panel.

These five were previously three different things: a hard-coded background loop
in ``main.py`` (expiry reminders, ranking posts), a button on a page
(group audit), and a feature request written down but never built (inactive
cleanup, viewing reports). Expressing all of them as plugins means one place to
switch a job on, one place to configure it, one place to see whether its last
run worked, and one scheduler that cannot fire the same job twice.

Two rules the whole file obeys:

**Nothing here deletes an account.** The strongest action available is
suspension, which is reversible from the member page. Deleting a member is not
just losing a row -- it takes their watch history and, in a household, other
people's access with it. That decision belongs to a person looking at the
account, not to a timer.

**Every run reports what it did in numbers the operator can check.** A summary
of ``{"已通知": 0}`` and a summary of ``{"错误": "..."}`` say very different
things, and a job that silently does nothing is the failure mode that takes
weeks to notice.
"""
from __future__ import annotations

import asyncio
import contextlib
import html
import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.modules import report_delivery, viewing
from app.modules.blackwhite import BlackwhitePlugin
from app.modules.checkin_cleanup import CheckinCleanupPlugin
from app.modules.command_cleanup import GroupCommandCleanupPlugin
from app.modules.dice import DicePlugin
from app.modules.game_center_config import GameCenterPlugin
from app.modules.groups import WHITELIST_GROUP_ID
from app.modules.intake_plugin import IntakePipelinePlugin
from app.modules.level_lifecycle import LevelLifecyclePlugin
from app.modules.niuniu import NiuniuPlugin
from app.modules.pk import PkPlugin
from app.modules.plugins import Field, Plugin, PluginRegistry, Spec
from app.modules.plugins_points import POINTS_PLUGINS
from app.modules.points_ranking import PointsRankingPlugin
from app.modules.poker import PokerPlugin
from app.modules.scratch9 import Scratch9Plugin
from app.modules.service_controls import quiet_target
from app.modules.watch_rewards_plugin import WatchRewardsPlugin

# How long a "we told you" note is kept before it is considered stale. Without
# this the state document grows one entry per member forever, and a member who
# was warned a year ago would be suspended the day they lapse again rather than
# being warned first.
NOTICE_TTL = 45 * 86400


@dataclass
class PluginContext:
    """What a plugin is allowed to reach.

    Passed in rather than imported: a plugin that reaches for ``app.state``
    directly cannot be tested without booting the whole application, and every
    test here would become an integration test.
    """

    members: Any = None
    emby: Any = None
    telegram: Any = None
    stats: Any = None
    db: Any = None
    settings: Any = None
    store: Any = None
    points: Any = None
    activity: Any = None
    levels: Any = None
    shop: Any = None
    # Node dispatcher, so a member can be shown where they will be served
    # from and how busy it is.
    scheduler: Any = None
    # Media requests, for the digest card that nudges uploaders.
    requests: Any = None
    tmdb: Any = None
    # -- intake pipeline observability ---------------------------------------
    # Injected wholesale rather than reached for: the collector's filesystem
    # reader and media-server client are the two seams the tests replace, and
    # a plugin that imported either directly could only be tested by booting
    # the whole application against a real host.
    intake_store: Any = None
    intake_paths: Any = None
    intake_fs: Any = None
    intake_emby: Any = None
    intake_downloaders: Any = None
    # Set by register_builtin. A points plugin needs its own live config at
    # the moment a member taps a button, which is not the config that was
    # passed to the last scheduled run.
    registry: Any = None
    # Fallback used when no settings store is available (tests, mock runs).
    _memory: dict[str, dict[str, Any]] = field(default_factory=dict)

    # -- per-plugin state ----------------------------------------------------
    # Distinct from config: config is what the operator typed, state is what
    # the plugin remembers between runs (who has already been warned). Keeping
    # them in separate store sections means a config save cannot wipe the
    # memory of a pending grace period and re-start everyone's clock.

    def state(self, plugin_id: str) -> dict[str, Any]:
        if self.store is None:
            return dict(self._memory.get(plugin_id) or {})
        section = self.store.section("plugin_state") or {}
        return dict(section.get(plugin_id) or {})

    def set_state(self, plugin_id: str, value: dict[str, Any]) -> None:
        if self.store is None:
            self._memory[plugin_id] = dict(value)
            return
        section = dict(self.store.section("plugin_state") or {})
        section[plugin_id] = value
        self.store.set_section("plugin_state", section)


def _prune_notices(notices: dict[str, Any], now: float,
                   ttl: float = NOTICE_TTL) -> dict[str, Any]:
    return {k: v for k, v in notices.items()
            if isinstance(v, (int, float)) and 0 <= now - float(v) < ttl}


def _delivery_state(plugin: Plugin, config: dict[str, Any]) -> dict[str, Any]:
    """Checkpoint only an unfinished daily batch in the existing plugin state.

    Successful manual runs may be tried again. Failed/cancelled runs resume
    without re-sending to recipients whose delivery was already acknowledged.
    """
    key = time.strftime("%Y-%m-%d") + json.dumps(config, sort_keys=True)
    state = plugin.ctx.state(plugin.spec.id)
    return state if state.get("batch") == key else {"batch": key, "sent": []}


def _telegram_ready(ctx: PluginContext) -> bool:
    bot = ctx.telegram
    return bool(bot) and bool(getattr(bot, "enabled", False))


async def _progress(ctx: PluginContext, job: str, text: str) -> None:
    """Start / running / result in the interaction group, edited in place."""
    bot = ctx.telegram
    if not _telegram_ready(ctx):
        return
    post = getattr(bot, "post_job_progress", None)
    if not callable(post):
        return
    with contextlib.suppress(Exception):
        await post(job, text)


# ---------------------------------------------------------------------------
# 1. Group audit
# ---------------------------------------------------------------------------
class GroupAuditPlugin(Plugin):
    """Who is still in the group they were required to join.

    The escalation is deliberately gradual. Leaving a chat is not the same as
    stopping paying -- people leave groups by accident, or because the group
    got noisy -- so the default is to report and let a person look. Suspending
    is available, but only after the member has been told and given time to
    come back.
    """

    spec = Spec(
        id="group_audit",
        name="群组核查",
        description="旧的单群 require_group 核查，已被「群组与频道」成员检测替代，不再出现在任务中心。",
        category="task",
        icon="⚑",
        interval=3600,
        hidden=True,
        fields=[
            Field("action", "发现退群后", kind="select", default="report",
                  options=[("report", "仅报告"), ("notify", "通知本人"),
                           ("suspend", "通知并停用")],
                  help="停用可在用户管理里随时恢复；本插件永远不会删号"),
            Field("grace_days", "宽限天数", kind="int", default=3, min=0, max=30,
                  help="通知后仍未回群，超过这个天数才停用；0 表示通知当次即停用"),
        ],
    )

    async def run(self, config: dict[str, Any]) -> dict[str, Any]:
        bot = self.ctx.telegram
        if not _telegram_ready(self.ctx):
            return {"ok": False, "错误": "机器人未启用，无法查询群成员"}
        report = await bot.audit_group_membership()
        if report.get("unavailable"):
            return {"ok": False, "错误": "未配置要求群组"}

        left = list(report.get("left") or [])
        action = str(config.get("action") or "report")
        grace = max(0, int(config.get("grace_days") or 0))
        now = time.time()
        notices = _prune_notices(self.ctx.state(self.spec.id), now)

        notified = suspended = errors = 0
        still_out: set[str] = set()
        for member in left:
            uid = str(member.get("emby_user_id") or "")
            if not uid:
                continue
            still_out.add(uid)
            if action == "report":
                continue

            first_seen = float(notices.get(uid) or 0)
            if not first_seen:
                # First time out: tell them, start the clock. Suspending on the
                # first observation would punish a reconnect.
                delivered = False
                with contextlib.suppress(Exception):
                    delivered = await bot.notify_member(member, self._notice_text(grace))
                if not delivered:
                    errors += 1
                    continue
                notices[uid] = first_seen = now
                notified += 1
                # Persist each delivered notice before the next await so a
                # cancellation cannot erase the grace period already started.
                self.ctx.set_state(self.spec.id, notices)
                if grace > 0:
                    continue

            if action == "suspend" and now - first_seen >= grace * 86400:
                try:
                    self.ctx.members.set_status(
                        uid, "suspended", actor="plugin:group_audit")
                    suspended += 1
                    notices.pop(uid, None)
                except Exception:  # noqa: BLE001 - keep the notice for retry
                    errors += 1

        # Someone who came back stops being on the clock, so returning and
        # leaving again gets the full grace period rather than instant
        # suspension from a stale note.
        for uid in list(notices):
            if uid not in still_out:
                notices.pop(uid, None)
        self.ctx.set_state(self.spec.id, notices)

        return {
            "ok": errors == 0,
            "失败": errors,
            "检查人数": int(report.get("checked") or 0),
            "已退群": len(left),
            "已通知": notified,
            "已停用": suspended,
            "等待宽限期": len(notices),
        }

    @staticmethod
    def _notice_text(grace_days: int) -> str:
        tail = ("请尽快回到群组，否则账号可能被暂停。" if grace_days <= 0
                else f"请在 {grace_days} 天内回到群组，否则账号可能被暂停。")
        return "⚑ <b>群组核查</b>\n\n你已离开要求加入的 TG 群组。\n" + tail


# ---------------------------------------------------------------------------
# 2. Inactive cleanup
# ---------------------------------------------------------------------------
class InactiveCleanupPlugin(Plugin):
    """Members who have not watched anything for a long time.

    Named "cleanup" but it does not delete: deletion cascades in ways a timer
    cannot judge. A shared household account that looks idle may be one person
    on holiday, and removing it takes the whole household's history with it.
    Account removal stays a manual action on the member page. This plugin
    suspends matching accounts immediately. Whitelist members are exempt.
    Progress is edited in the interaction group, not messaged to the member.
    """

    spec = Spec(
        id="inactive_cleanup",
        name="活跃清理",
        description="找出长时间没有观看的成员并直接停用，不提前通知。"
                    "白名单豁免活跃要求。本插件不会删号。",
        category="task",
        icon="🧹",
        hour=10,
        fields=[
            Field("days", "不活跃天数", kind="int", default=7, min=1, max=365,
                  help="最近一次使用超过这个天数即视为不活跃并直接停用"),
            Field("hour", "执行时间", kind="int", default=10, min=0, max=23,
                  help="每天几点执行（0–23）"),
        ],
    )

    async def run(self, config: dict[str, Any]) -> dict[str, Any]:
        members = self.ctx.members
        if members is None:
            return {"ok": False, "错误": "成员服务不可用"}
        days = max(1, int(config.get("days") or 7))
        now = time.time()
        cutoff = now - days * 86400

        idle: list[dict[str, Any]] = []
        exempt = 0
        for member in members.list(limit=5000):
            if member.get("status") != "active":
                continue
            if member.get('activity_managed') or str(member.get("group_id") or "") == WHITELIST_GROUP_ID:
                exempt += 1
                continue
            last_seen = member.get("last_seen_at")
            # Never-seen members count as inactive from their creation date,
            # not as "seen just now": an account created and never used is
            # exactly the population this job exists to surface.
            reference = float(last_seen or member.get("created_at") or 0)
            if reference and reference <= cutoff:
                idle.append(member)

        await _progress(self.ctx, "inactive_cleanup",
                        f"🧹 <b>活跃清理</b>\n开始运行…\n不活跃 {len(idle)} 人，白名单豁免 {exempt} 人")
        suspended = errors = 0
        for index, member in enumerate(idle, 1):
            uid = str(member.get("emby_user_id") or "")
            if not uid:
                continue
            try:
                members.set_status(uid, "suspended",
                                   actor="plugin:inactive_cleanup")
                suspended += 1
            except Exception:  # noqa: BLE001 - keep going, report the miss
                errors += 1
            if index == 1 or index == len(idle) or index % 10 == 0:
                name = html.escape(str(member.get("username") or uid))
                await _progress(
                    self.ctx, "inactive_cleanup",
                    f"🧹 <b>活跃清理</b>\n运行中 {index}/{len(idle)} · {name}\n"
                    f"已停用 {suspended}")
        self.ctx.set_state(self.spec.id, {})
        await _progress(
            self.ctx, "inactive_cleanup",
            f"🧹 <b>活跃清理</b>\n已完成\n"
            f"不活跃 {len(idle)} · 已停用 {suspended} · 失败 {errors} · 白名单豁免 {exempt}")
        return {
            "ok": errors == 0,
            "失败": errors,
            "不活跃人数": len(idle),
            "已停用": suspended,
            "白名单豁免": exempt,
            "说明": "不会删号，未提前通知",
        }


# ---------------------------------------------------------------------------
# 3. Viewing report
# ---------------------------------------------------------------------------
class ViewingReportPlugin(Plugin):
    """A member's own numbers, sent to them.

    Not the leaderboard: this is private and per person. The ranking post says
    who watched the most; this says what *you* watched, which is the part a
    member actually cares about and the part that cannot be posted in a group.
    """

    spec = Spec(
        id="viewing_report",
        name="观影报告",
        description="给已关联 Telegram 的成员发送本人的周报或月报（只发给本人，不公开）。没有观看记录也会发总结图。手动运行在后台发送，避免页面超时。",
        category="task",
        icon="📊",
        hour=20,
        background=True,
        fields=[
            Field("period", "报告周期", kind="select", default="weekly",
                  options=[("weekly", "每周（周一发送）"), ("monthly", "每月（1 号发送）")]),
            Field("hour", "发送时间", kind="int", default=20, min=0, max=23,
                  help="当天几点发送（0–23）"),
        ],
    )

    def delivery_status(self) -> dict[str, Any]:
        return report_delivery.public_status(self.ctx.state(self.spec.id))

    def retry_due(self, now: float) -> bool:
        return report_delivery.is_due(self.ctx.state(self.spec.id), now)

    def due_today(self, config: dict[str, Any], now: float) -> bool:
        state = self.ctx.state(self.spec.id)
        today = time.strftime("%Y-%m-%d", time.localtime(now))
        if str(state.get("batch", ""))[:10] == today:
            return report_delivery.is_due(state, now)
        local = time.localtime(now)
        scheduled = (local.tm_mday == 1 if config.get("period") == "monthly"
                     else datetime.fromtimestamp(now, viewing.BEIJING).weekday() == 0)
        return scheduled or report_delivery.is_due(state, now)

    async def run(self, config: dict[str, Any]) -> dict[str, Any]:
        return await self._deliver(config)

    async def run_failed(self, config: dict[str, Any], batch: str) -> dict[str, Any]:
        return await self._deliver(config, retry_batch=batch)

    async def _deliver(self, config: dict[str, Any], *,
                       retry_batch: str | None = None) -> dict[str, Any]:
        if not _telegram_ready(self.ctx):
            return {"ok": False, "错误": "机器人未启用，无法发送报告"}
        if self.ctx.stats is None or self.ctx.members is None:
            return {"ok": False, "错误": "统计服务不可用"}
        now = time.time()
        today = time.strftime("%Y-%m-%d", time.localtime(now))
        delivery = self.ctx.state(self.spec.id)
        linked = {str(m["emby_user_id"]): m for m in self.ctx.members.linked_telegram()}
        if retry_batch is not None:
            if delivery.get("version") != 1 or delivery.get("batch") != retry_batch:
                return {"ok": False, "error": "批次已变化或为旧格式，请刷新后查看"}
        elif (str(delivery.get("batch", ""))[:10] != today
              and not report_delivery.is_due(delivery, now)):
            # Never reinterpret a legacy batch against today's membership.
            delivery = report_delivery.new_batch(list(linked.values()), config, now)
        if delivery.get("version") != 1:
            return {"ok": False, "结果": "旧批次保留，不自动补发", "已送达": len(delivery.get("sent") or [])}
        if retry_batch is None and now - delivery["created_at"] >= 86400:
            for row in delivery["recipients"].values():
                if row["state"] in {"pending", "retry", "sending"}:
                    row.update(state="unknown" if row["state"] == "sending" else "failed",
                               reason="自动重试窗口已结束，请核实后手动处理", next_at=0)
            self.ctx.set_state(self.spec.id, delivery)
            return report_delivery.summary(delivery)
        if now < delivery.get("pause_until", 0):
            return {"ok": False, "error": "Telegram 限流等待中，请稍后重试"}
        config = delivery["config"]  # changing the form must not invalidate receipts
        days = 30 if config.get("period") == "monthly" else 7
        label = "月报" if days == 30 else "周报"
        sent = empty = 0
        # Yield between recipients before the registry's 600s hard cutoff.
        # Pending rows retain their existing receipts and resume next tick;
        # never cancel an in-flight send merely because the batch is large.
        deadline = time.monotonic() + 480
        self.ctx.set_state(self.spec.id, delivery)
        eligible: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        for uid, row in delivery["recipients"].items():
            if row["state"] == "sending":
                row.update(state="unknown", reason="上次发送中断，结果不明；请核实后手动重试")
                self.ctx.set_state(self.spec.id, delivery)
                continue
            if row["state"] == "sent":
                continue
            if retry_batch is None:
                if row["state"] not in {"pending", "retry"} or now < row.get("next_at", 0):
                    continue
            elif row["state"] not in {"retry", "failed", "unknown"}:
                continue
            member = linked.get(uid)
            if not member or str(member.get("tg_user_id")) != row["tg_user_id"]:
                row.update(state="failed", reason="账号已移除或绑定已变化，未发送")
                self.ctx.set_state(self.spec.id, delivery)
                continue
            eligible.append((uid, row, member))

        report_detail = getattr(self.ctx.stats, "report_detail", None)
        get_member = getattr(self.ctx.members, "get", None)
        chunk_size = 6
        halted = False
        for offset in range(0, len(eligible), chunk_size):
            if halted or time.monotonic() >= deadline:
                break
            chunk = eligible[offset:offset + chunk_size]
            # Compute SQLite-backed stats sequentially on the event-loop thread
            # (preserving snapshot() non-reentrancy), then fetch Emby artwork &
            # render Pillow posters concurrently across the bounded chunk.
            staged: list[tuple[str, dict[str, Any], dict[str, Any], tuple[float, int, int | None, str, dict[str, Any]] | None]] = []
            for uid, row, member in chunk:
                if time.monotonic() >= deadline:
                    break
                try:
                    if days == 7 and callable(report_detail):
                        detail = report_detail(uid, now=delivery["created_at"]) or {}
                    else:
                        detail = self.ctx.stats.member_detail(uid, days=days) or {}
                    hours, plays, total_bytes = _summarise(detail)
                    caption = self._text(label, days, hours, plays, total_bytes, detail)
                    staged.append((uid, row, member, (hours, plays, total_bytes, caption, detail)))
                except Exception:  # noqa: BLE001 - recorded in order below before any Telegram call
                    staged.append((uid, row, member, None))

            if not staged:
                break
            posters = await asyncio.gather(
                *(
                    self._poster(m, label, days, meta[0], meta[1], meta[2], meta[4])
                    if meta is not None else asyncio.sleep(0, result=None)
                    for _, _, m, meta in staged
                ),
                return_exceptions=True,
            )

            for (uid, row, member, meta), poster_res in zip(staged, posters, strict=True):
                if time.monotonic() >= deadline:
                    break
                row["attempts"] += 1
                if meta is None or isinstance(poster_res, BaseException):
                    if isinstance(poster_res, asyncio.CancelledError):
                        raise poster_res
                    report_delivery.record_failure(row, {"state": "retry", "reason": "报告生成失败"}, time.time())
                    self.ctx.set_state(self.spec.id, delivery)
                    continue
                hours, plays, total_bytes, caption, _ = meta
                photo = poster_res
                current = get_member(uid) if callable(get_member) else linked.get(uid)
                if not current or str(current.get("tg_user_id")) != row["tg_user_id"]:
                    row.update(state="failed", reason="账号已移除或绑定已变化，未发送")
                    self.ctx.set_state(self.spec.id, delivery)
                    continue
                if plays <= 0:
                    empty += 1
                if time.monotonic() >= deadline:
                    row["attempts"] -= 1
                    self.ctx.set_state(self.spec.id, delivery)
                    halted = True
                    break
                row.update(state="sending", updated_at=int(time.time()))
                self.ctx.set_state(self.spec.id, delivery)  # crash-safe: uncertain != unsent
                ok = False
                token = report_delivery.CALL_DELIVERY.set(None)
                try:
                    notify_photo = getattr(self.ctx.telegram, "notify_member_photo", None)
                    if photo and callable(notify_photo):
                        ok = await notify_photo(member, photo, caption)
                    error = report_delivery.CALL_DELIVERY.get()
                    # Only a known content rejection may fall back immediately. A
                    # lost photo ACK must not cause a duplicate text notification.
                    if not ok and (not photo or not callable(notify_photo) or
                                   (error and error.get("content_error"))):
                        ok = await self.ctx.telegram.notify_member(member, caption)
                    error = report_delivery.CALL_DELIVERY.get() or report_delivery.failure()
                except Exception as exc:  # noqa: BLE001 - safe structured reason only
                    error = report_delivery.failure(exc=exc)
                finally:
                    report_delivery.CALL_DELIVERY.reset(token)
                if ok:
                    sent += 1
                    row.update(state="sent", reason="", next_at=0, updated_at=int(time.time()))
                else:
                    report_delivery.record_failure(row, error, time.time())
                    if error.get("retry_after"):
                        delivery["pause_until"] = int(time.time() + error["retry_after"])
                self.ctx.set_state(self.spec.id, delivery)
                if delivery.get("pause_until", 0) > time.time():
                    halted = True
                    break  # rate limit applies to this batch, not only one recipient
        result = report_delivery.summary(delivery)
        return {**result, "周期": label, "已发送": sent, "无记录仍发送": empty}

    @staticmethod
    def _text(label: str, days: int, hours: float, plays: int,
              total_bytes: int | None, detail: dict[str, Any]) -> str:
        stamp = (detail.get('viewing') or {}).get('label') or f'近 {days} 天'
        lines = [f"📊 <b>你的{label}</b>（{stamp}）\n",
                 f"观看 {hours:.1f} 小时 · 播放 {plays} 次"]
        watch = detail.get('watch') or {}
        if watch.get('recorded_seconds') is not None:
            lines.append(f"累计观看 {float(watch['recorded_seconds'])/3600:.1f} 小时")
        if (detail.get('viewing') or {}).get('incomplete'):
            lines.append('部分记录无法精确定位到本期，时长未补算。')
        titles = _top_titles(detail)
        if titles:
            lines.append("\n<b>看得最多</b>")
            lines.extend(f"{i}. {html.escape(str(item['title']))} · {item['plays']} 次"
                         for i, item in enumerate(titles, 1))
        else:
            lines.append("\n暂无影片明细。" if plays or hours else "\n这段时间还没有观看记录。")
        unknown = int((detail.get('viewing') or {}).get('unlocated_title_plays') or 0)
        if unknown:
            lines.append(f'其中 {unknown} 次未保留影片信息。')
        return "\n".join(lines)

    async def _poster(self, member: dict[str, Any], label: str, days: int,
                      hours: float, plays: int, total_bytes: int | None,
                      detail: dict[str, Any]) -> bytes | None:
        titles = _top_titles(detail, 5)
        from app.modules.rank_poster import fetch_rank_images, render_viewing_poster
        emby = getattr(self.ctx, 'emby', None)
        covers, backdrops = await asyncio.gather(
            fetch_rank_images(getattr(emby, 'item_primary_image', None), titles, limit=5),
            fetch_rank_images(getattr(emby, 'item_backdrop_image', None), titles[:2], limit=2))
        display = str(member.get("tg_display_name") or "").strip()
        handle = str(member.get("tg_username") or "").strip().lstrip("@")
        name = display or (f"@{handle}" if handle else str(member.get("username") or "会员"))
        try:
            return await asyncio.to_thread(render_viewing_poster,
                name=name, label=label, days=days, hours=hours, plays=plays,
                works=len(_top_titles(detail, 1000)), titles=titles, covers=covers, backdrops=backdrops,
                window_label=(detail.get('viewing') or {}).get('label', ''),
                whitelist=str(member.get("group_id") or "") == WHITELIST_GROUP_ID,
                level=member.get("activity_level"))
        except Exception:  # noqa: BLE001 - caption still goes out
            return None


def _summarise(detail: dict[str, Any]) -> tuple[float, int, int | None]:
    hours = plays = 0.0
    total_bytes = 0
    points = detail.get("series") or []
    measured = bool(points) and all(point.get('bytes') is not None for point in points)
    for point in points:
        hours += float(point.get("hours") or 0)
        plays += int(point.get("plays") or 0)
        total_bytes += int(point.get("bytes") or 0)
    recorded = detail.get('viewing')
    if recorded is not None:
        hours = float(recorded.get('seconds') or 0) / 3600
        plays = int(recorded.get('plays') or 0)
    return round(hours, 1), int(plays), total_bytes if measured else None


def _top_titles(detail: dict[str, Any], limit: int = 3) -> list[dict[str, Any]]:
    if detail.get('viewing') is not None:
        return list(detail['viewing'].get('titles') or [])[:limit]
    counts: dict[tuple[str, str], dict[str, Any]] = {}
    for play in detail.get("recent_plays") or []:
        kind = str(play.get('item_type') or '').lower()
        family = 'show' if kind in ('episode', 'series') else kind
        name = str((play.get('item_name') if kind == 'movie' else
                    play.get('series_name') or play.get('item_name')) or '').strip()
        if not name:
            continue
        row = counts.setdefault((family, name), {"title": name, "plays": 0, "item_id": ""})
        row["plays"] += 1
        item_id = str(play.get("item_id") or "")
        if item_id and not row["item_id"]:
            row["item_id"] = item_id
    return sorted(counts.values(), key=lambda item: item["plays"], reverse=True)[:limit]


def _fmt_bytes(n: int | None) -> str:
    if n is None:
        return '暂无实测'
    size = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


# ---------------------------------------------------------------------------
# 4. Rankings post
# ---------------------------------------------------------------------------
class RankingsPostPlugin(Plugin):
    """Daily group bulletin: movie/episode heat with a poster.

    Watch-time is a separate plugin. This card keeps posting to the same chat
    it already used; the body matches EmbyBoss day_ranks, not a mixed list.
    """

    spec = Spec(
        id="rankings_post",
        name="日榜推送",
        description="每天固定把电影/剧集热度海报发到指定群组或频道。",
        category="task",
        icon="🏆",
        hour=0,
        fields=[
            Field("chat_id", "推送目标", kind="str", default="",
                  help="@channel 或 -100xxxxxxxxxx；留空则不推送"),
            Field("hour", "推送时间", kind="int", default=0, min=0, max=23,
                  help="每天几点推送（0–23）"),
            Field("minute", "推送分钟", kind="int", default=0, min=0, max=59,
                  help="几点几分推送（0–59）"),
            Field("days", "统计范围", kind="int", default=1, min=1, max=30,
                  help="日榜默认 1 天；保留此字段以免旧配置丢失"),
        ],
    )

    async def run(self, config: dict[str, Any]) -> dict[str, Any]:
        chat = str(config.get("chat_id") or "").strip()
        if quiet_target(chat):
            return {"ok": True, "skipped": True}
        if not chat:
            return {"ok": False, "错误": "未填写推送目标"}
        if not _telegram_ready(self.ctx):
            return {"ok": False, "错误": "机器人未启用"}
        days = max(1, int(config.get("days") or 1))
        ok = await self.ctx.telegram.broadcast_rankings(chat, days=days)
        return {"ok": bool(ok), "推送目标": chat, "统计天数": days,
                "结果": "已发送" if ok else "发送失败"}


class RankingsWeeklyPlugin(Plugin):
    """Sunday group bulletin covering the last seven days."""

    spec = Spec(
        id="rankings_weekly",
        name="周榜推送",
        description="每周日固定把电影/剧集热度海报发到指定群组或频道。",
        category="task",
        icon="📅",
        hour=21,
        fields=[
            Field("chat_id", "推送目标", kind="str", default="",
                  help="@channel 或 -100xxxxxxxxxx；留空则不推送"),
            Field("hour", "推送时间", kind="int", default=21, min=0, max=23,
                  help="当天几点推送（0–23）"),
        ],
    )

    def due_today(self, config: dict[str, Any], now: float) -> bool:
        return time.localtime(now).tm_wday == 6  # Sunday, same as EmbyBoss weekrank

    async def run(self, config: dict[str, Any]) -> dict[str, Any]:
        chat = str(config.get("chat_id") or "").strip()
        if quiet_target(chat):
            return {"ok": True, "skipped": True}
        if not chat:
            return {"ok": False, "错误": "未填写推送目标"}
        if not _telegram_ready(self.ctx):
            return {"ok": False, "错误": "机器人未启用"}
        ok = await self.ctx.telegram.broadcast_rankings(chat, days=7)
        return {"ok": bool(ok), "推送目标": chat, "统计天数": 7,
                "结果": "已发送" if ok else "发送失败"}


class WatchRankPostPlugin(Plugin):
    """Daily watch-time board covering every member with sampled seconds."""

    spec = Spec(
        id="watch_rank_post",
        name="观影时长日榜",
        description="每天固定把有观影时长的人全部发到指定群组，每页 10 人。",
        category="task",
        icon="⏱",
        hour=0,
        fields=[
            Field("chat_id", "推送目标", kind="str", default="",
                  help="@channel 或 -100xxxxxxxxxx；留空则不推送"),
            Field("hour", "推送时间", kind="int", default=0, min=0, max=23,
                  help="每天几点推送（0–23）"),
            Field("minute", "推送分钟", kind="int", default=5, min=0, max=59,
                  help="几点几分推送（0–59）"),
            Field("days", "统计范围", kind="int", default=1, min=1, max=30,
                  help="日榜默认 1 天，按完整自然日"),
        ],
    )

    async def run(self, config: dict[str, Any]) -> dict[str, Any]:
        chat = str(config.get("chat_id") or "").strip()
        if quiet_target(chat):
            return {"ok": True, "skipped": True}
        if not chat:
            return {"ok": False, "错误": "未填写推送目标"}
        if not _telegram_ready(self.ctx):
            return {"ok": False, "错误": "机器人未启用"}
        days = max(1, int(config.get("days") or 1))
        ok = await self.ctx.telegram.broadcast_watch_rank(chat, days=days)
        return {"ok": bool(ok), "推送目标": chat, "统计天数": days,
                "结果": "已发送" if ok else "发送失败"}


class WatchRankWeeklyPlugin(Plugin):
    """Sunday watch-time board covering the last seven complete days."""

    spec = Spec(
        id="watch_rank_weekly",
        name="观影时长周榜",
        description="每周日固定把有观影时长的人全部发到指定群组，每页 10 人。",
        category="task",
        icon="📅",
        hour=23,
        fields=[
            Field("chat_id", "推送目标", kind="str", default="",
                  help="@channel 或 -100xxxxxxxxxx；留空则不推送"),
            Field("hour", "推送时间", kind="int", default=23, min=0, max=23,
                  help="当天几点推送（0–23）"),
        ],
    )

    def due_today(self, config: dict[str, Any], now: float) -> bool:
        return time.localtime(now).tm_wday == 6

    async def run(self, config: dict[str, Any]) -> dict[str, Any]:
        chat = str(config.get("chat_id") or "").strip()
        if quiet_target(chat):
            return {"ok": True, "skipped": True}
        if not chat:
            return {"ok": False, "错误": "未填写推送目标"}
        if not _telegram_ready(self.ctx):
            return {"ok": False, "错误": "机器人未启用"}
        ok = await self.ctx.telegram.broadcast_watch_rank(chat, days=7)
        return {"ok": bool(ok), "推送目标": chat, "统计天数": 7,
                "结果": "已发送" if ok else "发送失败"}


# ---------------------------------------------------------------------------
# 5. Expiry reminder
# ---------------------------------------------------------------------------
class ExpiryReminderPlugin(Plugin):
    """Tell members before their access ends, not after.

    Migrated out of ``telegram_notify_loop`` for the same reason as the ranking
    post. The 10:00 default is kept: a renewal reminder that arrives at 04:00
    wakes someone up to tell them about something days away.
    """

    spec = Spec(
        id="expiry_reminder",
        name="到期提醒",
        description="在有效期结束前提醒已关联 Telegram 的成员续期。",
        category="task",
        icon="⏳",
        hour=10,
        fields=[
            Field("days_ahead", "提前天数", kind="int", default=3, min=1, max=30,
                  help="有效期还剩多少天时开始提醒"),
            Field("hour", "提醒时间", kind="int", default=10, min=0, max=23,
                  help="每天几点提醒（0–23）"),
        ],
    )

    async def run(self, config: dict[str, Any]) -> dict[str, Any]:
        if not _telegram_ready(self.ctx):
            return {"ok": False, "错误": "机器人未启用"}
        if self.ctx.members is None:
            return {"ok": False, "错误": "成员服务不可用"}
        days = max(1, int(config.get("days_ahead") or 3))
        due = [m for m in self.ctx.members.expiring_within(days)
               if not m.get("activity_managed") and not m.get("activity_exempt")]
        delivery = _delivery_state(self, config)
        sent = errors = 0
        linked = sum(1 for m in due if m.get("tg_user_id"))
        for member in due:
            uid = str(member.get("emby_user_id") or member.get("tg_user_id") or "")
            if not member.get("tg_user_id") or uid in delivery["sent"]:
                continue
            ok = False
            with contextlib.suppress(Exception):
                ok = bool(await self.ctx.telegram.notify_expiring([member]))
            if ok:
                sent += 1
                delivery["sent"].append(uid)
                self.ctx.set_state(self.spec.id, delivery)
            else:
                errors += 1
        if not errors:
            self.ctx.set_state(self.spec.id, {})
        return {"ok": errors == 0, "失败": errors,
                "即将到期": len(due), "已关联": linked, "已通知": sent, "提前天数": days}


# ---------------------------------------------------------------------------
# 6. Request digest
# ---------------------------------------------------------------------------
class RequestDigestPlugin(Plugin):
    """A daily nudge to whoever is supposed to be filling requests.

    The per-request notification is a push at the moment somebody asks, which
    is exactly when an uploader is least likely to be free. Requests that
    nobody took therefore go quiet, and the member is left watching a 待处理
    row for a week. This is the reminder that nothing is quiet because
    everything is done.

    ``only_if_open`` defaults on: a digest that arrives every morning to say
    'nothing to do' is one people stop reading, and then they miss the one
    that mattered.
    """

    spec = Spec(
        id="request_digest",
        name="求片摘要",
        description="每天把待处理和已接受的求片数量发给所有上片员。"
                    "默认只在有待处理时发送。",
        category="request",
        icon="🎬",
        hour=9,
        fields=[
            Field("hour", "推送时间", kind="int", default=9, min=0, max=23,
                  help="每天几点推送（0–23）"),
            Field("only_if_open", "仅在有待处理时推送", kind="bool",
                  default=True,
                  help="关闭后即使没有待处理求片也会每天发一条"),
        ],
    )

    async def run(self, config: dict[str, Any]) -> dict[str, Any]:
        if self.ctx.requests is None:
            return {"ok": False, "错误": "求片服务不可用"}
        if not _telegram_ready(self.ctx):
            return {"ok": False, "错误": "机器人未启用"}

        stats = self.ctx.requests.stats()
        pending = int(stats.get("open") or 0)
        working = int(stats.get("accepted") or 0)
        if bool(config.get("only_if_open", True)) and not pending:
            return {"ok": True, "待处理": 0, "已接受": working,
                    "已通知": 0, "结果": "无待处理，未推送"}

        body = (
            "🎬 <b>求片摘要</b>\n"
            f"待处理：<b>{pending}</b> · 已接受：<b>{working}</b>\n"
            f"本月累计：{int(stats.get('month_total') or 0)} 条\n\n"
            "/uploader 打开工作台。")

        sent = errors = 0
        delivery = _delivery_state(self, config)
        for uploader in self.ctx.requests.uploaders():
            chat_id = str(uploader.get("tg_user_id") or "")
            if not chat_id or chat_id in delivery["sent"]:
                continue
            ok = False
            with contextlib.suppress(Exception):
                ok = await self.ctx.telegram.send(chat_id, body)
            if ok:
                sent += 1
                delivery["sent"].append(chat_id)
                self.ctx.set_state(self.spec.id, delivery)
            else:
                errors += 1
        if not errors:
            self.ctx.set_state(self.spec.id, {})
        return {"ok": errors == 0, "失败": errors, "待处理": pending,
                "已接受": working, "已通知": sent}


class RequestLibraryWatchPlugin(Plugin):
    """Notify requesters when an accepted title lands in the library.

    Acceptance does not change again, so this plugin is the only automatic
    follow-up. Incremental rounds reverse-match one latest-items window;
    a slower full scan covers titles that missed that window.
    """

    spec = Spec(
        id="request_library_watch",
        name="求片入库通知",
        description="已接受的求片在媒体库出现后，私聊通知求片人和关注者，"
                    "可同时在群里发带海报的入库播报。"
                    "每 15 分钟用最近新增条目反查，每 6 小时全量精确核对。",
        category="request",
        icon="📥",
        interval=900,
        fields=[
            Field("group_chat_id", "群播报目标", kind="str", default="",
                  help="求片入库后在这个群发带海报的播报：-100xxxxxxxxxx 或 @channel；留空则只私聊通知"),
        ],
    )

    async def run(self, config: dict[str, Any]) -> dict[str, Any]:
        if self.ctx.requests is None:
            return {"ok": False, "错误": "求片服务不可用"}
        from app.modules.request_watch import FULL_SCAN_EVERY, poll_library_watches

        now = time.time()
        state = self.ctx.state(self.spec.id)
        try:
            last_full = float(state.get("last_full_scan") or 0)
        except (TypeError, ValueError):
            last_full = 0.0
        full = now - last_full >= FULL_SCAN_EVERY
        try:
            summary = await poll_library_watches(
                self.ctx.requests,
                self.ctx.emby,
                tmdb=self.ctx.tmdb,
                now=int(now),
                full=full,
                announce_chat=str((config or {}).get("group_chat_id") or "").strip(),
            )
        except Exception:  # noqa: BLE001 - a plugin must never take the scheduler down
            return {"ok": True, "结果": "本轮跳过"}
        if full and not summary.get("skipped"):
            self.ctx.set_state(self.spec.id, {"last_full_scan": now})
        out = {
            "ok": True,
            "全量": int(full),
            "核对": int(summary.get("checked") or 0),
            "查询": int(summary.get("lookups") or 0),
            "通知": int(summary.get("notified") or 0),
            "过期": int(summary.get("expired") or 0),
        }
        if summary.get("skipped"):
            out["结果"] = str(summary.get("结果") or "本轮跳过")
        return out


def ensure_request_library_watch(store: Any) -> None:
    """Enable arrival notices once; later operator switches are left alone."""
    if store is None:
        return
    plugins = dict(store.section("plugins") or {})
    if "request_library_watch" in plugins:
        return
    plugins["request_library_watch"] = {"enabled": True, "config": {}}
    store.set_section("plugins", plugins)


BUILTIN_PLUGINS = (
    WatchRewardsPlugin,
    LevelLifecyclePlugin,
    IntakePipelinePlugin,
    GroupAuditPlugin,
    InactiveCleanupPlugin,
    ViewingReportPlugin,
    RankingsPostPlugin,
    RankingsWeeklyPlugin,
    WatchRankPostPlugin,
    WatchRankWeeklyPlugin,
    ExpiryReminderPlugin,
    RequestDigestPlugin,
    RequestLibraryWatchPlugin,
    *POINTS_PLUGINS,
    CheckinCleanupPlugin,
    BlackwhitePlugin,
    PokerPlugin,
    GameCenterPlugin,
    NiuniuPlugin,
    PkPlugin,
    DicePlugin,
    Scratch9Plugin,
    GroupCommandCleanupPlugin,
    PointsRankingPlugin,
)


def register_builtin(registry: PluginRegistry, ctx: PluginContext) -> PluginRegistry:
    """Register every shipped plugin. Called once at startup.

    The registry is handed back to the context on the way through: points
    plugins are invoked by the bot rather than by the scheduler, so they need
    to read their own current config at that moment instead of being given a
    snapshot from whenever the card was last saved.
    """
    ctx.registry = registry
    for cls in BUILTIN_PLUGINS:
        registry.register(cls(ctx))
    return registry


# Settings keys that used to drive the hard-coded telegram_notify_loop. They
# are now owned by the two plugins that replaced it.
LEGACY_TELEGRAM_KEYS = (
    "rankings_chat", "rankings_enabled", "rankings_hour",
    "notify_expiring", "notify_expiring_days",
)


def migrate_legacy_telegram_jobs(store: Any) -> dict[str, Any]:
    """Move the old loop's settings onto the plugin cards, once.

    An operator who had the ranking post switched on before the upgrade must
    still have it switched on after, at the same hour and to the same chat.
    Dropping the values would silently stop a job they are relying on, and
    they would only find out when someone asks why the post stopped.

    The legacy keys are deleted in the same write, which is what makes this
    idempotent: a second call finds nothing to move. It also removes the second
    switch for the same behaviour -- two places controlling one post is how it
    ends up going out twice.
    """
    section = dict(store.section("telegram") or {})
    present = [k for k in LEGACY_TELEGRAM_KEYS if k in section]
    if not present:
        return {"migrated": []}

    plugins = dict(store.section("plugins") or {})
    migrated: list[str] = []

    def _int(key: str, fallback: int, low: int, high: int) -> int:
        try:
            return max(low, min(high, int(section.get(key, fallback))))
        except (TypeError, ValueError):
            return fallback

    # Existing plugin config wins: if someone already configured the card, the
    # old settings are stale and must not overwrite a deliberate edit.
    chat = str(section.get("rankings_chat") or "").strip()
    if "rankings_post" not in plugins:
        plugins["rankings_post"] = {
            "enabled": bool(section.get("rankings_enabled")) and bool(chat),
            "config": {"chat_id": chat,
                       "hour": _int("rankings_hour", 21, 0, 23), "days": 1},
        }
        migrated.append("rankings_post")
    if "expiry_reminder" not in plugins:
        plugins["expiry_reminder"] = {
            "enabled": bool(section.get("notify_expiring", True)),
            "config": {"days_ahead": _int("notify_expiring_days", 3, 1, 30),
                       "hour": 10},
        }
        migrated.append("expiry_reminder")

    for key in present:
        section.pop(key, None)
    store.set_section("plugins", plugins)
    store.set_section("telegram", section)
    return {"migrated": migrated, "dropped": present}
