"""mediadeck backend entrypoint."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import posixpath
import re
import secrets
import threading
import time
from pathlib import Path as FilePath
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from starlette.requests import ClientDisconnect

from app.adapters.live import LiveEmby, LiveProbe, probe_emby
from app.adapters.mock import MockEmby, MockProbe
from app.core.cache import TTLCache
from app.core.config import settings
from app.core.db import Database
from app.core.errors import ConfigError, ConflictError, NotConfigured, UpstreamError
from app.core.store import SettingsStore
from app.modules import activity_api, audit_retention, member_ops, miniapp
from app.modules.access import AccessRules
from app.modules.downloaders import MockDownloader, QbittorrentClient
from app.modules.enforcement import EnforcementService
from app.modules.entries import entry_target, identify_entry
from app.modules.entry_proxy import SERVERS as ENTRY_SERVERS
from app.modules.entry_proxy import friend_config, member_proxy_config
from app.modules.events import EventStream, safe_stream
from app.modules.game_center_api import register_admin as register_game_admin
from app.modules.groups import WHITELIST_GROUP_ID, GroupService
from app.modules.imagecache import ALLOWED_IMAGE_TYPES, ImageCache
from app.modules.imports import ImportManager, JobKind, MockExecutor
from app.modules.intake import FsReader, IntakePaths
from app.modules.intake_plugin import IntakeSnapshotReader, IntakeStore
from app.modules.inventory import InventoryService
from app.modules.levels import LevelService
from app.modules.login_throttle import FAILURE_STATUSES, LoginThrottle, account_key, client_address
from app.modules.member_devices import MemberDevices, device_cap
from app.modules.members import MemberService, random_password, rate_bytes_per_sec
from app.modules.mounts import MockMounts, MountsReader
from app.modules.pipeline import MockPipeline, PipelineReader
from app.modules.playback import (
    PlaybackRouter,
    caller_device,
    caller_session_profile,
    caller_token,
)
from app.modules.plugins import PluginRegistry
from app.modules.plugins_builtin import (
    PluginContext,
    ensure_request_library_watch,
    migrate_legacy_telegram_jobs,
    register_builtin,
)
from app.modules.points import PointsService
from app.modules.provisioning import (
    emby_frontend_snippet,
    enroll_command,
    install_script,
)
from app.modules.registration import RegistrationService
from app.modules.requests import RequestError, RequestService, parse_status
from app.modules.restriction_http import login_request, parse_login_payload
from app.modules.restrictions import RestrictionService, is_web_client
from app.modules.scheduler import PROBE_INTERVAL, Scheduler
from app.modules.settings import SettingsService
from app.modules.sharing import SharingDetector
from app.modules.shop import ShopError, ShopService
from app.modules.signing import user_tag
from app.modules.stats import StatsService
from app.modules.storage import MockStorage, StorageManager
from app.modules.streams import StreamAdmission, matching_sessions
from app.modules.tasks import MockTasks, TasksReader
from app.modules.telegram import TelegramBot
from app.modules.titles import TitleService
from app.modules.tmdb import TmdbClient
from app.modules.updater import MockUpdater, Updater
from app.modules.usage import UsageSampler, run_usage_io
from app.modules.watch_rewards import ActivityService
from app.modules.whitelist_route import (
    CAP_ARG,
    ISSUER,
    MEDIA,
    NO_STORE,
    PLAYBACK,
    WhitelistRoute,
    public_bootstrap,
    query_value,
    refuse,
    target,
)

app = FastAPI(title="mediadeck", version="0.1.0", docs_url=None, redoc_url=None, openapi_url=None)
security = HTTPBasic(auto_error=False)
SESSION_COOKIE = "mediadeck_session"
SESSION_TTL = 7 * 86400


async def _check_login(username: str, password: str) -> str | None:
    cfg = settings()
    if not username or not password:
        return None
    user_ok = secrets.compare_digest(username, cfg.mediadeck_admin_user)
    pass_ok = secrets.compare_digest(password, cfg.mediadeck_admin_password)
    if user_ok and pass_ok:
        return username
    # Members holding the admin *role* may operate the panel with their Emby
    # credentials (owner decision 2026-08-30). The role check runs first and
    # reads only our own DB, so a random visitor cannot use the panel login
    # form to brute-force Emby passwords of non-admin accounts.
    return await _role_admin_auth(username, password)


def _session_user(request: Request) -> str | None:
    token = (request.cookies.get(SESSION_COOKIE) or "").strip()
    if not token or not hasattr(app.state, "cache"):
        return None
    user = app.state.cache.get(f"panelsess:{token}")
    return str(user) if user else None


def _issue_session(response: Response, user: str) -> None:
    token = secrets.token_urlsafe(32)
    if hasattr(app.state, "cache"):
        app.state.cache.set(f"panelsess:{token}", user, ttl=SESSION_TTL)
    response.set_cookie(
        SESSION_COOKIE, token, httponly=True, samesite="lax",
        max_age=SESSION_TTL, path="/")


async def _auth(request: Request,
                credentials: HTTPBasicCredentials | None = Depends(security)) -> str:  # noqa: B008
    if credentials is not None:
        user = await _check_login(credentials.username, credentials.password)
        if user:
            return user
        raise HTTPException(status.HTTP_401_UNAUTHORIZED)
    user = _session_user(request)
    if user:
        return user
    raise HTTPException(status.HTTP_401_UNAUTHORIZED)


async def _role_admin_auth(username: str, password: str) -> str | None:
    members = getattr(app.state, "members", None)
    emby = getattr(app.state, "emby", None)
    if not members or not emby or not username or not password:
        return None
    candidates = [m for m in await asyncio.to_thread(members.list, role="admin", limit=200)
                  if (m.get("username") or "").lower() == username.lower()
                  and m.get("state") == "active"]
    if not candidates:
        return None
    # Positive results are cached briefly so every API call in a browsing
    # session does not become an Emby authentication round-trip.
    cache_key = f"panelauth:{username}"
    entry = app.state.cache.get(cache_key) if hasattr(app.state, "cache") else None
    if entry and secrets.compare_digest(entry, _digest(password)):
        return username
    try:
        user = await emby.authenticate_user(username, password)
    except Exception:  # noqa: BLE001 - Emby down must read as 401, not 500
        return None
    if not user or str(user.get("Id")) != str(candidates[0]["emby_user_id"]):
        return None
    if hasattr(app.state, "cache"):
        app.state.cache.set(cache_key, _digest(password), ttl=300)
    return username


def _digest(secret_text: str) -> str:
    import hashlib
    return hashlib.sha256(secret_text.encode()).hexdigest()


def _build_downloaders(cfg: Any) -> list[Any]:
    """Torrent clients summarised on the intake page.

    Credentials are read from local configuration into the client object and
    never leave it: they are not returned by any endpoint, not logged, and not
    part of any snapshot.
    """
    if cfg.mediadeck_mock:
        return [MockDownloader("mock-downloader")]
    out = []
    for spec in cfg.intake_downloader_specs():
        out.append(QbittorrentClient(
            name=spec.get("name") or "downloader",
            base_url=spec.get("url") or "",
            username=spec.get("username") or "",
            pw_value=spec.get("password") or "",
        ))
    return out


_storage_lock = threading.RLock()


def _storage_call(fn: Any, *args: Any, **kwargs: Any) -> Any:
    # These file read/modify/write operations used to be serialized by the
    # event loop. Preserve that property inside the worker, including when
    # the request is cancelled but its blocking system call is still running.
    with _storage_lock:
        try:
            return fn(*args, **kwargs)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(409, str(exc)) from None


@app.exception_handler(ConfigError)
async def _config_error_handler(_: Any, exc: ConfigError) -> JSONResponse:
    """Invalid operator input: answer with the message the UI should show."""
    return JSONResponse(status_code=422, content={"detail": str(exc)})


@app.exception_handler(ConflictError)
async def _conflict_error_handler(_: Any, exc: ConflictError) -> JSONResponse:
    """Well-formed but currently impossible: the operator must resolve state first."""
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(NotConfigured)
async def _not_configured_handler(_: Any, exc: NotConfigured) -> JSONResponse:
    """An integration has not been connected yet — surfaced as a setup prompt."""
    return JSONResponse(
        status_code=409, content={"detail": str(exc), "needs_setup": True}
    )


@app.exception_handler(UpstreamError)
async def _upstream_error_handler(_: Any, exc: UpstreamError) -> JSONResponse:
    return JSONResponse(status_code=502, content={"detail": str(exc)})


@app.exception_handler(ClientDisconnect)
async def _client_disconnect_handler(request: Request, _: ClientDisconnect) -> Response:
    """The caller went away before its request body was complete.

    The media entrance streams request bodies, so an HTTP/2 player resetting
    its stream mid-upload reaches us as a disconnect while the handler is still
    reading. Nothing was processed or forwarded; nobody is left to answer.
    Log the path only (queries can carry credentials) instead of letting the
    abort surface as an unhandled "Exception in ASGI application".
    """
    logging.getLogger(__name__).warning(
        'client disconnected before the request body was complete: %s %s',
        request.method, request.url.path)
    return Response(status_code=400, headers={"Cache-Control": "private, no-store"})


@app.on_event("startup")
async def _startup() -> None:
    cfg = settings()
    store = SettingsStore(cfg.settings_file)
    app.state.store = store
    app.state.cache = TTLCache()
    app.state.member_snapshot_lock = asyncio.Lock()
    app.state.member_snapshot_revision = 0
    app.state.settings_service = SettingsService(store)
    # First run: migrate .env values into the editable settings document so
    # existing deployments keep working, then never read them again.
    app.state.settings_service.bootstrap_from_env(cfg)

    if cfg.mediadeck_mock:
        app.state.emby = MockEmby()
        probe = MockProbe()
    else:
        default_avatar = cfg.mediadeck_default_user_avatar_path.strip()
        if not default_avatar:
            candidate = cfg.data_dir / "default-user-avatar.png"
            if candidate.is_file():
                default_avatar = str(candidate)
        app.state.emby = LiveEmby(
            app.state.settings_service.emby_config,
            identity_data_dir=cfg.mediadeck_emby_identity_data_dir,
            identity_url=cfg.mediadeck_emby_identity_url,
            default_avatar_path=default_avatar)
        probe = LiveProbe()
    app.state.pipeline = (
        MockPipeline() if cfg.mediadeck_mock else PipelineReader(cfg.pipeline_snapshot_path)
    )
    app.state.mounts = (
        MockMounts() if cfg.mediadeck_mock else MountsReader(cfg.mounts_snapshot_path)
    )
    app.state.storage = MockStorage() if cfg.mediadeck_mock else StorageManager(cfg)
    app.state.tasks = (
        MockTasks() if cfg.mediadeck_mock else TasksReader(cfg.tasks_snapshot_path)
    )
    app.state.imports = ImportManager(MockExecutor() if cfg.mediadeck_mock else None)

    # ---- intake pipeline observability -----------------------------------
    # Assembled here so the collector's three seams (paths, filesystem, media
    # server) are all injected from one place, and so mock mode gets a fully
    # populated page without touching a real host.
    app.state.intake_store = (
        IntakeSnapshotReader(cfg.intake_snapshot_path)
        if cfg.intake_snapshot_path and not cfg.mediadeck_mock else IntakeStore()
    )
    app.state.intake_paths = IntakePaths.from_mapping(cfg.intake_paths())
    app.state.intake_downloaders = _build_downloaders(cfg)
    if cfg.mediadeck_mock or not cfg.repo_root:
        app.state.updater = MockUpdater()
    else:
        app.state.updater = Updater(cfg.repo_root, cfg.service_name)

    dispatch = app.state.settings_service.dispatch_config()
    # Nodes always come from the settings store -- in mock mode the demo fleet
    # was seeded into it at bootstrap, so the settings page and the scheduler
    # can never disagree about which nodes exist.
    app.state.scheduler = Scheduler(
        app.state.settings_service.nodes(),
        probe,
        policy=dispatch["policy"],
        load_threshold=dispatch["load_threshold"],
    )
    # Node/policy edits in the UI reconfigure this scheduler in place.
    app.state.settings_service.bind_scheduler(app.state.scheduler)

    # Playback interception: the piece that puts the scheduler on the real
    # client path instead of only the /stream test edge.
    async def _member_rate(token: str, device: str = "",
                           cache_scope: str = "direct") -> tuple[int, str]:
        """Caller credential -> (bandwidth cap in bytes/s, anonymised user tag).

        Signed into every node URL, so the node enforces the member's cap and
        can attribute real transfer bytes back to the user. Cached briefly:
        one playback start must not cost two extra round trips every time.

        The device id is part of the cache key, not just the token: one admin
        api_key is shared by every session it can see, so caching by token
        alone would hand the first resolved user's cap to everyone else.
        """
        cache_key = f"rate:{cache_scope}:{user_tag(token)}:{user_tag(device)}"
        cached = app.state.cache.get(cache_key)
        if cached is not None:
            return cached
        # Untagged callers fall back to origin; never grant an uncapped URL.
        result: tuple[int, str] = (15_000_000, "")
        try:
            uid = await app.state.emby.user_for_token(token, device)
            if uid:
                member = app.state.members.get(uid)
                kbps = int((member or {}).get("bandwidth_limit_kbps") or 0)
                # Effective group/personal/card bandwidth is the signed cap.
                # The 15/35 decimal MB/s tiers are defaults, not ceilings on
                # legitimately purchased or individually assigned increases.
                baseline = (35_000_000 if member and member.get("group_id") == WHITELIST_GROUP_ID
                            and member.get("state") == "active" else 15_000_000)
                result = (rate_bytes_per_sec(kbps) or baseline, user_tag(uid))
        except Exception:  # noqa: BLE001 - unresolved identity cannot grant direct playback
            result = (15_000_000, "")
        # An unresolved caller is cached only briefly: direct playback falls
        # back to origin, and the identity should self-heal as soon
        # as the session registers rather than persist for a full minute.
        app.state.cache.set(cache_key, result, ttl=60 if result[1] else 10)
        return result

    app.state.playback = PlaybackRouter(
        app.state.emby,
        app.state.scheduler,
        app.state.settings_service.playback_config,
        app.state.settings_service.emby_config,
        rate_resolver=_member_rate,
    )

    # ---- membership, billing, statistics --------------------------------
    # Playback evidence and membership remain in SQLite; traffic archives are untouched.
    app.state.db = Database(cfg.data_dir / "mediadeck.db")
    app.state.groups = GroupService(app.state.db)
    app.state.groups.seed_defaults()
    app.state.members = MemberService(app.state.db, app.state.groups)
    app.state.enforcement = EnforcementService(
        app.state.db, app.state.members, app.state.emby)
    app.state.stats = StatsService(
        app.state.db, history_path='' if cfg.mediadeck_mock else cfg.mediadeck_playback_history_db,
        history_timezone=cfg.mediadeck_playback_history_timezone,
    )
    # Points are a ledger, so the service is a thin wrapper over the database
    # and can be built as soon as it exists. The shop is what spends them.
    app.state.points = PointsService(app.state.db)
    app.state.activity = ActivityService(app.state.db, app.state.points)
    app.state.levels = LevelService(app.state.db, app.state.members, app.state.points, app.state.activity)
    app.state.members.bind_levels(app.state.levels)
    app.state.shop = ShopService(app.state.db, app.state.members,
                                 app.state.points,
                                 notice_config=app.state.settings_service.telegram_config)
    app.state.shop.seed_cards()
    # Requests need a group to promote into (/prouser) and one to charge the
    # monthly allowance against, so they are built after groups and members.
    app.state.tmdb = TmdbClient(
        lambda: app.state.settings_service.integration_config())
    app.state.requests = RequestService(
        app.state.db, app.state.members, app.state.groups, app.state.tmdb, app.state.emby)
    # Rides along with the sampler: it already holds the only live view of who
    # is playing from where, so detection costs no extra Emby calls.
    app.state.sharing = SharingDetector(app.state.db)
    app.state.access = AccessRules(app.state.db)
    app.state.usage = UsageSampler(
        app.state.db, app.state.members, app.state.emby, app.state.enforcement,
        sharing=app.state.sharing)
    app.state.streams = StreamAdmission(app.state.members, app.state.emby)
    app.state.whitelist_route = WhitelistRoute(app.state, cfg.mediadeck_route_mobile_registry)
    app.state.login_throttle = LoginThrottle()
    app.state.stats.bind_live_watch(app.state.usage.live_watch)

    image_cfg = app.state.settings_service.image_cache_config()
    app.state.images = ImageCache(
        cfg.data_dir / "imagecache",
        max_bytes=image_cfg["max_bytes"],
        max_age_seconds=image_cfg["max_age_days"] * 86400,
    )

    def _node_for_item(item_id: str) -> str:
        """Which node most recently served this item, for traffic attribution.

        Read from the dispatch log rather than tracked separately: the log is
        already the authoritative record of what the scheduler decided, so a
        second source could only ever disagree with it.
        """
        if not item_id:
            return ""
        for entry in reversed(app.state.playback.recent(60)):
            if entry.get("item_id") == item_id and entry.get("node"):
                return str(entry["node"])
        return ""

    async def _enforce_device_caps() -> None:
        removed = await app.state.member_devices.enforce(
            lambda uid: device_cap(app.state.members.get(uid)))
        for row in removed:
            await run_usage_io(app.state.members.audit, 'system', 'device.auto_logout', row['user_id'],
                               json.dumps({'name': row['name'], 'app': row['app'], 'cap': row['cap']},
                                          ensure_ascii=False))

    async def _lottery_work() -> None:
        try:
            await app.state.lottery.tick()
        except Exception:  # noqa: BLE001 - durable rows remain for the next lifecycle tick
            logging.getLogger(__name__).warning('Lottery maintenance interrupted; pending rows retained')

    async def usage_loop() -> None:
        """Verified viewing/rewards, playback safety and bounded cache housekeeping.

        Traffic accounting, monthly quota resets and byte reporting are retired.
        Viewing evidence must continue even if an unrelated housekeeping step fails.
        """
        housekeeping_due = 0.0
        prune_due = 0.0
        member_sync_due = 0.0
        device_cap_due = 0.0
        while True:
            membership = app.state.settings_service.membership_config()
            await asyncio.sleep(max(5, int(membership["sample_interval_seconds"])))
            with contextlib.suppress(Exception):
                await app.state.usage.tick(node_of=_node_for_item)

            now = time.time()
            if hasattr(app.state, 'lottery'):
                task = getattr(app.state, 'lottery_task', None)
                if task is None or task.done():
                    # Reuse this lifecycle cadence, but slow Telegram delivery
                    # must not stall viewing credit / member maintenance.
                    app.state.lottery_task = asyncio.create_task(_lottery_work())
            if membership['enforcement_enabled'] and app.state.levels.config()['config']['enabled']:
                with contextlib.suppress(Exception):
                    await app.state.levels.sync_effects(_telegram_member_changed)
            if hasattr(app.state,"titles"):
                with contextlib.suppress(Exception):
                    await app.state.titles.sync()
            if hasattr(app.state,"inventory"):
                with contextlib.suppress(Exception):
                    await app.state.inventory.reconcile_expired(_inventory_expired_effects)
            if (now >= device_cap_due and membership['enforcement_enabled']
                    and app.state.levels.config()['config']['enabled']):
                device_cap_due = now + 120
                with contextlib.suppress(Exception):
                    await _enforce_device_caps()
            if now >= member_sync_due:
                member_sync_due = now + 900
                # Flag members whose Emby account disappeared, clear the flag
                # for accounts that came back, and follow renames. Never
                # deletes and never enrolls: both are operator decisions.
                with contextlib.suppress(Exception):
                    users = await app.state.emby.list_users()
                    await run_usage_io(app.state.members.sync_emby, users, apply=True)
            if now >= housekeeping_due:
                housekeeping_due = now + 600
                # Enforcement only writes to Emby once the operator has
                # switched it on; until then the panel observes and reports.
                if membership["enforcement_enabled"]:
                    with contextlib.suppress(Exception):
                        await app.state.enforcement.reconcile(apply=True)
                with contextlib.suppress(Exception):
                    await run_usage_io(app.state.images.sweep)
                with contextlib.suppress(Exception):
                    await app.state.streams.prune_stale()

            if now >= prune_due:
                prune_due = now + 86400
                with contextlib.suppress(Exception):
                    await run_usage_io(app.state.stats.prune, int(membership["retention_days"]))
                if hasattr(app.state, "telegram") and getattr(app.state.telegram, "membership", None):
                    with contextlib.suppress(Exception):
                        app.state.telegram.membership.prune_cache(now)

    app.state.usage_task = asyncio.create_task(usage_loop())

    async def probe_loop() -> None:
        while True:
            with contextlib.suppress(Exception):
                await app.state.scheduler.refresh()
            # Wakes early when nodes change, so a node added in the UI shows
            # its real health at once rather than after up to 15 seconds.
            await app.state.scheduler.wait_for_change(PROBE_INTERVAL)

    app.state.probe_task = asyncio.create_task(probe_loop())

    # ---- telegram bot ----------------------------------------------------
    # Long polling, not a webhook: a webhook needs a public HTTPS route into
    # the panel, while polling reaches out instead and leaves the panel
    # reachable only from where it already was.
    app.state.registration = RegistrationService(
        app.state.db, app.state.groups,
        app.state.settings_service.telegram_config)
    app.state.telegram = TelegramBot(
        app.state.settings_service.telegram_config, app.state.members,
        emby=app.state.emby, stats=app.state.stats, db=app.state.db,
        registration=app.state.registration, points=app.state.points,
        shop=app.state.shop, scheduler=app.state.scheduler,
        requests=app.state.requests, tmdb=app.state.tmdb,
        groups=app.state.groups,
        proxy_config_provider=lambda server: member_proxy_config(
            app.state.settings_service.integration_config()['emby_public_url'],
            app.state.settings_service.nodes(), server),
        on_password_changed=lambda: app.state.cache.drop_prefix('panelauth:'),
        on_member_changed=_telegram_member_changed)
    app.state.telegram.start()
    app.state.restrictions = RestrictionService(
        app.state.db, store, app.state.members, app.state.emby,
        app.state.telegram, app.state.settings_service.telegram_config,
        enforcement=app.state.enforcement)
    app.state.telegram._restrictions = app.state.restrictions
    app.state.usage.concurrency_handler = app.state.restrictions.sampled_concurrency
    app.state.usage.session_client_handler = app.state.restrictions.sample_clients

    async def restriction_notice_loop() -> None:
        while True:
            with contextlib.suppress(Exception):
                await app.state.restrictions.deliver()
            await asyncio.sleep(5)

    app.state.restriction_notice_task = asyncio.create_task(restriction_notice_loop())
    # device.* audit rows are kept 90 days; all other audit actions are kept.
    app.state.audit_retention_task = asyncio.create_task(audit_retention.retention_loop(app.state.db))

    # ---- plugins ---------------------------------------------------------
    # Everything that used to be a bespoke background loop is a plugin now.
    # The daily expiry reminder and ranking post in particular were hard-coded
    # here with their own day-keys; running both mechanisms at once would post
    # twice, so the loop is gone rather than merely disabled.
    app.state.plugin_ctx = PluginContext(
        members=app.state.members,
        emby=app.state.emby,
        telegram=app.state.telegram,
        stats=app.state.stats,
        db=app.state.db,
        settings=app.state.settings_service,
        store=store,
        points=app.state.points,
        activity=app.state.activity,
        levels=app.state.levels,
        shop=app.state.shop,
        scheduler=app.state.scheduler,
        requests=app.state.requests,
        tmdb=app.state.tmdb,
        intake_store=app.state.intake_store,
        intake_paths=app.state.intake_paths,
        intake_fs=FsReader(),
        intake_emby=app.state.emby,
        intake_downloaders=app.state.intake_downloaders,
    )
    # Carry the old loop's settings onto the new cards before the scheduler
    # starts, so an operator who had the ranking post switched on keeps it,
    # at the same hour and to the same chat.
    with contextlib.suppress(Exception):
        migrate_legacy_telegram_jobs(store)
    with contextlib.suppress(Exception):
        ensure_request_library_watch(store)
    app.state.plugins = register_builtin(
        PluginRegistry(store, app.state.db), app.state.plugin_ctx)
    # Handed over after registration rather than at construction: the bot
    # renders its keyboard from which points plugins are switched on, and the
    # registry does not exist until the plugins are registered against it.
    app.state.inventory = InventoryService(app.state.db,app.state.members,app.state.shop,
        lambda: app.state.plugins.config("inventory"))
    app.state.titles = TitleService(app.state.db,app.state.members,app.state.telegram,
        lambda: app.state.plugins.config("inventory"))
    from app.modules.lottery import LotteryService
    app.state.lottery_task = None
    app.state.lottery = LotteryService(app.state.db, app.state.members, app.state.points,
                                      app.state.shop, app.state.registration, app.state.groups,
                                      app.state.telegram)
    app.state.telegram._lottery = app.state.lottery
    from app.modules.game_center import GameCenter
    from app.modules.game_center_delivery import GameDelivery
    app.state.game_center = GameCenter(app.state.db, app.state.members, app.state.points,
        lambda: app.state.plugins.config('game_center'),
        lambda: app.state.plugins.enabled('game_center'), lambda: app.state.telegram)
    app.state.game_center_task = asyncio.create_task(app.state.game_center.run())
    app.state.game_delivery_task = asyncio.create_task(GameDelivery(app.state.game_center).run())
    app.state.telegram._inventory = app.state.inventory
    app.state.telegram._titles = app.state.titles
    app.state.member_devices = MemberDevices(lambda: app.state.emby)
    app.state.telegram._member_devices = app.state.member_devices
    app.state.telegram.bind_plugins(app.state.plugins)
    app.state.plugins.start()

    async def _prime_intake() -> None:
        """Collect once at boot instead of leaving the page empty for a minute.

        Off the startup path: a slow or unreachable media server must delay a
        diagnostic page, never the panel itself.
        """
        if not isinstance(app.state.intake_store, IntakeSnapshotReader):
            with contextlib.suppress(Exception):
                await app.state.plugins.run_now("intake_pipeline", trigger="startup")

    app.state.intake_prime_task = asyncio.create_task(_prime_intake())

    async def _nodes_topic() -> Any:
        config = {n["name"]: n for n in app.state.settings_service.nodes_public()}
        out = []
        for state in app.state.scheduler.snapshot():
            row = dict(config.get(state["name"], {}))
            row.update(state)
            out.append(row)
        return out

    async def _members_topic() -> Any:
        """Compact member pulse for the user page's local updater.

        Not a full list payload: the page refetches the current query when
        this snapshot changes, so filters/selection/scroll survive.
        """
        rows = await asyncio.to_thread(app.state.members.list, None, None, None,
                                       None, 5000)
        return member_ops.live_pulse(rows)

    app.state.events = EventStream({
        "nodes": _nodes_topic,
        "dispatch": lambda: asyncio.to_thread(app.state.scheduler.dispatch_log, 20),
        "overview": lambda: asyncio.to_thread(app.state.stats.overview, 30),
        "latest": lambda: emby_latest(12),
        # Must be the *decorated* payload: the live push and the manual
        # refresh have to agree, otherwise the dashboard shows speeds only
        # when you hit refresh and looks frozen the rest of the time.
        "sessions": _sessions_with_speed,
        "pipeline": lambda: asyncio.to_thread(app.state.pipeline.snapshot),
        "tasks": lambda: asyncio.to_thread(app.state.tasks.snapshot),
        "mounts": lambda: asyncio.to_thread(app.state.mounts.snapshot),
        "playback": lambda: asyncio.to_thread(app.state.playback.recent, 30),
        # Served from the cached snapshot, so pushing it costs nothing beyond
        # the collection that already happened on the plugin timer.
        "intake": lambda: asyncio.to_thread(app.state.intake_store.get),
        "members": _members_topic,
    })


@app.on_event("shutdown")
async def _shutdown() -> None:
    """Join background writers before releasing their shared database."""
    tasks = [getattr(app.state, name, None) for name in
             ("usage_task", "probe_task", "intake_prime_task", "restriction_notice_task",
              "audit_retention_task", "lottery_task", "game_center_task", "game_delivery_task")]
    tasks = [task for task in tasks if task is not None]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    # Plugins may send Bot messages and both can write audit rows.
    for name in ("plugins", "telegram"):
        service = getattr(app.state, name, None)
        if service is not None:
            await service.stop()
    db = getattr(app.state, "db", None)
    if db is not None:
        db.close()


STATIC_DIR = FilePath(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/login", include_in_schema=False)
async def login_page(request: Request) -> HTMLResponse:
    if _session_user(request):
        return RedirectResponse("/", status_code=303)
    html = (STATIC_DIR / "login.html").read_text(encoding="utf-8")
    return HTMLResponse(html)


@app.post("/api/auth/login")
async def auth_login(payload: dict[str, Any] = Body(...)) -> JSONResponse:  # noqa: B008
    username = str(payload.get("username") or "")
    password = str(payload.get("password") or "")
    user = await _check_login(username, password)
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="用户名或密码错误")
    response = JSONResponse({"ok": True, "user": user})
    _issue_session(response, user)
    return response


@app.post("/api/auth/logout")
async def auth_logout(request: Request) -> JSONResponse:
    token = (request.cookies.get(SESSION_COOKIE) or "").strip()
    if token and hasattr(app.state, "cache"):
        app.state.cache.delete(f"panelsess:{token}")
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@app.get("/api/whoami", dependencies=[Depends(_auth)])
async def whoami(user: str = Depends(_auth)) -> dict[str, str]:
    return {"user": user}


@app.get("/", include_in_schema=False)
async def root(request: Request,
               credentials: HTTPBasicCredentials | None = Depends(security)) -> HTMLResponse:  # noqa: B008
    user = None
    if credentials is not None:
        user = await _check_login(credentials.username, credentials.password)
    if not user:
        user = _session_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    # Cache-busting: stamp static asset URLs with the deployed commit so a
    # release is visible on the next reload without a forced refresh.
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    try:
        ver = str((await asyncio.to_thread(app.state.updater.version)).get("commit") or "")
    except Exception:  # noqa: BLE001 - version stamping must never break the page
        ver = ""
    if ver:
        for asset in ("app.css", "app.js", "intake.js", "nodepool.js", "ops.js",
                      "members.js", "workspace.js", "workspace.css", "hardglass.css",
                      "dialog.js", "activity_admin.js", "invites.js"):
            html = html.replace(f"/static/{asset}", f"/static/{asset}?v={ver}")
    return HTMLResponse(html)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/stream", dependencies=[Depends(_auth)])
async def event_stream(request: Request, topics: str = "") -> StreamingResponse:
    """Server-sent events: push changes instead of polling every 30s.

    Polling was wrong in both directions -- a stream starting now stayed
    invisible for up to 30s, while an idle panel hammered Emby forever, and
    the periodic re-render wiped whatever the operator was typing.
    """
    wanted = [t.strip() for t in topics.split(",") if t.strip()]
    return StreamingResponse(
        safe_stream(app.state.events.iterate(wanted)),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            # nginx buffers proxied responses by default, which would hold
            # every event until the buffer fills -- i.e. no live updates.
            "X-Accel-Buffering": "no",
        },
    )


def _agent_file(name: str) -> FileResponse:
    """Serve a node-agent file from the single copy in the repo."""
    if name not in {"loadprobe.py", "flowmeter.py", "meterd.py", "stream_rate_proxy.py"}:
        raise HTTPException(404, "agent not found in this deployment")
    for candidate in (
        FilePath(__file__).resolve().parents[2] / "agent" / name,
        FilePath(__file__).resolve().parents[3] / "agent" / name,
    ):
        if candidate.is_file():
            return FileResponse(candidate, media_type="text/x-python")
    raise HTTPException(404, "agent not found in this deployment")


@app.get("/agent/loadprobe.py", include_in_schema=False)
async def agent_loadprobe() -> FileResponse:
    """Serve the node probe agent so the installer can fetch it from here."""
    return _agent_file("loadprobe.py")


@app.get("/agent/flowmeter.py", include_in_schema=False)
async def agent_flowmeter() -> FileResponse:
    raise HTTPException(410, 'Byte-flow collection is retired; update the access-policy agent instead')


@app.get("/agent/meterd.py", include_in_schema=False)
async def agent_meterd() -> FileResponse:
    return _agent_file("meterd.py")


@app.get("/agent/stream_rate_proxy.py", include_in_schema=False)
async def agent_stream_rate_proxy() -> FileResponse:
    return _agent_file("stream_rate_proxy.py")


# ---- settings --------------------------------------------------------------
@app.get("/api/settings", dependencies=[Depends(_auth)])
async def settings_overview() -> dict[str, Any]:
    """Everything the settings page renders, in one round trip."""
    service = app.state.settings_service
    return {
        "mock_mode": settings().mediadeck_mock,
        "emby": service.emby_public(),
        "dispatch": service.dispatch_config(),
        "playback": service.playback_config(),
        "integration": service.integration_public(),
        "membership": service.membership_config(),
        "image_cache": service.image_cache_config(),
        "nodes": service.nodes_public(),
    }


@app.get("/api/settings/emby", dependencies=[Depends(_auth)])
async def settings_emby_get() -> dict[str, Any]:
    return app.state.settings_service.emby_public()


@app.put("/api/settings/emby", dependencies=[Depends(_auth)])
async def settings_emby_save(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:  # noqa: B008
    saved = app.state.settings_service.save_emby(payload)
    # Cached identities, item paths and views belong to the previous server.
    # Invalidate only after persistence succeeds.
    app.state.cache.clear()
    app.state.playback.invalidate()
    return saved


@app.post("/api/settings/emby/test", dependencies=[Depends(_auth)])
async def settings_emby_test(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:  # noqa: B008
    """Validate a connection before saving it, so setup is not trial and error."""
    if settings().mediadeck_mock:
        return await app.state.emby.system_info()
    url, api_key, timeout, verify = app.state.settings_service.resolve_probe_target(payload)
    return await probe_emby(url, api_key, timeout, verify)


@app.get("/api/settings/dispatch", dependencies=[Depends(_auth)])
async def settings_dispatch_get() -> dict[str, Any]:
    return app.state.settings_service.dispatch_config()


@app.put("/api/settings/dispatch", dependencies=[Depends(_auth)])
async def settings_dispatch_save(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:  # noqa: B008
    return app.state.settings_service.save_dispatch(payload)


# ---- streaming nodes -------------------------------------------------------
@app.get("/api/nodes", dependencies=[Depends(_auth)])
async def nodes() -> list[dict[str, Any]]:
    """Live health merged with stored config, so the UI has one source.

    The scheduler knows health; the settings store knows media roots and
    whether a signing key is set. Returning only one of them forces the UI to
    stitch two lists together and get them out of sync.
    """
    config = {n["name"]: n for n in app.state.settings_service.nodes_public()}
    merged = []
    for state in app.state.scheduler.snapshot():
        row = dict(config.get(state["name"], {}))
        row.update(state)
        merged.append(row)
    return merged


@app.post("/api/nodes", dependencies=[Depends(_auth)])
async def create_node(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:  # noqa: B008
    return app.state.settings_service.add_node(payload)


@app.put("/api/nodes/{name}", dependencies=[Depends(_auth)])
async def update_node(name: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:  # noqa: B008
    try:
        return app.state.settings_service.update_node(name, payload)
    except KeyError:
        raise HTTPException(404, "unknown node") from None


@app.delete("/api/nodes/{name}", dependencies=[Depends(_auth)])
async def delete_node(name: str) -> dict[str, bool]:
    try:
        app.state.settings_service.delete_node(name)
    except KeyError:
        raise HTTPException(404, "unknown node") from None
    return {"deleted": True}


@app.post("/api/nodes/{name}/disable", dependencies=[Depends(_auth)])
async def disable_node(name: str) -> dict[str, bool]:
    if not app.state.scheduler.set_disabled(name, True):
        raise HTTPException(404, "unknown node")
    return {"disabled": True}


@app.post("/api/nodes/{name}/enable", dependencies=[Depends(_auth)])
async def enable_node(name: str) -> dict[str, bool]:
    if not app.state.scheduler.set_disabled(name, False):
        raise HTTPException(404, "unknown node")
    return {"disabled": False}


@app.put("/api/nodes/{name}/pool", dependencies=[Depends(_auth)])
async def update_node_pool(name: str, payload: dict[str, Any] = Body(...),  # noqa: B008
                           user: str = Depends(_auth)) -> dict[str, Any]:
    """Edit a node's dispatch parameters, live.

    Applies through the settings service, which reconfigures the running
    scheduler in place -- an operator pulling a node out of rotation during an
    incident cannot be asked to restart the panel to make it take effect.
    """
    try:
        result = app.state.settings_service.update_node_pool(name, payload)
    except KeyError:
        raise HTTPException(404, "unknown node") from None
    changed = result["changed"]
    if changed:
        detail = ", ".join(f"{k}: {v[0]} -> {v[1]}" for k, v in changed.items())
        app.state.members.audit(user, "node.pool", name, detail[:400])
    return {**result["node"], "changed": changed}


@app.get("/api/nodes/pool", dependencies=[Depends(_auth)])
async def node_pool_overview() -> list[dict[str, Any]]:
    """Configured node parameters joined with live probe state.

    One payload rather than two: the page shows configuration and reality side
    by side, and fetching them separately makes them disagree for a moment on
    every refresh.
    """
    config = {n["name"]: n for n in app.state.settings_service.nodes_public()}
    live = {s["name"]: s for s in app.state.scheduler.snapshot()}
    total = sum(float(n.get("capacity") or 0)
                for n in config.values() if n.get("enabled"))
    out = []
    for name, node in config.items():
        state = live.get(name, {})
        capacity = float(node.get("capacity") or 0)
        out.append({
            **node,
            "ok": state.get("ok", False),
            "available": state.get("available", False),
            "active_streams": state.get("active_streams", 0),
            "egress_mbps": state.get("egress_mbps"),
            "egress_status": state.get('egress_status', 'unavailable'),
            "egress_sampled_at": state.get('egress_sampled_at'),
            "egress_time_basis": state.get('egress_time_basis'),
            "egress_window_seconds": state.get('egress_window_seconds'),
            "last_success_ts": state.get('last_success_ts'),
            "utilisation": state.get("utilisation", 0.0),
            "last_probe_ts": state.get("last_probe_ts", 0),
            "manually_disabled": state.get("manually_disabled", False),
            # Share of the fleet this node is expected to carry. Only enabled
            # nodes count, so a disabled node reads 0 rather than inflating
            # the denominator and making every share look too small.
            "share": (round(capacity / total, 4)
                      if total > 0 and node.get("enabled") else 0.0),
        })
    return out


@app.get("/api/nodes/{name}/history", dependencies=[Depends(_auth)])
async def node_history(name: str, limit: int = 240) -> list[dict[str, Any]]:
    try:
        return app.state.scheduler.history(name, limit)
    except KeyError:
        raise HTTPException(404, "unknown node") from None


@app.get("/api/dispatch/log", dependencies=[Depends(_auth)])
async def dispatch_log(limit: int = 100) -> list[dict[str, Any]]:
    return app.state.scheduler.dispatch_log(limit)


@app.get("/api/dispatch/pick", dependencies=[Depends(_auth)])
async def dispatch_pick(path: str = "") -> dict[str, Any]:
    """Dry-run of the 302 target selection (no redirect issued).

    Accepts a path so an operator can verify affinity: the same path must
    keep resolving to the same node while that node stays healthy.
    """
    chosen = app.state.scheduler.pick(record=False, context=path)
    if not chosen:
        raise HTTPException(503, "no available streaming node")
    return {"node": chosen.node.name, "base_url": chosen.node.base_url,
            "utilisation": round(chosen.utilisation(), 3),
            "policy": app.state.scheduler.policy}


@app.get("/stream/{path:path}")
async def stream_redirect(path: str) -> RedirectResponse:
    """The actual 302 edge: redirect a stream request to the chosen node."""
    chosen = app.state.scheduler.pick(context=path)
    if not chosen:
        raise HTTPException(503, "no available streaming node")
    return RedirectResponse(f"{chosen.node.base_url.rstrip('/')}/{path}", status_code=302)


# ---- pipeline --------------------------------------------------------------
@app.get("/api/pipeline", dependencies=[Depends(_auth)])
async def pipeline() -> dict[str, Any]:
    return await asyncio.to_thread(app.state.pipeline.snapshot)


@app.get("/api/intake", dependencies=[Depends(_auth)])
async def intake() -> dict[str, Any]:
    """Last collected intake snapshot, with its age.

    Deliberately serves the cached snapshot rather than collecting on demand:
    the collection walks thousands of files and tails a large log, and this
    page auto-refreshes.
    """
    return await asyncio.to_thread(app.state.intake_store.get)


@app.post("/api/intake/refresh", dependencies=[Depends(_auth)])
async def intake_refresh() -> dict[str, Any]:
    """Collect now, for an operator who will not wait for the next tick."""
    result = await app.state.plugins.run_now("intake_pipeline", trigger="manual")
    return {"ok": bool(result.get("ok", True)), "result": result,
            "snapshot": app.state.intake_store.get()}


# ---- self-update -----------------------------------------------------------
@app.get("/api/update/version", dependencies=[Depends(_auth)])
async def update_version() -> dict[str, Any]:
    return await asyncio.to_thread(app.state.updater.version)


@app.get("/api/update/check", dependencies=[Depends(_auth)])
async def update_check() -> dict[str, Any]:
    return await asyncio.to_thread(app.state.updater.check)


@app.post("/api/update/apply", dependencies=[Depends(_auth)])
async def update_apply(target: str | None = Body(None, embed=True)) -> dict[str, Any]:
    result = await asyncio.to_thread(app.state.updater.update, target)
    if not result.get("started"):
        raise HTTPException(409, result.get("error", "update not started"))
    return result


@app.get("/api/mounts", dependencies=[Depends(_auth)])
async def mounts() -> dict[str, Any]:
    return await asyncio.to_thread(app.state.mounts.snapshot)


# ---- storage (rclone remotes + systemd mounts) -----------------------------
@app.get("/api/storage/remotes", dependencies=[Depends(_auth)])
async def storage_list_remotes() -> list[dict[str, Any]]:
    return await asyncio.to_thread(_storage_call, app.state.storage.list_remotes)


@app.post("/api/storage/remotes", dependencies=[Depends(_auth)])
async def storage_add_remote(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:  # noqa: B008
    return await asyncio.to_thread(
        _storage_call, app.state.storage.add_remote,
        payload.get("name") or "",
        payload.get("type") or "",
        payload.get("options") or {},
    )


@app.delete("/api/storage/remotes/{name}", dependencies=[Depends(_auth)])
async def storage_delete_remote(name: str) -> dict[str, bool]:
    return await asyncio.to_thread(_storage_call, app.state.storage.delete_remote, name)


@app.post("/api/storage/remotes/{name}/test", dependencies=[Depends(_auth)])
async def storage_test_remote(name: str) -> dict[str, Any]:
    return await asyncio.to_thread(_storage_call, app.state.storage.test_remote, name)


@app.get("/api/storage/mounts", dependencies=[Depends(_auth)])
async def storage_list_mounts() -> list[dict[str, Any]]:
    return await asyncio.to_thread(_storage_call, app.state.storage.list_mounts)


@app.post("/api/storage/mounts", dependencies=[Depends(_auth)])
async def storage_create_mount(spec: dict[str, Any] = Body(...)) -> dict[str, Any]:  # noqa: B008
    return await asyncio.to_thread(_storage_call, app.state.storage.create_mount, spec)


@app.post("/api/storage/mounts/{name}/start", dependencies=[Depends(_auth)])
async def storage_start_mount(name: str) -> dict[str, Any]:
    return await asyncio.to_thread(_storage_call, app.state.storage.start_mount, name)


@app.post("/api/storage/mounts/{name}/stop", dependencies=[Depends(_auth)])
async def storage_stop_mount(name: str) -> dict[str, Any]:
    return await asyncio.to_thread(_storage_call, app.state.storage.stop_mount, name)


@app.delete("/api/storage/mounts/{name}", dependencies=[Depends(_auth)])
async def storage_delete_mount(name: str) -> dict[str, bool]:
    return await asyncio.to_thread(_storage_call, app.state.storage.delete_mount, name)


@app.get("/api/tasks", dependencies=[Depends(_auth)])
async def tasks() -> dict[str, Any]:
    return await asyncio.to_thread(app.state.tasks.snapshot)


# ---- import lanes ----------------------------------------------------------
@app.post("/api/imports", dependencies=[Depends(_auth)])
async def imports_submit(
    kind: str = Body(...),
    source_ref: str = Body(...),
    category: str = Body(""),
) -> dict[str, Any]:
    try:
        job_kind = JobKind(kind)
    except ValueError:
        raise HTTPException(422, f"unknown kind: {kind}") from None
    try:
        job = app.state.imports.submit(job_kind, source_ref, category)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return job.to_dict()


@app.get("/api/imports", dependencies=[Depends(_auth)])
async def imports_list(state: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    return [j.to_dict() for j in app.state.imports.list(state, limit)]


@app.get("/api/imports/{job_id}", dependencies=[Depends(_auth)])
async def imports_get(job_id: str) -> dict[str, Any]:
    job = app.state.imports.get(job_id)
    if not job:
        raise HTTPException(404, "unknown job")
    return job.to_dict()


@app.post("/api/imports/{job_id}/cancel", dependencies=[Depends(_auth)])
async def imports_cancel(job_id: str) -> dict[str, bool]:
    if not app.state.imports.cancel(job_id):
        raise HTTPException(409, "job not cancellable")
    return {"cancelled": True}


# ---- playback interception -------------------------------------------------
@app.get("/api/settings/playback", dependencies=[Depends(_auth)])
async def settings_playback_get() -> dict[str, Any]:
    return app.state.settings_service.playback_config()


@app.put("/api/settings/playback", dependencies=[Depends(_auth)])
async def settings_playback_save(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:  # noqa: B008
    saved = app.state.settings_service.save_playback(payload)
    # Path mapping changed -> previously resolved paths may be stale.
    app.state.playback.invalidate()
    return saved


@app.get("/api/playback/log", dependencies=[Depends(_auth)])
async def playback_log(limit: int = 100) -> list[dict[str, Any]]:
    return app.state.playback.recent(limit)


@app.get("/api/playback/preview", dependencies=[Depends(_auth)])
async def playback_preview(item_id: str) -> dict[str, Any]:
    """Dry-run one interception so the operator can confirm path mapping.

    A wrong media-root mapping yields 404s on the node that are painful to
    debug from client logs; this shows the resolved target first.
    """
    decision = await app.state.playback.route(
        item_id, f"emby/Videos/{item_id}/stream.mkv", {"Static": "true"}
    )
    return {
        "redirected": decision.redirected,
        "target": decision.target,
        "reason": decision.reason,
        "node": decision.node,
        "pool": decision.pool,
        "media_path": decision.media_path,
        "signed": decision.signed,
    }


# ---- integration / node provisioning ---------------------------------------
@app.get("/api/settings/integration", dependencies=[Depends(_auth)])
async def settings_integration_get() -> dict[str, Any]:
    # Public view: the TMDB key is a credential and never travels back out.
    return app.state.settings_service.integration_public()


@app.put("/api/settings/integration", dependencies=[Depends(_auth)])
async def settings_integration_save(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:  # noqa: B008
    saved = app.state.settings_service.save_integration(payload)
    app.state.playback.invalidate()
    app.state.cache.drop_prefix("rate:")
    return saved


@app.get("/api/integration/frontend", dependencies=[Depends(_auth)])
async def integration_frontend(response: Response, server: str = "caddy",
                               entry: str = "", origin_fallback: bool = True) -> dict[str, Any]:
    """Reverse-proxy rule that puts the panel on the real playback path.

    Answers "how does my existing Emby domain dispatch to nodes": the operator
    keeps one public Emby hostname and only stream requests reach the panel.
    """
    service = app.state.settings_service
    integration = service.integration_config()
    emby_public = integration["emby_public_url"] or service.emby_config()["url"]
    if entry:
        if server not in ENTRY_SERVERS:
            raise HTTPException(400, "external entries support Caddy or nginx templates")
        registered = next((e for e in integration["external_entries"] if e["id"] == entry), None)
        if registered is None:
            raise HTTPException(404, "entry not found")
        # Explicit admin-only export; ordinary settings never return the key.
        response.headers["Cache-Control"] = "private, no-store"
        return {"server": server, "config": friend_config(
            registered, integration["emby_public_url"], service.nodes(), server)}
    panel_public = integration["panel_public_url"] or "http://127.0.0.1:8300"
    return {
        "server": server,
        "config": emby_frontend_snippet(panel_public, emby_public, server,
                                         service.emby_config()["url"],
                                         origin_fallback=origin_fallback),
    }


@app.post("/api/nodes/{name}/rotate-secret", dependencies=[Depends(_auth)])
async def node_rotate_secret(name: str) -> dict[str, Any]:
    """Issue a new signing key for one node, invalidating its issued links."""
    try:
        return app.state.settings_service.rotate_node_secret(name)
    except KeyError:
        raise HTTPException(404, "unknown node") from None


@app.post("/api/nodes/{name}/rotate-enroll", dependencies=[Depends(_auth)])
async def node_rotate_enroll(name: str) -> dict[str, Any]:
    """Invalidate the current install command; the old one-liner stops working."""
    try:
        app.state.settings_service.rotate_enroll_token(name)
    except KeyError:
        raise HTTPException(404, "unknown node") from None
    return await node_enroll_command(name)


@app.get("/api/nodes/{name}/enroll", dependencies=[Depends(_auth)])
async def node_enroll_command(name: str) -> dict[str, Any]:
    """The single command that turns a bare server into this node.

    Everything the node needs -- Drive identity, media roots, cache, signing
    key -- is already stored against the node, so the operator does not fill
    anything in on the target machine. The installer fetches that config from
    the panel using a one-shot enrollment token.
    """
    service = app.state.settings_service
    node = service.node(name)
    if node is None:
        raise HTTPException(404, "unknown node")
    panel = service.integration_config()["panel_public_url"]
    if not panel:
        raise HTTPException(
            409, "请先在「系统设置 → 接入方式」填写面板对外地址，节点需要用它回连"
        )
    token = service.node_enroll_token(name)
    enrolled = bool(node.first_seen_at)
    return {
        "node": name,
        "command": enroll_command(panel, token),
        "ready": bool(node.pools),
        "enrolled": enrolled,
        "pending": not enrolled,
        "first_seen_at": node.first_seen_at,
        "enrolled_host": node.enrolled_host,
        "warnings": (
            [] if node.pools else ["该节点尚未配置媒体根，安装后无法提供任何文件"]
        ),
    }


@app.get("/api/nodes/{name}/install", dependencies=[Depends(_auth)])
async def node_install_script(name: str) -> dict[str, Any]:
    """Render the installer for review (same content the one-liner fetches)."""
    service = app.state.settings_service
    node = service.node(name)
    if node is None:
        raise HTTPException(404, "unknown node")
    service.node_report_token(node.name)
    node = service.node(name) or node
    panel = service.integration_config()["panel_public_url"] or "http://127.0.0.1:8300"
    return {
        "node": name,
        "signing_enabled": bool(node.sign_secret),
        "script": install_script(node, panel),
    }


# ---- edge traffic ingestion ------------------------------------------------
def _meter_policy_snapshot() -> dict[str, Any]:
    """Access policy only: no byte counters, quota decisions or policy ledger writes."""
    blocked = [user_tag(m['emby_user_id']) for m in app.state.members.list(limit=None)
               if m.get('state') in ('suspended', 'pending', 'expired')]
    return {'snapshot': True, 'rev': int(time.time()), 'blocked_tags': sorted(blocked)}


def _tag_map() -> dict[str, str]:
    """Anonymised link tag -> member id.

    Rebuilt from the member list rather than stored: the tag is a pure
    function of the account id (the same function used when signing a link),
    so a stored copy could only ever drift out of step with it.
    """
    out: dict[str, str] = {}
    for member in app.state.members.list(limit=5000):
        uid = member.get("emby_user_id") or ""
        if uid:
            out[user_tag(uid)] = uid
    return out


def _edge_node_or_401(name: str, request: Request) -> Any:
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    node = app.state.settings_service.node_by_report_token(name, token)
    if node is None:
        raise HTTPException(401, "invalid node report credential")
    return node


@app.get("/api/edge/{name}/cursors", include_in_schema=False)
def edge_cursors(name: str, request: Request) -> dict[str, Any]:
    _edge_node_or_401(name, request)
    return {'ok': True, 'retired': True, 'reason': 'traffic_accounting_retired', 'node': name, 'cursors': []}


@app.post("/api/edge/{name}/report", include_in_schema=False)
def edge_report(name: str, request: Request) -> dict[str, Any]:
    """Acknowledge old reporters without parsing, retaining or accounting their bytes."""
    _edge_node_or_401(name, request)
    return {'ok': True, 'retired': True, 'reason': 'traffic_accounting_retired', 'node': name,
            'accepted': False, 'events': 0, 'bytes': None, 'unknown_bytes': None}


@app.post("/api/edge/{name}/measured", include_in_schema=False)
def edge_measured(name: str, request: Request,
                  payload: dict[str, Any] = Body(...)) -> dict[str, Any]:  # noqa: B008
    """Legacy acknowledgement only; policy remains independent of traffic."""
    _edge_node_or_401(name, request)
    if str(payload.get('node') or name) != name:
        raise HTTPException(422, 'node mismatch')
    policy = _meter_policy_snapshot()
    return {'ok': True, 'retired': True, 'reason': 'traffic_accounting_retired', 'accepted': False,
            'ack': {'boot_id': payload.get('boot_id'), 'seq': payload.get('seq')},
            'policy': policy, 'blocked_tags': policy['blocked_tags'], 'policy_rev': policy['rev']}


@app.get("/api/edge/{name}/policy", include_in_schema=False)
def edge_access_policy(name: str, request: Request) -> dict[str, Any]:
    """Node security snapshot, intentionally independent of byte reporting."""
    _edge_node_or_401(name, request)
    return {'ok': True, 'traffic_tracking': False, 'policy': _meter_policy_snapshot()}


@app.get("/api/metering", dependencies=[Depends(_auth)])
async def metering_status() -> dict[str, Any]:
    return {'retired': True, 'status': 'retired', 'cutover': False, 'totals': None,
            'reason': 'traffic_accounting_retired', 'history_preserved': True}


@app.post("/api/metering/cutover", dependencies=[Depends(_auth)])
async def metering_cutover(payload: dict[str, Any] = Body(...),  # noqa: B008
                           user: str = Depends(_auth)) -> dict[str, Any]:
    raise HTTPException(410, '流量统计与流量配额已停用，历史记录保留')


@app.get("/api/edge/status", dependencies=[Depends(_auth)])
def edge_status(days: int = 30) -> dict[str, Any]:
    return {'retired': True, 'status': 'retired', 'nodes': [], 'unattributed': [], 'history_preserved': True}


@app.post("/api/edge/relink", dependencies=[Depends(_auth)])
async def edge_relink() -> dict[str, int]:
    raise HTTPException(410, '流量上报已退役，不再改写历史归属')


@app.get("/api/nodes/{name}/report-token", dependencies=[Depends(_auth)])
async def node_report_token(name: str, rotate: bool = False) -> dict[str, Any]:
    """Issue (or rotate) the node's traffic-report credential.

    Returned once to the operator who is installing the reporter; it is never
    included in the node list, which is rendered on every settings page load.
    """
    try:
        service = app.state.settings_service
        value = (service.rotate_report_token(name) if rotate
                 else service.node_report_token(name))
    except KeyError:
        raise HTTPException(404, "unknown node") from None
    return {"node": name, "report_token": value}


@app.post("/api/enroll/{token}/report", include_in_schema=False)
async def enroll_report(token: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:  # noqa: B008
    """Public by design: the install token is the credential.

    The node reports the addresses it actually has, so the operator never has
    to type them. A wrong token is indistinguishable from an expired one.
    """
    try:
        return app.state.settings_service.apply_enroll_report(token, payload or {})
    except KeyError:
        raise HTTPException(404, "invalid or expired enrollment token") from None
    except ConfigError as exc:
        raise HTTPException(422, str(exc)) from None


@app.get("/api/enroll/{token}/script", include_in_schema=False)
async def enroll_script(token: str) -> PlainTextResponse:
    """Unauthenticated by design: the enrollment token *is* the credential.

    A bare server has no panel login, so the one-liner cannot use HTTP Basic.
    The token is per node, unguessable, and only yields that node's installer.
    """
    service = app.state.settings_service
    node = service.node_by_enroll_token(token)
    if node is None:
        raise HTTPException(404, "invalid or expired enrollment token")
    service.node_report_token(node.name)
    node = service.node(node.name) or node
    panel = service.integration_config()["panel_public_url"] or "http://127.0.0.1:8300"
    return PlainTextResponse(install_script(node, panel),
                             media_type="text/x-shellscript")


# Switching devices often overlaps the old play by tens of seconds. Refuse at
# once, but sanction and notify only if the overlap outlives this grace.
CONCURRENCY_GRACE_SECONDS = 75.0
_concurrency_checks: dict[tuple[str, str], asyncio.Task[None]] = {}


async def _restrict_concurrency(uid: str, admission: Any) -> None:
    if not getattr(admission, "punishable", False):
        return
    async def confirm():
        # Fresh proof: cancelled if an original occupant left or the refused
        # session has since been admitted.
        return await app.state.streams.confirm_violation(admission)
    async def sanction():
        # A failed sanction must never turn the refused playback into a URL.
        with contextlib.suppress(Exception):
            await app.state.restrictions.apply("concurrency", uid, confirm)
    if CONCURRENCY_GRACE_SECONDS <= 0:
        await sanction()
        return
    key = (uid, str(admission.session_id))
    if key in _concurrency_checks:
        return
    async def later():
        try:
            await asyncio.sleep(CONCURRENCY_GRACE_SECONDS)
            await sanction()
        finally:
            _concurrency_checks.pop(key, None)
    _concurrency_checks[key] = asyncio.create_task(later())


async def _restrict_session_client(uid: str, device: str = "", sid: str = "",
                                   profile: dict[str, str] | None = None) -> None:
    try:
        blocked = await app.state.restrictions.inspect_client(uid, device, sid, profile)
    except Exception:  # noqa: BLE001 - no punishment from ambiguous identity
        raise HTTPException(503, "session client verification unavailable") from None
    if blocked:
        raise HTTPException(403, "session client restricted", headers={"Cache-Control": "private, no-store"})


def _bound_play_session(uid: str, query: dict[str, str], device: str = "") -> str:
    """Session Deck bound to this PlaySessionId when it issued PlaybackInfo.

    Players usually fetch media with only DeviceId and PlaySessionId, while
    Emby can keep several logins for one DeviceId (seen with Hills). The
    issuance binding was resolved with the full client profile, so it names
    the exact session; it is user-scoped and never a caller assertion.
    """
    play_id = query.get("PlaySessionId", query.get("playSessionId", ""))
    if not play_id:
        return ""
    bound = app.state.db.query(
        "SELECT session_id FROM stream_leases WHERE user_id=? AND play_id=?",
        (uid, play_id))
    if len(bound) == 1:
        return str(bound[0]["session_id"])
    if device:
        bound = app.state.db.query(
            "SELECT session_id FROM watch_playbacks WHERE user_id=? AND play_id=? AND device_id=?",
            (uid, play_id, device))
    else:
        bound = app.state.db.query(
            "SELECT session_id FROM watch_playbacks WHERE user_id=? AND play_id=? AND closed_at=0",
            (uid, play_id))
    if len(bound) == 1:
        return str(bound[0]["session_id"])
    return ""


async def _restrict_web_playback(uid: str, request: Request, query: dict[str, str]) -> None:
    service = app.state.restrictions
    if not service.config()["web_play"]["enabled"]:
        return
    device = caller_device(request.headers, query)
    sid = query.get("SessionId", query.get("sessionId", ""))
    profile = caller_session_profile(request.headers, query)
    bound = _bound_play_session(uid, query, device)
    if not device:
        if not bound or (sid and sid != bound):
            raise HTTPException(503, "playback client identity unavailable")
        sid = bound
    elif not sid:
        sid = bound

    async def confirm():
        rows = await app.state.emby.active_sessions_raw()
        matched = matching_sessions(rows, uid, device, sid, profile)
        if len(matched) != 1:
            raise HTTPException(503, "playback client identity unavailable")
        session = matched[0]
        if not is_web_client(session):
            return None
        return {"session_id": str(session["Id"]), "playing": bool(session.get("NowPlayingItem"))}
    try:
        evidence = await confirm()
        if not evidence:
            return
        user = await service.user(uid)
        if not user:
            raise HTTPException(503, "account verification unavailable")
        if service.exempt(uid, user):
            return
        await service.apply("web_play", uid, confirm)
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 - unverifiable identity never authorizes punishment
        raise HTTPException(503, "web playback verification unavailable") from None
    raise HTTPException(403, "web playback restricted", headers={"Cache-Control": "private, no-store"})


@app.post("/api/access/emby-login", include_in_schema=False)
@app.post("/api/access/emby-login/{user_id}", include_in_schema=False)
async def restricted_emby_login(request: Request, user_id: str = "") -> Response:
    query = dict(request.query_params)
    try:
        payload = parse_login_payload(
            await request.body(), request.headers.get("content-type", ""), query
        )
    except ValueError:
        raise HTTPException(400, "invalid authentication body") from None
    # Repeated FAILED passwords from one address get a short, self-expiring
    # block before Emby is asked again. Successful logins are never counted.
    throttle = app.state.login_throttle
    address = client_address(request.client.host if request.client else "")
    account = account_key(str(payload.get("Username") or ""), user_id)
    wait = throttle.retry_after(address, account)
    if wait:
        return JSONResponse({"error": "too many failed logins, try again later"}, status_code=429,
                            headers={"Cache-Control": "private, no-store", "Retry-After": str(wait)})
    try:
        code, data = await login_request(app.state.emby, request.headers,
                                         query, payload, user_id)
    except Exception:  # noqa: BLE001 - do not disclose credential-bearing upstream errors
        raise HTTPException(503, "authentication unavailable") from None
    if code in FAILURE_STATUSES:
        throttle.failure(address, account)
    elif 200 <= code < 300:
        throttle.success(address, account)
    headers = {"Cache-Control": "private, no-store"}
    # A failed password attempt or unauthenticated visit never creates an event.
    if not 200 <= code < 300:
        return JSONResponse(data, status_code=code, headers=headers)
    service = app.state.restrictions
    session = data.get("SessionInfo") or {}
    user = data.get("User") or {}
    uid = str(user.get("Id") or "")
    entry = app.state.whitelist_route.entry(request.headers)
    if entry and entry.whitelist_only:
        if not uid or str(session.get("UserId") or "") != uid:
            refuse(503, "authenticated identity unavailable")
        app.state.whitelist_route.member(uid)
    if service.config()["web_login"]["enabled"] and is_web_client(session):
        if not uid or str(session.get("UserId") or "") != uid:
            raise HTTPException(503, "authenticated identity unavailable", headers=headers)
        try:
            live_user = await service.user(uid)
            if not live_user:
                raise HTTPException(503, "account verification unavailable", headers=headers)
            if service.exempt(uid, live_user):
                return JSONResponse(data, status_code=code, headers=headers)
            async def confirm():
                # Exact authenticated upstream login identity, not body UserId.
                rows = await app.state.emby.active_sessions_raw()
                matched = [s for s in rows if str(s.get("Id") or "") == str(session.get("Id") or "")
                           and str(s.get("UserId") or "") == uid and is_web_client(s)]
                return {"session_id": str(session["Id"]), "playing": bool(matched[0].get("NowPlayingItem"))} if len(matched) == 1 else None
            await service.apply("web_login", uid, confirm)
        except HTTPException:
            raise
        except Exception:  # noqa: BLE001 - fail closed without disclosing credentials
            raise HTTPException(503, "login restriction verification unavailable", headers=headers) from None
        # Never expose the newly issued AccessToken of a denied browser login.
        raise HTTPException(403, "web login restricted", headers=headers)
    await _restrict_session_client(uid, sid=str(session.get("Id") or ""))
    return JSONResponse(data, status_code=code, headers=headers)


def _concurrency_notice_url() -> str:
    return (os.environ.get("MEDIADECK_CONCURRENCY_NOTICE_URL") or "").strip()


def _concurrency_notice_hls_dir() -> str:
    return (os.environ.get("MEDIADECK_CONCURRENCY_NOTICE_HLS_DIR") or "").strip()


def _concurrency_notice_eligible() -> bool:
    cfg = app.state.restrictions.config().get("concurrency") or {}
    return not cfg.get("enabled") or cfg.get("action") == "pause"


def _concurrency_notice_manifest(path: str, method: str) -> Response | None:
    hls_dir = _concurrency_notice_hls_dir()
    if not hls_dir or not _concurrency_notice_eligible():
        return None
    name = "master.m3u8" if path.lower().endswith("/master.m3u8") else "main.m3u8"
    target_file = FilePath(hls_dir) / name
    if not target_file.is_file():
        return None
    text = target_file.read_text(encoding="utf-8")
    return Response(
        content=b"" if method.upper() == "HEAD" else text,
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "private, no-store",
                 "X-Mediadeck-Decision": "over-limit-notice"},
    )


async def _admit_playback(request: Request, item_id: str,
                          query: dict[str, str], *, reserve: bool = True,
                          original_uri: str | None = None) -> str:
    token = caller_token(request.headers, query)
    device = caller_device(request.headers, query)
    headers = {"Cache-Control": "private, no-store"}
    if not token:
        raise HTTPException(401, "playback authentication required", headers=headers)
    entry = app.state.whitelist_route.entry(request.headers)
    if entry and entry.whitelist_only:
        # Direct issuers no longer rely on nginx's separate route-admit call.
        # Keep its strict URI/duplicate-query checks before dict parsing loses
        # ambiguity. Only playback_admit supplies its explicit subrequest URI.
        raw_uri = original_uri if original_uri is not None else (
            request.scope["raw_path"].decode("latin-1") + "?"
            + request.scope["query_string"].decode("latin-1"))
        target(raw_uri)
    strict_uid = (await app.state.whitelist_route.user(request.headers, query)
                  if entry and entry.whitelist_only else None)
    try:
        if strict_uid:
            uid = strict_uid
            permitted = await app.state.emby.verify_item_access(item_id, token)
        else:
            uid, permitted = await asyncio.gather(
                app.state.emby.user_for_token(token, device),
                app.state.emby.verify_item_access(item_id, token))
    except Exception:  # noqa: BLE001 - upstream failure must not issue a URL
        raise HTTPException(503, "playback authentication unavailable", headers=headers) from None
    if not uid or not permitted:
        raise HTTPException(403, "playback access denied", headers=headers)
    await _restrict_web_playback(uid, request, query)
    sid = query.get("SessionId", query.get("sessionId", ""))
    if app.state.restrictions.client_config()["enabled"] and not sid:
        sid = _bound_play_session(uid, query, device)
    await _restrict_session_client(uid, device, sid, caller_session_profile(request.headers, query))
    if not reserve:
        return uid
    play_id = query.get("PlaySessionId", query.get("playSessionId", ""))
    admission = await app.state.streams.inspect(
        uid, device_id=device, token=token,
        session_id=query.get("SessionId", query.get("sessionId", "")),
        play_id=play_id,
        session_profile=caller_session_profile(request.headers, query))
    if not admission.allowed:
        if admission.reason == "over-limit":
            notice_url = _concurrency_notice_url()
            notice_hls = _concurrency_notice_hls_dir()
            eligible = _concurrency_notice_eligible()
            if play_id and (notice_url or notice_hls) and eligible:
                app.state.streams.mark_notice_play(uid, play_id, admission.session_id)
            await _restrict_concurrency(uid, admission)
            extra = ({"X-Mediadeck-Notice-Location": notice_url}
                     if notice_url and eligible else {})
        else:
            extra = {}
        code = 503 if admission.reason in {"sessions-unavailable", "session-unresolved"} else 403
        raise HTTPException(code, "playback admission refused", headers={
            **headers, "X-Mediadeck-Decision": admission.reason, **extra})
    return uid


_VIRTUAL_STREAM_DIR = "/stream"
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_CODEC_EXT_MAP = {
    "subrip": "srt",
    "webvtt": "vtt",
    "pgssub": "sup",
    "dvd_subtitle": "sub",
    "mov_text": "srt",
}


def _clean_leaf_token(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = value.strip()
    if not cleaned or _URL_SCHEME_RE.match(cleaned):
        return ""
    candidate = posixpath.basename(cleaned.replace("\\", "/").rstrip("/"))
    candidate = re.sub(r"[/\\\x00-\x1f\x7f:?*\"<>|#]+", "_", candidate).strip(" .")
    return "" if candidate in ("", ".", "..") else candidate


def _sanitize_virtual_leaf(raw_path: Any, fallback_name: Any = "", container: Any = "") -> str:
    """Extract or synthesize a safe filename without leaking server directories or URLs."""
    leaf = _clean_leaf_token(raw_path)
    if not leaf:
        stem = _clean_leaf_token(fallback_name) or "media"
        raw_ext = str(container or "").split(",")[0].strip().lower()
        raw_ext = _CODEC_EXT_MAP.get(raw_ext, raw_ext)
        ext = re.sub(r"[^a-z0-9]+", "", raw_ext)
        leaf = f"{stem}.{ext}" if ext and not stem.lower().endswith(f".{ext}") else stem
    return leaf


def _redact_playback_paths(data: Any) -> Any:
    """Replace internal filesystem paths with safe virtual filenames for client compatibility."""
    if os.environ.get("MEDIADECK_REDACT_PLAYBACK_PATHS", "1").strip() == "0":
        return data
    if not isinstance(data, dict):
        return data
    sources = data.get("MediaSources")
    if not isinstance(sources, list):
        return data
    out = dict(data)
    clean_sources = []
    used_source_paths: set[str] = set()
    for idx, src in enumerate(sources, start=1):
        if not isinstance(src, dict):
            clean_sources.append(src)
            continue
        s_copy = dict(src)
        leaf = _sanitize_virtual_leaf(
            s_copy.get("Path"),
            s_copy.get("Name") or s_copy.get("Id") or f"source_{idx}",
            s_copy.get("Container"),
        )
        vdir = _VIRTUAL_STREAM_DIR
        vpath = f"{vdir}/{leaf}"
        if vpath in used_source_paths:
            suffix = 2
            while f"{_VIRTUAL_STREAM_DIR}_{suffix}/{leaf}" in used_source_paths:
                suffix += 1
            vdir = f"{_VIRTUAL_STREAM_DIR}_{suffix}"
            vpath = f"{vdir}/{leaf}"
        used_source_paths.add(vpath)
        s_copy["Path"] = vpath

        streams = s_copy.get("MediaStreams")
        if isinstance(streams, list):
            clean_streams = []
            for st in streams:
                if not isinstance(st, dict):
                    clean_streams.append(st)
                    continue
                if st.get("Path") is not None:
                    st_copy = dict(st)
                    sub_leaf = _sanitize_virtual_leaf(
                        st.get("Path"),
                        st.get("Title") or st.get("Language") or "subtitle",
                        st.get("Codec"),
                    )
                    st_copy["Path"] = f"{vdir}/{sub_leaf}"
                    clean_streams.append(st_copy)
                elif "Path" in st:
                    clean_streams.append({k: v for k, v in st.items() if k != "Path"})
                else:
                    clean_streams.append(st)
            s_copy["MediaStreams"] = clean_streams
        clean_sources.append(s_copy)
    out["MediaSources"] = clean_sources
    return out


@app.api_route("/api/playback/info/{item_id}", methods=["GET", "HEAD", "POST"], include_in_schema=False)
async def playback_info_proxy(item_id: str, request: Request) -> Response:
    query = dict(request.query_params)
    payload = None
    if request.method == "POST" and (await request.body()).strip():
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(400, "invalid PlaybackInfo JSON") from None
        if not isinstance(payload, dict):
            raise HTTPException(400, "PlaybackInfo body must be an object")
    uid = await _admit_playback(request, item_id, query, reserve=False)
    device = caller_device(request.headers, query)
    session_profile = caller_session_profile(request.headers, query)
    async def issue():
        code, data = await app.state.emby.playback_info(item_id, request.method,
                                                       dict(request.headers), query, payload)
        entry = app.state.whitelist_route.entry(request.headers)
        if entry and entry.whitelist_only and 200 <= code < 300:
            data = app.state.whitelist_route.decorate(
                entry, uid, item_id, data, caller_token(request.headers, query))
        return code, data
    try:
        admission, code, data = await app.state.streams.issue_info(
            uid, device, query.get("SessionId", query.get("sessionId", "")), issue,
            session_profile=session_profile, item_id=item_id)
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 - never return a partially checked URL
        raise HTTPException(503, "PlaybackInfo unavailable") from None
    if not admission.allowed:
        status = 503 if admission.reason in {"sessions-unavailable", "session-unresolved"} else 403
        raise HTTPException(status, "playback admission refused", headers={
            "Cache-Control": "private, no-store", "X-Mediadeck-Decision": admission.reason})
    return JSONResponse(_redact_playback_paths(data), status_code=code, headers={"Cache-Control": "private, no-store"})


@app.post("/api/access/route-login", include_in_schema=False)
@app.post("/api/access/route-login/{user_id}", include_in_schema=False)
async def whitelist_route_login(request: Request, user_id: str = "") -> Response:
    app.state.whitelist_route.entry(request.headers, required=True)
    return await restricted_emby_login(request, user_id)


@app.get("/api/access/route-admit", include_in_schema=False)
async def whitelist_route_admit(request: Request) -> Response:
    guard = app.state.whitelist_route
    entry = guard.entry(request.headers, required=True)
    path, query = target(request.headers.get("x-original-uri", ""))
    method = request.headers.get("x-original-method", "")
    if public_bootstrap(path, method) and request.headers.get("upgrade", "").lower() != "websocket":
        return Response(status_code=204, headers=NO_STORE)
    uid = await guard.user(request.headers, query)
    media = MEDIA.fullmatch(path)
    if media and PLAYBACK.fullmatch(media[2]):
        direct = (bool(ISSUER.fullmatch(media[2])) and
                  (media[2].lower().startswith("original") or
                   query_value(query, "Static").lower() in ("true", "1")))
        if not direct:
            claims = guard.claims(entry, uid, path, query)
            if claims["kind"] != "gd":
                refuse()
        await _admit_playback(request, media[1], query)
    return Response(status_code=204, headers=NO_STORE)


@app.get("/api/access/route-file-admit", include_in_schema=False)
async def whitelist_route_file_admit(request: Request) -> Response:
    guard = app.state.whitelist_route
    guard.entry(request.headers, required=True)
    if request.headers.get("x-original-method", "") not in ("GET", "HEAD"):
        refuse()
    guard.file_user(request.headers.get("x-original-uri", ""))
    return Response(status_code=204, headers=NO_STORE)


@app.api_route("/api/access/route-manifest", methods=["GET", "HEAD"], include_in_schema=False)
async def whitelist_route_manifest(request: Request) -> Response:
    guard = app.state.whitelist_route
    entry = guard.entry(request.headers, required=True)
    original = request.headers.get("x-original-uri", "")
    path, query = target(original)
    if not path.lower().endswith(".m3u8"):
        refuse()
    uid = await guard.user(request.headers, query)
    claims = guard.claims(entry, uid, path, query)
    if claims["kind"] != "gd":
        official = app.state.settings_service.integration_config()["emby_public_url"].rstrip("/")
        query = {k: v for k, v in query.items() if k.lower() != CAP_ARG}
        return RedirectResponse(official + path + "?" + urlencode(query), status_code=307, headers=NO_STORE)
    try:
        await _admit_playback(request, claims["item"], query)
    except HTTPException as exc:
        if exc.status_code == 403 and (exc.headers or {}).get("X-Mediadeck-Decision") == "over-limit":
            notice = _concurrency_notice_manifest(path, request.method)
            if notice is not None:
                return notice
        raise
    try:
        code, text = await app.state.emby.playback_manifest(path, request.headers, query)
        if code != 200:
            return Response(status_code=code, headers=NO_STORE)
        text = guard.rewrite_playlist(entry, uid, original, text,
                                      caller_token(request.headers, query))
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 - do not disclose credential-bearing upstream errors
        refuse(503, "manifest unavailable")
    return Response(content=b"" if request.method == "HEAD" else text,
                    media_type="application/vnd.apple.mpegurl", headers=NO_STORE)


@app.api_route("/api/access/route-download", methods=["GET", "HEAD"], include_in_schema=False)
async def whitelist_route_download(request: Request) -> Response:
    """Decide the media hop, never transport a download body through Deck."""
    guard = app.state.whitelist_route
    guard.entry(request.headers, required=True)
    original = request.headers.get("x-original-uri", "")
    path, query = target(original)
    match = re.fullmatch(r"/(?:emby/)?Items/([^/]+)/(Download|File)", path, re.IGNORECASE)
    if not match:
        refuse()
    await guard.user(request.headers, query)
    token = caller_token(request.headers, query)
    try:
        sources = await app.state.emby.media_sources_for_token(match[1], token)
    except Exception:  # noqa: BLE001 - unverifiable source must never transport video
        refuse(503, "download source unavailable")
    sid = query_value(query, "MediaSourceId")
    selected = next((source for source in sources if str(source.get("Id")) == sid), None) if sid else sources[0]
    if not selected:
        refuse()
    # Guard both default and requested editions: Emby versions differ in
    # whether the Download/File endpoint honors MediaSourceId.
    kinds = {guard.source_kind(match[1], sources[0]), guard.source_kind(match[1], selected)}
    if "short" in kinds:
        refuse(409, "short drama download/origin fallback is not supported; use direct HLS playback")
    if "mobile" in kinds:
        official = app.state.settings_service.integration_config()["emby_public_url"].rstrip("/")
        query = {k: v for k, v in query.items() if k.lower() not in (CAP_ARG, "api_key", "apikey")}
        query["api_key"] = token
        return RedirectResponse(official + path + "?" + urlencode(query), status_code=307, headers=NO_STORE)
    return Response(status_code=418, headers=NO_STORE)  # nginx named, fixed Emby hop


@app.get("/api/playback/admit", include_in_schema=False)
async def playback_admit(request: Request) -> Response:
    """nginx auth_request endpoint: validates the CALLER, never a proxy assertion.

    Only the internal nginx subrequest should be exposed at the media entrance.
    There is deliberately no admin credential or trusted UserId header here.
    """
    original = urlsplit(request.headers.get("x-original-uri", ""))
    if re.fullmatch(r"/(?:emby/)?Items/([^/]+)/PlaybackInfo", original.path, re.IGNORECASE):
        match = re.fullmatch(r"/(?:emby/)?Items/([^/]+)/PlaybackInfo", original.path, re.IGNORECASE)
        assert match is not None
        await _admit_playback(request, match[1], dict(parse_qsl(original.query)),
                              reserve=False,
                              original_uri=request.headers.get("x-original-uri", ""))
        return Response(status_code=204, headers={"Cache-Control": "private, no-store"})
    match = re.fullmatch(r"/(?:emby/)?(?:Items|Videos|Audio)/([^/]+)/.+",
                         original.path, re.IGNORECASE)
    if not match:
        raise HTTPException(403, "unsupported playback path")
    await _admit_playback(request, match[1], dict(parse_qsl(original.query)),
                          original_uri=request.headers.get("x-original-uri", ""))
    return Response(status_code=204, headers={"Cache-Control": "private, no-store"})


@app.api_route("/api/playback/manifest", methods=["GET", "HEAD"], include_in_schema=False)
async def playback_manifest(request: Request) -> Response:
    """HLS manifest admission with optional over-limit notice playlist fallback."""
    original = request.headers.get("x-original-uri", "")
    parsed = urlsplit(original)
    match = re.fullmatch(r"/(?:emby/)?(?:Videos|Audio)/([^/]+)/.+\.m3u8",
                         parsed.path, re.IGNORECASE)
    if not match:
        raise HTTPException(403, "unsupported manifest path")
    query = dict(parse_qsl(parsed.query))
    try:
        await _admit_playback(request, match[1], query, original_uri=original)
    except HTTPException as exc:
        if exc.status_code == 403 and (exc.headers or {}).get("X-Mediadeck-Decision") == "over-limit":
            notice = _concurrency_notice_manifest(parsed.path, request.method)
            if notice is not None:
                return notice
        raise
    try:
        code, text = await app.state.emby.playback_manifest(parsed.path, request.headers, query)
    except Exception:  # noqa: BLE001 - upstream failure must not expose credentials
        raise HTTPException(503, "manifest unavailable") from None
    if code != 200:
        return Response(status_code=code, headers={"Cache-Control": "private, no-store"})
    return Response(content=b"" if request.method == "HEAD" else text,
                    media_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "private, no-store"})




async def _playback_report_payload(request: Request) -> dict[str, Any]:
    # Native clients also send JSON as text/plain (accepted by Emby). Do not
    # let FastAPI's Content-Type-dependent Body validation reject those reports.
    raw = await request.body()
    if not raw.strip():
        return {key: request.query_params[key] for key in
                ("SessionId", "PlaySessionId", "ItemId") if key in request.query_params}
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(400, "invalid playback report JSON") from None
    if not isinstance(payload, dict):
        raise HTTPException(400, "playback report must be an object")
    return payload


async def _playback_report_user(request: Request, token: str, device: str) -> str:
    # A restricted entry must use the same personal-owner proof as admission.
    # The legacy DeviceId lookup can reject an otherwise unique personal owner
    # when Emby also returns an ownerless discovery row for that device.
    guard = app.state.whitelist_route
    entry = guard.entry(request.headers)
    if entry is not None and entry.whitelist_only:
        return await guard.user(request.headers, dict(request.query_params))
    uid = await app.state.emby.user_for_token(token, device) if token else None
    if not uid:
        raise HTTPException(401, "playback authentication required")
    return uid


@app.post("/api/playback/started", include_in_schema=False)
@app.post("/api/playback/progress", include_in_schema=False)
async def playback_activity(request: Request) -> Response:
    payload = await _playback_report_payload(request)
    received_at = time.time()
    query = dict(request.query_params)
    token = caller_token(request.headers, query)
    device = caller_device(request.headers, query)
    if not token:
        raise HTTPException(401, "playback authentication required")
    try:
        uid = await _playback_report_user(request, token, device)
        if app.state.streams.is_notice_report(uid, device, payload):
            return Response(status_code=204, headers={"Cache-Control": "private, no-store"})
        event = "progress" if request.url.path.endswith("/progress") else "started"
        async def issue():
            return await app.state.emby.report_playback(event, dict(request.headers), query, payload)
        code = await app.state.streams.report_activity(uid, payload, issue)
        if 200 <= code < 300:
            if event == 'started':
                await app.state.usage.playback_report(uid, device, payload, stopped=False)
            else:
                await app.state.usage.playback_progress(uid, device, payload, received_at=received_at)
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 - failed delivery cannot observe a play
        raise HTTPException(503, "playback report unavailable") from None
    return Response(status_code=code, headers={"Cache-Control": "private, no-store"})


@app.post("/api/playback/stopped", include_in_schema=False)
async def playback_stopped(request: Request) -> Response:
    payload = await _playback_report_payload(request)
    token = caller_token(request.headers, dict(request.query_params))
    device = caller_device(request.headers, dict(request.query_params))
    if not token:
        raise HTTPException(401, "playback authentication required")
    try:
        uid = await _playback_report_user(request, token, device)
        if app.state.streams.is_notice_report(uid, device, payload):
            return Response(status_code=204, headers={"Cache-Control": "private, no-store"})
        code = await app.state.streams.report_stopped(uid, device, token, payload)
        if 200 <= code < 300:
            await app.state.usage.playback_report(uid, device, payload, stopped=True)
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 - do not release a lease on uncertain delivery
        raise HTTPException(503, "playback report unavailable") from None
    return Response(status_code=code, headers={"Cache-Control": "private, no-store"})


async def emby_video_stream(item_id: str, rest: str, request: Request) -> RedirectResponse:
    """Emby-compatible stream edge.

    A reverse proxy sends real client playback here, so this endpoint is
    public by necessity -- and therefore must not weaken Emby's own auth.
    The caller's Emby token is verified against Emby before any signed node
    URL is issued; otherwise the panel would become a way to fetch media
    without logging in at all.

    Authentication/admission failures are refused before routing. Routing-only
    fallback (for an admitted caller) retains the existing origin behavior.
    """
    query = dict(request.query_params)
    entry = identify_entry(request.headers,
                           app.state.settings_service.integration_config()["external_entries"])
    response_headers = {"Cache-Control": "private, no-store",
                        "Vary": "X-Mediadeck-Entry, X-Mediadeck-Entry-Key"}

    # Access rules run before routing. They decide whether this caller may be
    # handed a signed node URL at all; refusing here rather than after routing
    # means a denied request never causes a node to be selected or a signature
    # to be minted.
    verdict = app.state.access.evaluate(
        user_agent=request.headers.get("user-agent", ""),
        remote_ip=request.client.host if request.client else "",
    )
    if not verdict["allowed"]:
        with contextlib.suppress(Exception):
            app.state.access.record_block(
                username="",
                user_agent=request.headers.get("user-agent", ""),
                remote_ip=request.client.host if request.client else "",
                reason=verdict["reason"], rule_id=verdict["rule_id"],
                item_id=item_id)
        raise HTTPException(403, "access denied by rule", headers=response_headers)

    token = caller_token(request.headers, query)
    device = caller_device(request.headers, query)
    try:
        await _admit_playback(request, item_id, query)
    except HTTPException as exc:
        notice_url = _concurrency_notice_url()
        if (exc.status_code == 403
                and (exc.headers or {}).get("X-Mediadeck-Decision") == "over-limit"
                and notice_url and _concurrency_notice_eligible()):
            return RedirectResponse(notice_url, status_code=302, headers={
                **response_headers, "X-Mediadeck-Decision": "over-limit-notice"})
        raise

    # Preserve the exact incoming path: the fallback URL must point back at the
    # same Emby endpoint the client actually asked for, not a normalised guess.
    decision = await app.state.playback.route(
        item_id, request.url.path.lstrip("/"), query,
        caller_token=token,
        caller_device=device,
        require_auth=True,
        cache_scope=entry.cache_scope if entry else "direct",
        only_node=entry.node if entry and entry.pinned else "",
    )

    # Capacity/storage loss is an outage, not authorization to stream from
    # the origin. Keep the admitted failure diagnostic and never leak nginx's
    # internal fallback sentinel to players.
    if not decision.redirected and decision.reason.startswith("short-"):
        return Response(status_code=409 if decision.reason == "short-unsupported-mode" else 503,
                        headers={**response_headers, "X-Mediadeck-Decision": decision.reason})
    if not decision.redirected and (
        decision.reason == "no-capable-node"
        or request.headers.get("x-mediadeck-origin-fallback") == "off"
    ):
        return Response(status_code=503, headers={
            **response_headers,
            "X-Mediadeck-Fallback": decision.reason,
            "Retry-After": "15",
        })

    # Behind a front-door proxy, a "go to Emby instead" answer must not be a
    # redirect: the proxy matches that URL too, sends it back here, and the
    # client loops forever -- turning fail-open into total failure. Answer 204
    # instead so the proxy serves the origin itself and the client never sees
    # the extra hop. Standalone callers still get the plain redirect.
    if not decision.redirected and request.headers.get("x-mediadeck-proxy"):
        # nginx error_page can intercept 418; keep the existing 204 contract
        # for other front doors. Both serve fallback without a redirect loop.
        fallback_status = 418 if request.headers["x-mediadeck-proxy"] == "nginx" else 204
        return Response(status_code=fallback_status, headers={
            **response_headers,
            "X-Mediadeck-Fallback": decision.reason,
        })

    if not decision.target:
        raise HTTPException(409, "Emby origin not configured", headers=response_headers)
    if decision.redirected and entry and decision.reason != "short-direct":
        decision.target = entry_target(decision.target, decision.node or "", entry)
    return RedirectResponse(decision.target, status_code=302, headers={
        **response_headers,
        "X-Mediadeck-Node": decision.node or "",
        "X-Mediadeck-Decision": decision.reason,
    })


# Real client traffic uses several shapes for this path. Observed in this
# deployment's Emby log: /emby/videos/<id>/original.mkv (lowercase, by far the
# most common), /Videos/<id>/stream (no /emby prefix) and mixed casings.
# Starlette routes are case-sensitive, so registering only one shape means real
# playback silently never reaches the panel and dispatch appears to do nothing.
for _prefix in ("/emby/Videos", "/emby/videos", "/Videos", "/videos"):
    app.api_route(_prefix + "/{item_id}/{rest:path}", methods=["GET", "HEAD"],
                  include_in_schema=False)(
        emby_video_stream
    )


# ---- emby ------------------------------------------------------------------
@app.get("/api/emby/users", dependencies=[Depends(_auth)])
async def emby_users() -> list[dict[str, Any]]:
    return await app.state.emby.list_users()


@app.get("/api/emby/libraries", dependencies=[Depends(_auth)])
async def emby_libraries() -> list[dict[str, Any]]:
    # One item-count query per library makes this the slowest view in the
    # panel; pages auto-refresh, so cache it instead of re-running per render.
    return await app.state.cache.resolve(
        "emby:libraries", app.state.emby.libraries, ttl=120
    )


@app.get("/api/emby/latest", dependencies=[Depends(_auth)])
async def emby_latest(limit: int = 12) -> list[dict[str, Any]]:
    """Recently added titles for the dashboard poster wall.

    Cached for a minute: the dashboard auto-refreshes every 30s, and "what was
    added today" does not change between two consecutive renders. The artwork
    itself is served by the cached-image route, so a warm wall costs Emby
    nothing beyond this one list query.
    """
    limit = max(1, min(limit, 24))
    return await app.state.cache.resolve(
        f"emby:latest:{limit}",
        lambda: app.state.emby.latest_items(limit),
        ttl=60,
    )


async def _sessions_with_speed() -> list[dict[str, Any]]:
    """Live playback sessions; no user/network byte-rate observation."""
    sessions = await app.state.cache.resolve('emby:sessions', app.state.emby.active_sessions, ttl=5)
    return [{k: v for k, v in session.items() if not k.startswith('Speed')} for session in sessions]


@app.get("/api/emby/sessions", dependencies=[Depends(_auth)])
async def emby_sessions() -> list[dict[str, Any]]:
    return await _sessions_with_speed()


@app.post("/api/emby/users", dependencies=[Depends(_auth)])
async def emby_create_user(name: str = Body(..., embed=True, min_length=1, max_length=60)) -> dict[str, Any]:
    return await app.state.emby.create_user(name)


@app.post("/api/emby/users/{user_id}/disable", dependencies=[Depends(_auth)])
async def emby_disable_user(user_id: str, payload: dict[str, Any] = Body(default={}),  # noqa: B008
                            user: str = Depends(_auth)) -> dict[str, Any]:
    return await _manual_account_action(user_id, "disable", payload, user)


@app.post("/api/emby/users/{user_id}/enable", dependencies=[Depends(_auth)])
async def emby_enable_user(user_id: str, payload: dict[str, Any] = Body(default={}),  # noqa: B008
                           user: str = Depends(_auth)) -> dict[str, Any]:
    return await _manual_account_action(user_id, "enable", payload, user)


@app.post("/api/emby/users/{user_id}/password", dependencies=[Depends(_auth)])
async def emby_set_password(user_id: str, new_password: str = Body(..., embed=True, min_length=6)) -> dict[str, bool]:
    if not await app.state.emby.set_user_password(user_id, new_password):
        raise HTTPException(404, "unknown user")
    app.state.cache.drop_prefix("panelauth:")
    if hasattr(app.state, "member_devices"):
        app.state.member_devices.invalidate()
        with contextlib.suppress(Exception):
            await app.state.member_devices.prune_inactive_for_user(user_id)
    return {"ok": True}


@app.post("/api/emby/users/{user_id}/policy", dependencies=[Depends(_auth)])
async def emby_apply_policy(user_id: str, policy: dict[str, Any] = Body(...),  # noqa: B008
                            user: str = Depends(_auth)) -> dict[str, Any]:
    allowed = {"IsDisabled", "EnableRemoteAccess", "SimultaneousStreamLimit",
               "RemoteClientBitrateLimit", "InvalidLoginAttemptCount",
               "IsHidden", "EnableLiveTvAccess", "EnableContentDownloading"}
    patch = {k: v for k, v in policy.items() if k in allowed}
    if not patch:
        raise HTTPException(422, "no allowed policy fields in body")
    if "IsDisabled" in patch:
        if not isinstance(patch["IsDisabled"], bool):
            raise HTTPException(422, "IsDisabled 必须是布尔值")
        if len(patch) != 1:
            raise HTTPException(422, "禁用操作请与其他策略修改分开提交")
        return await _manual_account_action(user_id, "disable" if patch["IsDisabled"] else "enable", {}, user)
    if not await app.state.emby.apply_policy(user_id, patch):
        raise HTTPException(404, "unknown user")
    return {"ok": True}


async def _reissue_rate_caps(
    *,
    user_id: str | None = None,
    group_id: str | None = None,
    reason: str = "",
    enforce: bool | None = None,
    kick: bool = True,
    report_failures: bool = False,
) -> dict[str, Any]:
    """Drop cached signatures and stop playback so a new cap is picked up.

    The signed URL carries ``r=`` for up to six hours. Changing the number in
    the panel does nothing until the client asks for a new URL, which is why
    a 15 MB/s save looked ignored: every in-flight link was still ``r=0``.
    """
    app.state.cache.drop_prefix("rate:")
    if enforce is None:
        enforce = bool(
            app.state.settings_service.membership_config().get(
                "enforcement_enabled"))
    uids: set[str] = set()
    if user_id:
        uids.add(str(user_id))
    elif group_id:
        for member in app.state.members.list(group_id=group_id, limit=5000):
            overrides = member.get("overrides") or {}
            if "bandwidth_limit_kbps" in overrides:
                continue
            uid = member.get("emby_user_id")
            if uid:
                uids.add(str(uid))
    errors = []
    if enforce:
        for uid in uids:
            try:
                result = await app.state.enforcement.enforce_now(uid, reason)
                if result.get('ok') is False or result.get('remote_ok') is False:
                    errors.append({'target': uid, 'stage': 'enforce', 'error': '远端策略未确认', 'retryable': True})
            except Exception:  # noqa: BLE001 - preserve committed local edits and report remote uncertainty
                errors.append({'target': uid, 'stage': 'enforce', 'error': '远端策略未确认', 'retryable': True})
    if kick and uids:
        try:
            if report_failures:
                await app.state.enforcement.terminate_users(uids, reason, strict=True)
            else:
                await app.state.enforcement.terminate_users(uids, reason)
        except Exception:  # noqa: BLE001 - the local change has already committed
            errors.append({'target': user_id or group_id or '', 'stage': 'terminate',
                           'error': '旧播放会话终止未确认', 'retryable': True})
    return member_ops.action_result(
        local_ok=True, remote_ok=(not errors) if uids and (enforce or kick) else None,
        errors=errors, error=errors[0]['error'] if errors else '', retryable=bool(errors))


async def _telegram_member_changed(user_id: str, previous_bandwidth: int | None) -> dict[str, Any]:
    try:
        return await _apply_telegram_member_change(user_id, previous_bandwidth)
    finally:
        _invalidate_member_snapshot()


async def _apply_telegram_member_change(user_id: str, previous_bandwidth: int | None) -> dict[str, Any]:
    """Bot's committed entitlement change uses the same policy/rate rules as Web."""
    member = app.state.members.get(user_id)
    if not member:
        return member_ops.action_result(local_ok=True, remote_ok=False,
                                        error='本地成员状态已变化', retryable=True)
    enabled = bool(app.state.settings_service.membership_config().get('enforcement_enabled'))
    if member.get('bandwidth_limit_kbps') != previous_bandwidth:
        return await _reissue_rate_caps(user_id=user_id, reason='Telegram 成员限速已更新',
                                       enforce=enabled, kick=True, report_failures=True)
    if enabled:
        return await app.state.enforcement.enforce_now(user_id, 'Telegram 成员权益已更新')
    return member_ops.action_result(local_ok=True, remote_ok=None)


async def _inventory_expired_effects(user_id: str, kinds: set[str]) -> dict[str, Any]:
    """Use the existing actual cap reissue path, including old signed URLs."""
    try:
        enabled = bool(app.state.settings_service.membership_config().get('enforcement_enabled'))
        if 'whitelist_card' in kinds:
            return await _telegram_member_changed(user_id, None)
        if 'bandwidth_card' in kinds:
            return await _reissue_rate_caps(user_id=user_id,reason='带宽道具已独立到期',
                                           enforce=enabled,kick=True,report_failures=True)
        if enabled:
            return await app.state.enforcement.enforce_now(user_id,'同播道具已独立到期')
        return {'ok': True, 'remote_ok': None}
    finally:
        _invalidate_member_snapshot()


# ---- user groups -----------------------------------------------------------
@app.get("/api/groups", dependencies=[Depends(_auth)])
async def groups_list() -> list[dict[str, Any]]:
    return await asyncio.to_thread(app.state.groups.list)


@app.post("/api/groups", dependencies=[Depends(_auth)])
async def groups_create(payload: dict[str, Any] = Body(...),  # noqa: B008
                        user: str = Depends(_auth)) -> dict[str, Any]:
    group = app.state.groups.create(payload)
    app.state.members.audit(user, "group.create", group["id"], group["name"])
    return group


@app.put("/api/groups/{group_id}", dependencies=[Depends(_auth)])
async def groups_update(group_id: str, payload: dict[str, Any] = Body(...),  # noqa: B008
                        user: str = Depends(_auth)) -> dict[str, Any]:
    before = app.state.groups.get(group_id) or {}
    group = app.state.groups.update(group_id, payload)
    app.state.members.audit(user, "group.update", group_id, group["name"])
    if before.get("bandwidth_limit_kbps") != group.get("bandwidth_limit_kbps"):
        await _reissue_rate_caps(
            group_id=group_id, reason="用户组限速已更新")
    return group


@app.delete("/api/groups/{group_id}", dependencies=[Depends(_auth)])
async def groups_delete(group_id: str, user: str = Depends(_auth)) -> dict[str, bool]:
    app.state.groups.delete(group_id)
    app.state.members.audit(user, "group.delete", group_id)
    return {"deleted": True}


# ---- members ---------------------------------------------------------------
def _invalidate_member_snapshot() -> None:
    # Versioning also disarms a read already in flight when a write completes.
    app.state.member_snapshot_revision += 1
    app.state.cache.delete('members:emby')


async def _member_emby_snapshot() -> tuple[dict[str, Any] | None, str | None]:
    """Share a short-lived upstream observation across pages and SSE clients.

    Local member data is never cached. Audited changes invalidate the remote
    snapshot; TTL also observes changes made directly in Emby. A failed refresh
    reports unknown rather than recycling stale presence/policy as fact.
    """
    revision = await asyncio.to_thread(
        app.state.db.one, "SELECT MAX(id) AS id FROM audit_log WHERE "
        "action LIKE 'member.%' OR action LIKE 'group.%' OR action LIKE 'enforce.%' "
        "OR action='telegram.prouser' OR action LIKE 'restriction.%'")
    version = (id(app.state.emby), revision['id'], app.state.member_snapshot_revision)
    async with app.state.member_snapshot_lock:
        cached = app.state.cache.get('members:emby')
        if cached is not None and cached[0] == version:
            return cached[1]
        try:
            users = {u['Id']: u for u in await app.state.emby.list_users()}
            value = (users, None)
        except Exception as exc:  # noqa: BLE001 - a failed upstream is optional
            value = (None, member_ops.redact(exc))
        app.state.cache.set('members:emby', (version, value), ttl=5 if value[1] else 30)
        return value


@app.middleware('http')
async def _invalidate_member_observation(request: Request, call_next):
    # Also invalidate direct Emby writes, including partial remote failures.
    changing = request.method in ('POST', 'PUT', 'PATCH', 'DELETE') and request.url.path.startswith(
        ('/api/members', '/api/groups', '/api/emby/users', '/api/enforcement'))
    try:
        return await call_next(request)
    finally:
        if changing and hasattr(app.state, 'cache'):
            _invalidate_member_snapshot()


@app.get("/api/members", dependencies=[Depends(_auth)])
async def members_list(status: str | None = None, group_id: str | None = None,
                       role: str | None = None, search: str | None = None,
                       limit: int = 500, register_via: str | None = None,
                       inviter_id: str | None = None,
                       page: int | None = None, page_size: int | None = None,
                       offset: int | None = None, sort: str | None = None,
                       order: str | None = None, tg: str | None = None,
                       expiring: str | None = None,
                       emby_status: str | None = None,
                       sync_status: str | None = None,
                       activity: str | None = None) -> dict[str, Any]:
    """Members plus the Emby accounts that are not enrolled yet.

    Showing both in one payload is deliberate: the operator needs to see who is
    *not* being metered, which is exactly the population that costs money
    silently. unmanaged is computed against every member id, not the current
    page, so pagination cannot mis-label an enrolled account as unmanaged.
    """
    now = time.time()
    paged = page is not None or offset is not None
    legacy_limit = max(1, min(int(limit or 500), 5000))
    full_activity = bool(activity) or sort in ('last_seen', 'last_played')
    fetch_limit = None if paged or full_activity else legacy_limit
    members = await asyncio.to_thread(
        app.state.members.list, status=status, group_id=group_id,
        role=role, search=search, limit=fetch_limit,
        register_via=register_via, inviter_id=inviter_id)

    async def _safe_hours() -> dict[str, float]:
        with contextlib.suppress(Exception):
            return await asyncio.to_thread(app.state.stats.hours_this_month)
        return {}

    async def _safe_balances() -> dict[str, int]:
        with contextlib.suppress(Exception):
            return await asyncio.to_thread(app.state.points.balances)
        return {}

    playback, hours, balances, known, emby_result = await asyncio.gather(
        asyncio.to_thread(
            app.state.stats.member_activity, members, now=now,
            sampling_status=app.state.usage.status()),
        _safe_hours(),
        _safe_balances(),
        asyncio.to_thread(member_ops.known_member_ids, app.state.members),
        _member_emby_snapshot(),
    )
    emby_users, unmanaged_error = emby_result
    for member in members:
        member.update(playback[member['emby_user_id']])
        member["watch_hours"] = hours.get(member["emby_user_id"], 0.0)
        member["points"] = balances.get(member["emby_user_id"], 0)
    if emby_users:
        for member in members:
            user = emby_users.get(member["emby_user_id"]) or {}
            stamp = user.get("LastActivityDate") or ""
            if stamp:
                member["last_activity"] = str(stamp)
    members = member_ops.attach_observation(
        members, emby_users, emby_error=unmanaged_error)
    members = member_ops.apply_list_filters(
        members, tg=tg, expiring=expiring, emby_status=emby_status,
        sync_status=sync_status, activity=activity, now=now)
    members = member_ops.sort_rows(members, sort, order)
    counts = member_ops.counts_for(members)
    total = len(members)
    unmanaged: list[dict[str, Any]] = []
    if emby_users is not None:
        for u in emby_users.values():
            if u["Id"] in known:
                continue
            policy = u.get("Policy") or {}
            unmanaged.append({
                "emby_user_id": u["Id"],
                "username": u.get("Name"),
                "is_admin": bool(policy.get("IsAdministrator")),
                "disabled": bool(policy.get("IsDisabled")),
            })
        if search:
            needle = search.lower()
            unmanaged = [u for u in unmanaged
                         if needle in (u["username"] or "").lower()]
    if not paged:
        truncated = total >= legacy_limit
        return {"members": members[:legacy_limit], "unmanaged": unmanaged[:500],
                "unmanaged_total": len(unmanaged),
                "unmanaged_error": unmanaged_error, "truncated": truncated,
                "limit": legacy_limit, "total": total, "counts": counts}
    page_size_n = max(1, min(int(page_size or 50), 200))
    if offset is not None:
        off = max(0, int(offset))
        page_n = off // page_size_n + 1
        page_rows = members[off:off + page_size_n]
    else:
        page_rows, page_n, off = member_ops.paginate(
            members, page=int(page or 1), page_size=page_size_n)
    return {
        "members": page_rows, "total": total, "page": page_n,
        "page_size": page_size_n, "offset": off, "counts": counts,
        "unmanaged": unmanaged[:500], "unmanaged_total": len(unmanaged),
        "unmanaged_error": unmanaged_error, "truncated": False,
        "limit": page_size_n,
    }


@app.get("/api/members-activity", dependencies=[Depends(_auth)])
async def members_activity() -> dict[str, Any]:
    """Member id -> last activity, straight from Emby.

    Emby already tracks this per account, so asking it is both cheaper and
    more accurate than inferring "active" from a traffic total -- which is
    exactly the inference that made an idle-looking account indistinguishable
    from an unmeasured one.
    """
    out: dict[str, str] = {}
    try:
        for user in await app.state.emby.list_users():
            stamp = user.get("LastActivityDate") or ""
            if stamp:
                out[str(user.get("Id"))] = str(stamp)
    except Exception as exc:  # noqa: BLE001 - the column is optional
        return {"available": False, "reason": str(exc)[:200], "activity": {}}
    return {"available": True, "activity": out}


@app.post("/api/members/enroll-defaults", dependencies=[Depends(_auth)])
async def members_enroll_defaults(user: str = Depends(_auth)) -> dict[str, Any]:
    """Put every unmanaged, non-admin Emby account into the default group."""
    users = [u for u in await app.state.emby.list_users()
             if not (u.get("Policy") or {}).get("IsAdministrator")]
    enrolled = app.state.members.enroll_defaults(users, actor=user)
    return {"enrolled": enrolled}


@app.get("/api/members/emby-sync", dependencies=[Depends(_auth)])
async def members_emby_sync_preview() -> dict[str, Any]:
    """Which member rows disagree with Emby right now. Read-only."""
    users = await app.state.emby.list_users()
    return app.state.members.sync_emby(users, apply=False)


@app.post("/api/members/emby-sync", dependencies=[Depends(_auth)])
async def members_emby_sync(payload: dict[str, Any] = Body(default={}),  # noqa: B008
                            user: str = Depends(_auth)) -> dict[str, Any]:
    """Flag/unflag members against Emby, optionally enrolling new accounts.

    Never deletes: an orphan keeps its ledger until the operator purges it.
    """
    users = await app.state.emby.list_users()
    return app.state.members.sync_emby(
        users, apply=True, enroll_new=bool(payload.get("enroll_new")), actor=user)


@app.post("/api/members/purge-orphans", dependencies=[Depends(_auth)])
async def members_purge_orphans(payload: dict[str, Any] = Body(...),  # noqa: B008
                                user: str = Depends(_auth)) -> dict[str, Any]:
    """Remove member rows already confirmed missing from Emby.

    The ids must be named explicitly: a blanket "delete all orphans" button is
    exactly how one bad Emby poll turns into mass data loss.
    """
    ids = payload.get("emby_user_ids")
    if not isinstance(ids, list) or not ids:
        raise HTTPException(422, "need emby_user_ids")
    removed = app.state.members.purge_orphans([str(i) for i in ids], actor=user)
    return {"removed": removed}


@app.post("/api/members/{user_id}/roles", dependencies=[Depends(_auth)])
async def members_roles(user_id: str, payload: dict[str, Any] = Body(...),  # noqa: B008
                        user: str = Depends(_auth)) -> dict[str, Any]:
    try:
        return app.state.members.set_roles(user_id, payload.get("roles"), actor=user)
    except KeyError:
        raise HTTPException(404, "unknown member") from None


@app.get("/api/members/{user_id}", dependencies=[Depends(_auth)])
async def members_get(user_id: str, days: int = 30) -> dict[str, Any]:
    detail = await asyncio.to_thread(app.state.members.detail, user_id)
    if not detail:
        raise HTTPException(404, "unknown member")
    emby_users, emby_error = await _member_emby_snapshot()
    detail['member'] = app.state.restrictions.access_state(
        user_id, (emby_users or {}).get(user_id), available=emby_users is not None and not emby_error)
    days = max(1, min(int(days or 30), 400))
    stats = app.state.stats.member_detail(user_id, days)
    series = stats.get("series") or []
    usage = {
        "days": days,
        "hours": round(float((stats.get('viewing') or {}).get('seconds') or 0) / 3600, 2),
        "plays": int((stats.get('viewing') or {}).get('plays') or 0),
        "series": series,
    }
    plays = list(stats.get("recent_plays") or [])[:20]
    sessions = []
    with contextlib.suppress(Exception):
        sessions = await app.state.emby.sessions_for_user(user_id)
    return {
        **detail,
        "traffic_tracking": False,
        "points": app.state.points.balance(user_id),
        "points_ledger": app.state.points.ledger(user_id, 20),
        "activity_levels": await asyncio.to_thread(app.state.levels.status, user_id),
        "requests": app.state.requests.for_user(user_id, limit=10),
        "request_remaining": app.state.requests.remaining(user_id),
        "usage": usage,
        "watch": stats.get('watch'),
        "viewing": stats.get('viewing'),
        "plays": plays,
        "series": series,
        "recent_plays": plays,
        "active_sessions": [{
            "id": s.get("Id"),
            "client": s.get("Client"),
            "device": s.get("DeviceName"),
            "item": (s.get("NowPlayingItem") or {}).get("Name"),
            "paused": bool((s.get("PlayState") or {}).get("IsPaused")),
        } for s in sessions],
    }


@app.put("/api/members/{user_id}/overrides", dependencies=[Depends(_auth)])
async def members_overrides(user_id: str, payload: dict[str, Any] = Body(...),  # noqa: B008
                            user: str = Depends(_auth)) -> dict[str, Any]:
    try:
        before = app.state.members.get(user_id) or {}
        member = app.state.members.set_overrides(user_id, payload, actor=user)
    except KeyError:
        raise HTTPException(404, "unknown member") from None
    except ConfigError as exc:
        raise HTTPException(400, str(exc)) from None
    rate_changed = (
        before.get("bandwidth_limit_kbps") != member.get("bandwidth_limit_kbps"))
    if rate_changed or app.state.settings_service.membership_config()["enforcement_enabled"]:
        await _reissue_rate_caps(
            user_id=user_id, reason="成员限速已更新",
            enforce=app.state.settings_service.membership_config()[
                "enforcement_enabled"],
            kick=rate_changed)
    return member


@app.put("/api/members/{user_id}", dependencies=[Depends(_auth)])
async def members_upsert(user_id: str, payload: dict[str, Any] = Body(...),  # noqa: B008
                         user: str = Depends(_auth)) -> dict[str, Any]:
    username = str(payload.get("username") or "")
    if not username:
        with contextlib.suppress(Exception):
            for u in await app.state.emby.list_users():
                if u["Id"] == user_id:
                    username = u.get("Name") or ""
                    break
    before = app.state.members.get(user_id)
    member = app.state.members.upsert(user_id, username, payload, actor=user)
    rate_changed = bool(
        before and before.get("bandwidth_limit_kbps") != member.get(
            "bandwidth_limit_kbps"))
    if rate_changed:
        await _reissue_rate_caps(user_id=user_id, reason="成员限速已更新")
    elif app.state.settings_service.membership_config()["enforcement_enabled"]:
        remote = await app.state.enforcement.enforce_now(user_id, "member updated")
        return member_ops.merge_action(member, remote)
    return member_ops.merge_action(member, member_ops.action_result(
        local_ok=True, remote_ok=None))


@app.get("/api/members/{user_id}/delete-preview", dependencies=[Depends(_auth)])
async def members_delete_preview(user_id: str, cascade: bool = False) -> dict[str, Any]:
    """Exactly who a delete would remove, before the operator commits to it."""
    try:
        return app.state.members.delete_preview(user_id, cascade=cascade)
    except KeyError:
        raise HTTPException(404, "unknown member") from None


@app.delete("/api/members/{user_id}", dependencies=[Depends(_auth)])
async def members_delete(user_id: str, request: Request, delete_emby: bool = True,
                         cascade: bool = False,
                         user: str = Depends(_auth)) -> dict[str, Any]:
    """Delete a member. Default is that member only.

    Cascade of the direct inviter is a separate explicit action: cascade=true
    requires confirm_ids matching the preview objects exactly. Emby is deleted
    first; a remote failure keeps the local row so the operator can retry.
    """
    payload: dict[str, Any] = {}
    ctype = (request.headers.get("content-type") or "").lower()
    if "application/json" in ctype:
        with contextlib.suppress(Exception):
            body = await request.json()
            if isinstance(body, dict):
                payload = body
    if "cascade" in payload:
        cascade = bool(payload["cascade"])
    if "delete_emby" in payload:
        delete_emby = bool(payload["delete_emby"])
    try:
        result = await member_ops.execute_delete(
            app.state.members, app.state.emby, user_id, actor=user,
            cascade=cascade, delete_emby=delete_emby,
            confirm_ids=payload.get("confirm_ids"), review_source="admin")
    except KeyError:
        raise HTTPException(404, "unknown member") from None
    _announce_invite_cases()
    return result


def _announce_invite_cases() -> None:
    bot = getattr(app.state, "telegram", None)
    if bot is not None and hasattr(bot, "announce_invite_cases"):
        bot.announce_invite_cases()


def _invite_tree() -> Any:
    from app.modules.invite_tree import InviteTree
    return InviteTree(app.state.members._db, app.state.members)


@app.get("/api/members/{user_id}/invite-tree", dependencies=[Depends(_auth)])
async def member_invite_tree(user_id: str) -> dict[str, Any]:
    from app.modules.invite_tree import active_suspension
    tree = _invite_tree()
    if app.state.members.get(user_id) is None:
        raise HTTPException(404, "unknown member")
    def build() -> dict[str, Any]:
        return {"upstream": tree.upstream(user_id),
                "downstream": tree.downstream(user_id, depth=4),
                "descendants": tree.count_descendants(user_id),
                "suspension": active_suspension(tree.db, user_id),
                "cases": tree.cases_for(user_id)}
    return await asyncio.to_thread(build)


@app.delete("/api/members/{user_id}/invite-suspension", dependencies=[Depends(_auth)])
async def member_invite_unsuspend(user_id: str, user: str = Depends(_auth)) -> dict[str, Any]:
    return {"lifted": _invite_tree().lift(user_id, actor=user)}


@app.get("/api/invite-cases", dependencies=[Depends(_auth)])
async def invite_cases(status: str = "pending") -> dict[str, Any]:
    tree = _invite_tree()
    return {"cases": await asyncio.to_thread(tree.cases, "pending" if status == "pending" else None)}


@app.post("/api/invite-cases/{case_id}/decide", dependencies=[Depends(_auth)])
async def invite_case_decide(case_id: int, request: Request, user: str = Depends(_auth)) -> dict[str, Any]:
    from app.modules.invite_tree import CASE_ACTIONS, decide_case
    body = await request.json()
    action = str((body or {}).get("action") or "")
    if action not in CASE_ACTIONS:
        raise HTTPException(400, "未知操作")
    if action == "delete" and (body or {}).get("confirm") is not True:
        raise HTTPException(400, "删除邀请人需要明确确认")
    try:
        case = await decide_case(_invite_tree(), app.state.emby, case_id, action, actor=user)
    except KeyError:
        raise HTTPException(404, "unknown case") from None
    bot = getattr(app.state, "telegram", None)
    if bot is not None and hasattr(bot, "refresh_invite_case"):
        await bot.refresh_invite_case(case_id)
    return case


@app.get("/api/members/{user_id}/group-preview", dependencies=[Depends(_auth)])
async def members_group_preview(user_id: str, group_id: str) -> dict[str, Any]:
    try:
        return member_ops.group_preview(app.state.members, user_id, group_id)
    except KeyError:
        raise HTTPException(404, "unknown member") from None


@app.post("/api/members/{user_id}/group", dependencies=[Depends(_auth)])
async def members_change_group(user_id: str, payload: dict[str, Any] = Body(...),  # noqa: B008
                               user: str = Depends(_auth)) -> dict[str, Any]:
    group_id = str(payload.get("group_id") or "")
    if not group_id:
        raise HTTPException(400, "缺少 group_id")
    member = app.state.members.get(user_id)
    if not member:
        raise HTTPException(404, "unknown member")
    previous_rate = member.get("bandwidth_limit_kbps")
    try:
        member = app.state.members.upsert(
            user_id, member.get("username") or "",
            {"group_id": group_id,
             "expiry_policy": payload.get("expiry_policy") or "keep",
             **({"expires_at": payload["expires_at"]}
                if "expires_at" in payload and payload.get("expiry_policy") == "set"
                else {})},
            actor=user)
    except ConfigError as exc:
        raise HTTPException(400, str(exc)) from None
    _meter_policy_snapshot()
    if previous_rate != member.get("bandwidth_limit_kbps"):
        await _reissue_rate_caps(user_id=user_id, reason="用户组限速已更新", enforce=False)
    if app.state.settings_service.membership_config()["enforcement_enabled"]:
        remote = await app.state.enforcement.enforce_now(user_id, "group changed")
        return member_ops.merge_action(member, remote)
    return member_ops.merge_action(member, member_ops.action_result(
        local_ok=True, remote_ok=None))


@app.get("/api/members/{user_id}/renew-preview", dependencies=[Depends(_auth)])
async def members_renew_preview(user_id: str, days: int | None = None) -> dict[str, Any]:
    try:
        return member_ops.renew_preview(app.state.members, user_id, days)
    except KeyError:
        raise HTTPException(404, "unknown member") from None


@app.post("/api/members/{user_id}/renew", dependencies=[Depends(_auth)])
async def members_renew(user_id: str, payload: dict[str, Any] = Body(default={}),  # noqa: B008
                        user: str = Depends(_auth)) -> dict[str, Any]:
    try:
        member = app.state.members.renew(user_id, payload.get("days"), actor=user)
    except KeyError:
        raise HTTPException(404, "unknown member") from None
    if app.state.settings_service.membership_config()["enforcement_enabled"]:
        remote = await app.state.enforcement.enforce_now(user_id, "renewed")
        return member_ops.merge_action(member, remote)
    return member_ops.merge_action(member, member_ops.action_result(
        local_ok=True, remote_ok=None))


@app.post("/api/members/{user_id}/retry-remote", dependencies=[Depends(_auth)])
async def members_retry_remote(user_id: str, user: str = Depends(_auth)
                               ) -> dict[str, Any]:
    member = app.state.members.get(user_id)
    if not member:
        raise HTTPException(404, "unknown member")
    action = str(member.get("last_remote_action") or "enforce")
    if action.startswith('manual.') and member.get('last_remote_ok') is False:
        raise HTTPException(409, "手动操作未确认；请刷新后明确选择禁用账号或解除禁用，并重新确认")
    if action == "delete_emby":
        return await member_ops.execute_delete(
            app.state.members, app.state.emby, user_id, actor=user,
            cascade=False, delete_emby=True, confirm_ids=None)
    remote = await app.state.enforcement.enforce_now(user_id, "retry")
    fresh = app.state.members.get(user_id) or member
    return member_ops.merge_action(fresh, remote)


@app.get("/api/access/restrictions", dependencies=[Depends(_auth)])
async def restriction_get() -> dict[str, Any]:
    return {"config": app.state.restrictions.config(), "events": app.state.restrictions.events()}


@app.put("/api/access/restrictions", dependencies=[Depends(_auth)])
async def restriction_save(payload: dict[str, Any] = Body(...),  # noqa: B008
                           user: str = Depends(_auth)) -> dict[str, Any]:
    try:
        result = app.state.restrictions.save(payload)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    app.state.members.audit(user, "restriction.config", detail=json.dumps(result))
    return result


@app.get("/api/access/session-clients", dependencies=[Depends(_auth)])
async def session_clients_get() -> dict[str, Any]:
    return app.state.restrictions.client_config()


@app.put("/api/access/session-clients", dependencies=[Depends(_auth)])
async def session_clients_save(payload: dict[str, Any] = Body(...),  # noqa: B008
                               user: str = Depends(_auth)) -> dict[str, Any]:
    try:
        result = app.state.restrictions.save_client_config(payload)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    app.state.members.audit(user, "restriction.session_clients.config")
    return result


@app.get("/api/access/rules", dependencies=[Depends(_auth)])
async def access_rules_list() -> list[dict[str, Any]]:
    return app.state.access.list()


@app.post("/api/access/rules", dependencies=[Depends(_auth)])
async def access_rule_add(payload: dict[str, Any] = Body(...),  # noqa: B008
                          user: str = Depends(_auth)) -> dict[str, Any]:
    try:
        created = app.state.access.add(
            str(payload.get("kind") or ""),
            str(payload.get("pattern") or ""),
            str(payload.get("action") or "deny"),
            str(payload.get("note") or ""),
            bool(payload.get("enabled", True)))
    except ValueError as exc:
        # Validation happens at save time, where a person is present to read the
        # error, rather than at match time on the playback path.
        raise HTTPException(400, str(exc)) from None
    app.state.members.audit(user, "access.rule.add", "",
                            f"{created['kind']} {created['action']}")
    return created


@app.delete("/api/access/rules/{rule_id}", dependencies=[Depends(_auth)])
async def access_rule_remove(rule_id: int, user: str = Depends(_auth)) -> dict[str, bool]:
    if not app.state.access.remove(rule_id):
        raise HTTPException(404, "rule not found")
    app.state.members.audit(user, "access.rule.remove", str(rule_id), "")
    return {"removed": True}


@app.post("/api/access/rules/{rule_id}/enabled", dependencies=[Depends(_auth)])
async def access_rule_toggle(rule_id: int, payload: dict[str, Any] = Body(...),  # noqa: B008
                             user: str = Depends(_auth)) -> dict[str, bool]:
    enabled = bool(payload.get("enabled", True))
    if not app.state.access.set_enabled(rule_id, enabled):
        raise HTTPException(404, "rule not found")
    app.state.members.audit(user, "access.rule.toggle", str(rule_id),
                            f"enabled={enabled}")
    return {"enabled": enabled}


@app.get("/api/access/blocks", dependencies=[Depends(_auth)])
async def access_blocks(limit: int = 100) -> list[dict[str, Any]]:
    """Refused requests. A block that leaves no trace is indistinguishable
    from a broken node, and the operator debugs the wrong thing."""
    return app.state.access.blocks(limit)


@app.get("/api/sharing", dependencies=[Depends(_auth)])
async def sharing_findings(limit: int = 50) -> dict[str, Any]:
    """Accounts seen playing from more than one network at once.

    Reported, never acted on: the cost of being wrong is locking out a paying
    member over a VPN reconnect, so the judgement stays with a person.
    """
    return {
        "items": app.state.sharing.recent(limit),
        "status": app.state.sharing.status(),
    }


@app.post("/api/members/bulk", dependencies=[Depends(_auth)])
async def members_bulk(payload: dict[str, Any] = Body(...),  # noqa: B008
                       user: str = Depends(_auth)) -> dict[str, Any]:
    """Apply one action to many members, reporting per-member outcomes.

    Partial success is the normal case: one member may have been deleted in
    another tab while the operator was ticking boxes. Failing the whole batch
    for that would make the operator redo work that already succeeded, so each
    id is attempted independently and the failures are named.

    Deliberately excludes deletion. A mis-click on a checkbox column is easy,
    and a bulk delete is the one action with no way back.
    """
    action = str(payload.get("action") or "").strip()
    ids = payload.get("user_ids") or []
    if not isinstance(ids, list) or not ids:
        raise HTTPException(400, "user_ids 不能为空")
    if len(ids) > 500:
        raise HTTPException(400, "单次最多处理 500 个成员")
    # A member is one operation, even if a client submitted duplicate rows.
    ids = list(dict.fromkeys(str(raw) for raw in ids))

    allowed = {"renew", "suspend", "activate", "reset-traffic"}
    if action not in allowed:
        raise HTTPException(400, f"action 必须是 {'/'.join(sorted(allowed))} 之一")

    days = payload.get("days")
    if action == "renew":
        try:
            days = int(days) if days is not None else None
        except (TypeError, ValueError):
            raise HTTPException(400, "days 必须是整数") from None
        if days is not None and not 1 <= days <= 3650:
            raise HTTPException(400, "续期天数必须在 1–3650 之间")

    ok: list[str] = []
    failed: list[dict[str, str]] = []
    manual_results: list[dict[str, Any]] = []
    for raw in ids:
        user_id = str(raw)
        try:
            if action == "renew":
                app.state.members.renew(user_id, days, actor=user)
            elif action in ("suspend", "activate"):
                if not app.state.members.get(user_id):
                    raise KeyError(user_id)
                key = str(payload.get('request_id') or '')
                intent = {'request_id': _digest('bulk:' + key + ':' + user_id)} if key else {}
                result = await _manual_account_action(user_id, "disable" if action == "suspend" else "enable", intent, user)
                manual_results.append({"user_id": user_id, **result})
                if not result["ok"]:
                    failed.append({"user_id": user_id, "error": result["error"]})
                    continue
            else:
                app.state.members.reset_traffic(user_id, actor=user)
            ok.append(user_id)
        except KeyError:
            failed.append({"user_id": user_id, "error": "成员不存在"})
        except Exception as exc:  # noqa: BLE001 - reported per member, not raised
            failed.append({"user_id": user_id, "error": str(exc)})

    app.state.members.audit(
        user, f"member.bulk.{action}", "",
        f"requested={len(ids)} ok={len(ok)} failed={len(failed)}")

    # Manual access actions already use the serialized, protected path above.
    # Preserve the existing automatic-setting gate for unrelated bulk actions.
    remote_failed: list[dict[str, str]] = []
    if ok and action not in ("suspend", "activate") and app.state.settings_service.membership_config()["enforcement_enabled"]:
        for user_id in ok:
            remote = await app.state.enforcement.enforce_now(
                user_id, f"bulk {action}")
            if remote.get("ok") is False:
                remote_failed.append({
                    "user_id": user_id,
                    "error": str(remote.get("error") or "enforcement failed"),
                })

    return {"action": action, "requested": len(ids),
            "ok": len(ok), "failed": failed, "remote_failed": remote_failed,
            "ok_flag": not failed and not remote_failed, "results": manual_results}


@app.post("/api/members/{user_id}/reset-traffic", dependencies=[Depends(_auth)])
async def members_reset_traffic(user_id: str, user: str = Depends(_auth)) -> dict[str, Any]:
    raise HTTPException(410, '流量统计已停用，历史记录保留且不可重置')


async def _manual_account_action(user_id: str, action: str, payload: dict[str, Any],
                                  actor: str) -> dict[str, Any]:
    reviewer = app.state.members.find_by_username(actor) or {}
    reviewer_id = str(reviewer.get("emby_user_id") or "")

    def authorize():
        if actor == settings().mediadeck_admin_user:
            return True
        fresh = app.state.members.find_by_username(actor) or {}
        return (fresh.get("emby_user_id") == reviewer_id and reviewer_id
                and "admin" in (fresh.get("roles") or []) and fresh.get("state") == "active")

    try:
        result = await app.state.restrictions.manual(
            user_id, action, actor=actor, actor_user_id=reviewer_id,
            request_id=str(payload.get("request_id") or ""), authorize=authorize)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if result.get("skipped") == "emby_user_missing":
        raise HTTPException(404, "unknown Emby user")
    # Keep legacy member fields while exposing the authoritative action receipt.
    return {**result["access"], **result, "disabled": result["access"]["emby_disabled"]}


@app.post("/api/members/{user_id}/actions/disable", dependencies=[Depends(_auth)])
async def members_disable(user_id: str, payload: dict[str, Any] = Body(default={}),  # noqa: B008
                          user: str = Depends(_auth)) -> dict[str, Any]:
    if not app.state.members.get(user_id):
        raise HTTPException(404, "unknown member")
    return await _manual_account_action(user_id, "disable", payload, user)


@app.post("/api/members/{user_id}/actions/enable", dependencies=[Depends(_auth)])
async def members_enable(user_id: str, payload: dict[str, Any] = Body(default={}),  # noqa: B008
                         user: str = Depends(_auth)) -> dict[str, Any]:
    if not app.state.members.get(user_id):
        raise HTTPException(404, "unknown member")
    return await _manual_account_action(user_id, "enable", payload, user)


@app.post("/api/members/{user_id}/status", dependencies=[Depends(_auth)])
async def members_status(user_id: str, payload: dict[str, Any] = Body(...),  # noqa: B008
                         user: str = Depends(_auth)) -> dict[str, Any]:
    status = str(payload.get("status") or "")
    if status in ("suspended", "active"):
        if not app.state.members.get(user_id):
            raise HTTPException(404, "unknown member")
        return await _manual_account_action(user_id, "disable" if status == "suspended" else "enable", payload, user)
    try:
        member = app.state.members.set_status(user_id, status, actor=user)
    except KeyError:
        raise HTTPException(404, "unknown member") from None
    if app.state.settings_service.membership_config()["enforcement_enabled"]:
        remote = await app.state.enforcement.enforce_now(user_id, f"status={status}")
        if status in ("suspended", "pending"):
            with contextlib.suppress(Exception):
                await app.state.enforcement.terminate_sessions(user_id, "账号已停用")
        return member_ops.merge_action(member, remote)
    return member_ops.merge_action(member, member_ops.action_result(
        local_ok=True, remote_ok=None))


async def _reset_member_password(user_id: str, payload: dict[str, Any],
                                 actor: str) -> dict[str, Any]:
    """Set or randomise a member's Emby password.

    Returned in cleartext exactly once, because the operator has to relay it;
    it is never stored by the panel.
    """
    password = str(payload.get("password") or "") or random_password()
    if len(password) < 6:
        raise HTTPException(422, "密码至少 6 位")
    if not await app.state.emby.set_user_password(user_id, password):
        raise HTTPException(404, "unknown user")
    app.state.cache.drop_prefix("panelauth:")
    if hasattr(app.state, "member_devices"):
        app.state.member_devices.invalidate()
        with contextlib.suppress(Exception):
            await app.state.member_devices.prune_inactive_for_user(user_id)
    app.state.members.audit(actor, "member.password", user_id, "password changed")
    return {"ok": True, "password": password}


@app.post("/api/members/{user_id}/password", dependencies=[Depends(_auth)])
async def members_password(user_id: str, payload: dict[str, Any] = Body(default={}),  # noqa: B008
                           user: str = Depends(_auth)) -> dict[str, Any]:
    return await _reset_member_password(user_id, payload, user)


@app.post("/api/members/{user_id}/actions/reset-password", dependencies=[Depends(_auth)])
async def members_reset_password(user_id: str, payload: dict[str, Any] = Body(default={}),  # noqa: B008
                                 user: str = Depends(_auth)) -> dict[str, Any]:
    return await _reset_member_password(user_id, payload, user)


async def _kick_member(user_id: str, payload: dict[str, Any], actor: str) -> dict[str, Any]:
    reason = str(payload.get("reason") or "管理员结束了此次播放")
    stopped = await app.state.enforcement.terminate_sessions(user_id, reason)
    app.state.members.audit(actor, "member.kick", user_id, f"{stopped} session(s)")
    return {"stopped": stopped}


@app.post("/api/members/{user_id}/kick", dependencies=[Depends(_auth)])
async def members_kick(user_id: str, payload: dict[str, Any] = Body(default={}),  # noqa: B008
                       user: str = Depends(_auth)) -> dict[str, Any]:
    return await _kick_member(user_id, payload, user)


@app.post("/api/members/{user_id}/actions/kick", dependencies=[Depends(_auth)])
async def members_action_kick(user_id: str, payload: dict[str, Any] = Body(default={}),  # noqa: B008
                              user: str = Depends(_auth)) -> dict[str, Any]:
    return await _kick_member(user_id, payload, user)


@app.get("/api/members/{user_id}/devices", dependencies=[Depends(_auth)])
async def members_devices(user_id: str) -> list[dict[str, Any]]:
    return app.state.members.devices(user_id)


async def _set_device_blocked(user_id: str, device_id: str, blocked: bool,
                              actor: str) -> dict[str, Any]:
    try:
        row = app.state.members.set_device_blocked(
            user_id, device_id, blocked, actor=actor)
    except KeyError:
        raise HTTPException(404, "unknown device") from None
    return {"ok": True, "blocked": bool(row.get("blocked")), "device": row}


@app.post("/api/members/{user_id}/devices/{device_id}/block", dependencies=[Depends(_auth)])
async def members_block_device(user_id: str, device_id: str,
                               payload: dict[str, Any] = Body(default={}),  # noqa: B008
                               user: str = Depends(_auth)) -> dict[str, Any]:
    # Dedicated /unblock is the canonical clear; this still accepts blocked=false
    # so the existing drawer button keeps working.
    return await _set_device_blocked(
        user_id, device_id, bool(payload.get("blocked", True)), user)


@app.post("/api/members/{user_id}/devices/{device_id}/unblock", dependencies=[Depends(_auth)])
async def members_unblock_device(user_id: str, device_id: str,
                                 user: str = Depends(_auth)) -> dict[str, Any]:
    return await _set_device_blocked(user_id, device_id, False, user)


@app.delete("/api/members/{user_id}/devices/{device_id}", dependencies=[Depends(_auth)])
async def members_forget_device(user_id: str, device_id: str,
                                user: str = Depends(_auth)) -> dict[str, bool]:
    changed = app.state.db.execute(
        "DELETE FROM devices WHERE emby_user_id=? AND device_id=?",
        (user_id, device_id))
    if not changed:
        raise HTTPException(404, "unknown device")
    app.state.members.audit(user, "device.forget", user_id, device_id)
    return {"deleted": True}


# ---- enforcement -----------------------------------------------------------
@app.get("/api/enforcement/preview", dependencies=[Depends(_auth)])
async def enforcement_preview(user_id: str | None = None) -> dict[str, Any]:
    """Dry-run: exactly what would be written to Emby, and to whom."""
    return await app.state.enforcement.reconcile(apply=False, user_id=user_id)


@app.post("/api/enforcement/apply", dependencies=[Depends(_auth)])
async def enforcement_apply(payload: dict[str, Any] = Body(default={}),  # noqa: B008
                            user: str = Depends(_auth)) -> dict[str, Any]:
    result = await app.state.enforcement.reconcile(
        apply=True, user_id=payload.get("user_id"), force=bool(payload.get("force")))
    app.state.members.audit(user, "enforce.manual", payload.get("user_id") or "*",
                            f"applied={result.get('applied')}")
    return result


# ---- statistics ------------------------------------------------------------
@app.get("/api/stats/overview", dependencies=[Depends(_auth)])
async def stats_overview(days: int = 30) -> dict[str, Any]:
    return await asyncio.to_thread(app.state.stats.overview, days)


@app.get("/api/stats/daily", dependencies=[Depends(_auth)])
async def stats_daily(days: int = 30) -> list[dict[str, Any]]:
    return await asyncio.to_thread(app.state.stats.daily_series, days)


@app.get("/api/stats/top-users", dependencies=[Depends(_auth)])
async def stats_top_users(days: int = 30, limit: int = 20) -> list[dict[str, Any]]:
    return await asyncio.to_thread(app.state.stats.top_users, days, limit)


@app.get("/api/stats/top-titles", dependencies=[Depends(_auth)])
async def stats_top_titles(days: int = 30, limit: int = 20) -> list[dict[str, Any]]:
    return await asyncio.to_thread(app.state.stats.top_titles, days, limit)


@app.get("/api/stats/clients", dependencies=[Depends(_auth)])
async def stats_clients(days: int = 30) -> list[dict[str, Any]]:
    return await asyncio.to_thread(app.state.stats.client_breakdown, days)


@app.get("/api/stats/nodes", dependencies=[Depends(_auth)])
async def stats_nodes(days: int = 30) -> list[dict[str, Any]]:
    return await asyncio.to_thread(app.state.stats.node_breakdown, days)


@app.get("/api/stats/play-methods", dependencies=[Depends(_auth)])
async def stats_play_methods(days: int = 30) -> dict[str, Any]:
    return await asyncio.to_thread(app.state.stats.play_method_breakdown, days)


@app.get("/api/audit", dependencies=[Depends(_auth)])
async def audit_log(limit: int = 100, offset: int = 0, subject: str | None = None,
                    actor: str | None = None, action: str | None = None
                    ) -> dict[str, Any]:
    limit = max(1, min(int(limit or 100), 1000))
    offset = max(0, int(offset or 0))
    items = app.state.members.audit_log(
        limit, offset=offset, subject=subject, actor=actor, action=action)
    total = app.state.members.audit_count(
        subject=subject, actor=actor, action=action)
    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@app.get("/api/usage/status", dependencies=[Depends(_auth)])
async def usage_status() -> dict[str, Any]:
    return {
        **app.state.usage.status(),
        "membership": app.state.settings_service.membership_config(),
    }


# ---- image cache -----------------------------------------------------------
@app.get("/api/settings/image-cache", dependencies=[Depends(_auth)])
async def image_cache_get() -> dict[str, Any]:
    return {**app.state.settings_service.image_cache_config(),
            "stats": app.state.images.stats()}


@app.put("/api/settings/image-cache", dependencies=[Depends(_auth)])
async def image_cache_save(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:  # noqa: B008
    saved = app.state.settings_service.save_image_cache(payload)
    # Rebuild rather than mutate: the budget and age bounds are constructor
    # arguments, and a stale sweeper would keep enforcing the old numbers.
    app.state.images = ImageCache(
        settings().data_dir / "imagecache",
        max_bytes=saved["max_bytes"],
        max_age_seconds=saved["max_age_days"] * 86400,
    )
    return {**saved, "stats": app.state.images.stats()}


@app.post("/api/settings/image-cache/clear", dependencies=[Depends(_auth)])
async def image_cache_clear(user: str = Depends(_auth)) -> dict[str, Any]:
    removed = app.state.images.clear()
    app.state.members.audit(user, "imagecache.clear", "", f"{removed} entries")
    return {"removed": removed}


@app.post("/api/settings/image-cache/sweep", dependencies=[Depends(_auth)])
async def image_cache_sweep() -> dict[str, Any]:
    return app.state.images.sweep(force=True)


@app.get("/api/settings/telegram", dependencies=[Depends(_auth)])
async def telegram_get() -> dict[str, Any]:
    # Never the raw token: it is a bearer credential, and anyone holding it can
    # read every message the bot receives and post as it.
    return {**app.state.settings_service.telegram_public(),
            "membership_schedule": app.state.plugins.card('group_membership'),
            "status": app.state.telegram.status()}


@app.post("/api/settings/telegram", dependencies=[Depends(_auth)])
async def telegram_save(payload: dict[str, Any] = Body(...),  # noqa: B008
                        user: str = Depends(_auth)) -> dict[str, Any]:
    if 'membership_rules' in payload:
        fingerprint = app.state.telegram.membership.fingerprint()
        rules = await app.state.telegram.membership.prepare_rules(payload['membership_rules'])
        if fingerprint != app.state.telegram.membership.fingerprint():
            raise ConflictError('关联规则在核实期间已变化，请重新保存')
        payload = {**payload, 'membership_rules': rules}
    saved = app.state.settings_service.save_telegram(payload, membership_verified='membership_rules' in payload)
    # The audit trail records that the token changed, never what it changed to.
    app.state.members.audit(
        user, "settings.telegram", "",
        f"enabled={saved['enabled']} token_set={saved['bot_token_set']}")
    if 'membership_rules' in payload:
        rules = saved['membership_rules']
        app.state.members.audit(user, 'settings.telegram.membership', rules['generation'],
            f"gate={rules['gate_enabled']} delete={rules['delete_enabled']} "
            + 'chats=' + ','.join(t['chat_id'] for t in rules['targets'] if t['enabled']))
    # Allowlist / identity changes must reinstall command scopes; the poll
    # loop picks this up on the next pass without a process restart.
    app.state.telegram.invalidate_commands()
    return {**saved, "status": app.state.telegram.status()}


@app.post("/api/settings/telegram/verify", dependencies=[Depends(_auth)])
async def telegram_verify() -> dict[str, Any]:
    """Ask Telegram who the bot is. Proves the token without printing it."""
    return await app.state.telegram.verify()


@app.get("/api/telegram/requests", dependencies=[Depends(_auth)])
async def telegram_requests() -> list[dict[str, Any]]:
    """Retired Web queue; review takes place only in the authorized group."""
    raise HTTPException(410, 'Web 关联审批已移除，请在绑定群审核 TG 换绑')


@app.post("/api/telegram/requests/{request_id}/review", dependencies=[Depends(_auth)])
async def telegram_request_review(request_id: int,
                                  payload: dict[str, Any] = Body(default={}),  # noqa: B008
                                  user: str = Depends(_auth)) -> dict[str, Any]:
    raise HTTPException(410, 'Web 关联审批已移除，请在绑定群审核 TG 换绑')


@app.post("/api/telegram/group-audit", dependencies=[Depends(_auth)])
async def telegram_group_audit() -> dict[str, Any]:
    """Which linked members have left the required group.

    Reported, never enforced: leaving a chat is not the same as stopping
    paying, and suspending on that basis is a person's call.
    """
    return await app.state.telegram.audit_group_membership()


@app.post('/api/telegram/membership/verify', dependencies=[Depends(_auth)])
async def telegram_membership_verify(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:  # noqa: B008
    return await app.state.telegram.membership.prepare_rules(
        {**payload, 'gate_enabled': False, 'delete_enabled': False}, force_verify=True)


@app.get('/api/telegram/membership', dependencies=[Depends(_auth)])
async def telegram_membership_status() -> dict[str, Any]:
    service = app.state.telegram.membership
    return {'scan': service.status(), 'last_event': service._load('last_event'),
            'rules': service.rules(), 'schedule': app.state.plugins.card('group_membership')}


@app.post('/api/telegram/membership/scan', dependencies=[Depends(_auth)])
async def telegram_membership_scan(user: str = Depends(_auth)) -> dict[str, Any]:
    result = app.state.telegram.membership.start_scan('manual')
    app.state.members.audit(user, 'telegram.membership.scan', result['id'],
                            '检测已绑定TG会员；按当前删除开关执行即时复核')
    return result


@app.post("/api/telegram/rankings/send", dependencies=[Depends(_auth)])
async def telegram_send_rankings(payload: dict[str, Any] = Body(default={}),  # noqa: B008
                                 user: str = Depends(_auth)) -> dict[str, bool]:
    # The stored target lives on the ranking plugin's card now, not in the
    # Telegram settings: one place to configure it, so "send one now" and the
    # scheduled post can never disagree about where it goes.
    stored = ""
    with contextlib.suppress(Exception):
        stored = str(app.state.plugins.config("rankings_post").get("chat_id") or "")
    chat = str(payload.get("chat_id") or stored or "").strip()
    if not chat:
        raise HTTPException(400, "未配置排行榜推送目标")
    days = int(payload.get("days") or 1)
    ok = await app.state.telegram.broadcast_rankings(chat, days)
    app.state.members.audit(user, "telegram.rankings", "", f"days={days} ok={ok}")
    return {"sent": ok}


@app.post("/api/members/{user_id}/telegram/unbind", dependencies=[Depends(_auth)])
async def telegram_unbind(user_id: str, user: str = Depends(_auth)) -> dict[str, Any]:
    try:
        return app.state.members.unbind_telegram(user_id, actor=user)
    except KeyError:
        raise HTTPException(404, "member not found") from None


# ---- registration channels --------------------------------------------------
# Three ways in, each requiring something the operator issued: a pre-authorised
# Telegram id, an invite a member spent a slot on, or a card. The panel is
# where all three are minted and audited.

@app.get("/api/redeem", dependencies=[Depends(_auth)])
async def redeem_list(status: str | None = None, batch: str | None = None,
                      limit: int = 500) -> dict[str, Any]:
    return {
        "codes": app.state.registration.list_redeem(
            status=status, batch=batch, limit=limit),
        "stats": app.state.registration.redeem_stats(),
        "batches": app.state.registration.redeem_batches(),
    }


def _redeem_link_builder(include_links: bool) -> Any:
    if not include_links:
        return None
    bot = app.state.telegram
    bot._check_bot_identity()
    if not bot.enabled or not bot._start_link("preview"):
        raise HTTPException(409, "机器人尚未就绪，暂时无法生成领取链接")
    return bot._start_link


@app.post("/api/redeem/generate", dependencies=[Depends(_auth)])
async def redeem_generate(payload: dict[str, Any] = Body(...),  # noqa: B008
                          user: str = Depends(_auth)) -> dict[str, Any]:
    include_links = payload.get("include_links", False)
    if not isinstance(include_links, bool):
        raise HTTPException(400, "附带领取链接必须是开关值")
    link_for = _redeem_link_builder(include_links)
    try:
        # Passed through as given: `or 1` here would turn an explicit count of
        # 0 into a card the operator never asked for. Validation belongs to
        # the service, which rejects it.
        issued = app.state.registration.generate_redeem(
            group_id=str(payload.get("group_id") or ""),
            days=payload.get("days"),
            count=payload.get("count"),
            batch=str(payload.get("batch") or ""),
            note=str(payload.get("note") or ""))
    except (TypeError, ValueError):
        raise HTTPException(400, "天数与数量必须是整数") from None
    # The codes themselves are the product and go back to the operator who
    # asked; the audit trail records only how many, so a log reader cannot
    # harvest unsold cards.
    app.state.members.audit(
        user, "redeem.generate", "",
        f"count={len(issued)} group={payload.get('group_id')} "
        f"days={payload.get('days')} batch={issued[0]['batch'] if issued else ''}")
    if link_for:
        issued = [{**card, "link": link_for(card["code"])} for card in issued]
    return {"codes": issued, "count": len(issued)}


@app.post("/api/redeem/{code_value}/revoke", dependencies=[Depends(_auth)])
async def redeem_revoke(code_value: str,
                        user: str = Depends(_auth)) -> dict[str, Any]:
    try:
        row = app.state.registration.revoke_redeem(code_value)
    except KeyError:
        raise HTTPException(404, "unknown code") from None
    app.state.members.audit(user, "redeem.revoke", "", f"code={row.get('masked') or ''}")
    return row


@app.get("/api/redeem/export.csv", dependencies=[Depends(_auth)])
async def redeem_export(batch: str | None = None,
                        status: str | None = None,
                        include_links: bool = False) -> Response:
    body = app.state.registration.export_redeem_csv(
        batch=batch, status=status, link_for=_redeem_link_builder(include_links))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return Response(
        content=body, media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 f'attachment; filename="redeem-{stamp}.csv"'})


@app.get("/api/registration/grants", dependencies=[Depends(_auth)])
async def grants_list() -> list[dict[str, Any]]:
    return app.state.registration.list_grants()


@app.post("/api/registration/grants", dependencies=[Depends(_auth)])
async def grants_add(payload: dict[str, Any] = Body(...),  # noqa: B008
                     user: str = Depends(_auth)) -> dict[str, Any]:
    tg_id = str(payload.get("tg_user_id") or "").strip()
    row = app.state.registration.grant_admin(tg_id, granted_by=user)
    app.state.members.audit(user, "registration.grant", "", f"tg={tg_id}")
    return row


@app.delete("/api/registration/grants/{tg_user_id}", dependencies=[Depends(_auth)])
async def grants_remove(tg_user_id: str,
                        user: str = Depends(_auth)) -> dict[str, bool]:
    try:
        app.state.registration.revoke_grant(tg_user_id)
    except KeyError:
        raise HTTPException(404, "unknown grant") from None
    app.state.members.audit(user, "registration.grant.revoke", "",
                            f"tg={tg_user_id}")
    return {"revoked": True}


@app.get("/api/members/{user_id}/invites", dependencies=[Depends(_auth)])
async def member_invites(user_id: str) -> dict[str, Any]:
    if not app.state.members.get(user_id):
        raise HTTPException(404, "unknown member")
    return {
        "quota": app.state.registration.invite_quota(user_id),
        "invites": app.state.registration.list_invites(user_id),
        "invitees": [{
            "emby_user_id": m["emby_user_id"],
            "username": m.get("username") or "",
            "state": m.get("state"),
            "register_at": m.get("register_at"),
        } for m in app.state.members.invitees_of(user_id)],
    }


@app.post("/api/members/{user_id}/invite-quota", dependencies=[Depends(_auth)])
async def member_invite_quota(user_id: str,
                              payload: dict[str, Any] = Body(...),  # noqa: B008
                              user: str = Depends(_auth)) -> dict[str, Any]:
    try:
        delta = int(payload.get("delta") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "数量必须是整数") from None
    try:
        after = app.state.registration.adjust_quota(user_id, delta)
    except KeyError:
        raise HTTPException(404, "unknown member") from None
    app.state.members.audit(user, "member.invite_quota", user_id,
                            f"delta={delta} now={after}")
    return {"quota": after}


# ---- plugins (automation cards) --------------------------------------------
# One mechanism for every scheduled job. The panel renders a card straight from
# each plugin's declaration, so adding a feature is adding a file rather than
# adding an endpoint and a page.
def _plugin_or_404(plugin_id: str) -> Any:
    registry = getattr(app.state, "plugins", None)
    if registry is None or registry.get(plugin_id) is None:
        raise HTTPException(404, "unknown plugin")
    return registry


@app.get("/api/plugins", dependencies=[Depends(_auth)])
async def plugins_list(category: str | None = None) -> list[dict[str, Any]]:
    return app.state.plugins.cards(category)


@app.get("/api/plugins/{plugin_id}", dependencies=[Depends(_auth)])
async def plugin_get(plugin_id: str) -> dict[str, Any]:
    return _plugin_or_404(plugin_id).card(plugin_id)


@app.post("/api/plugins/{plugin_id}", dependencies=[Depends(_auth)])
async def plugin_save(plugin_id: str, payload: dict[str, Any] = Body(default={}),  # noqa: B008
                      user: str = Depends(_auth)) -> dict[str, Any]:
    registry = _plugin_or_404(plugin_id)
    enabled = payload.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise HTTPException(422, "enabled 必须是布尔值")
    config = payload.get("config")
    if config is not None and not isinstance(config, dict):
        raise HTTPException(400, "config 必须是对象")
    try:
        card = registry.save(
            plugin_id,
            enabled,
            config)
    except ValueError as exc:
        # Field.coerce raises with the operator-facing reason already in
        # Chinese; passing it through is the whole point of validating there.
        raise HTTPException(400, str(exc)) from None
    app.state.members.audit(
        user, "plugin.save", plugin_id,
        f"enabled={card['enabled']}")
    if getattr(app.state, "telegram", None) is not None:
        app.state.telegram.invalidate_commands()
    return card


@app.post("/api/plugins/{plugin_id}/run", dependencies=[Depends(_auth)])
async def plugin_run(plugin_id: str, user: str = Depends(_auth)) -> dict[str, Any]:
    """Run one plugin now, regardless of its switch or schedule.

    Enabled-state is ignored on purpose: the button exists so a plugin can be
    tried *before* it is switched on. A failing run answers 200 with
    ``ok: false`` rather than an error status -- the failure is the result the
    operator asked for, and it is recorded on the card either way.
    """
    registry = _plugin_or_404(plugin_id)
    result = await registry.run_now(plugin_id, trigger="manual")
    app.state.members.audit(user, "plugin.run", plugin_id,
                            f"ok={result.get('ok')}")
    return {**result, "card": registry.card(plugin_id)}


@app.post("/api/plugins/{plugin_id}/retry-failed", dependencies=[Depends(_auth)])
async def plugin_retry_failed(plugin_id: str, payload: dict[str, Any] = Body(...),  # noqa: B008
                              user: str = Depends(_auth)) -> dict[str, Any]:
    registry = _plugin_or_404(plugin_id)
    plugin = registry.get(plugin_id)
    if not callable(getattr(plugin, "run_failed", None)):
        raise HTTPException(400, "此任务不支持按收件人重试")
    delivery = plugin.delivery_status()
    batch = payload.get("batch")
    if not isinstance(batch, str) or not batch or batch != delivery.get("batch"):
        raise HTTPException(409, "批次已变化或为旧格式，请刷新后查看")
    if not delivery.get("retryable"):
        raise HTTPException(409, "没有可重试的失败对象")
    result = await registry.run_now(plugin_id, trigger="retry_failed", retry_batch=batch)
    app.state.members.audit(user, "plugin.retry_failed", plugin_id,
                            f"batch={batch}; accepted={result.get('ok')}")
    return {**result, "card": registry.card(plugin_id)}


@app.get("/api/plugins/{plugin_id}/history", dependencies=[Depends(_auth)])
async def plugin_history(plugin_id: str, limit: int = 20) -> list[dict[str, Any]]:
    return _plugin_or_404(plugin_id).history(plugin_id, limit)


# ---- points -----------------------------------------------------------------
# The ledger is the product here: a balance with no rows behind it is a number
# nobody can argue with, which is the wrong property for something members
# earn and spend.
@app.get("/api/points/top", dependencies=[Depends(_auth)])
async def points_top(limit: int = 20) -> list[dict[str, Any]]:
    return app.state.points.top(limit)


@app.get("/api/points/{user_id}", dependencies=[Depends(_auth)])
async def points_get(user_id: str, limit: int = 20) -> dict[str, Any]:
    if app.state.members.get(user_id) is None:
        raise HTTPException(404, "unknown member")
    return {
        "emby_user_id": user_id,
        "balance": app.state.points.balance(user_id),
        "ledger": app.state.points.ledger(user_id, limit),
    }


@app.post("/api/points/{user_id}/adjust", dependencies=[Depends(_auth)])
async def points_adjust(user_id: str, payload: dict[str, Any] = Body(...),  # noqa: B008
                        user: str = Depends(_auth)) -> dict[str, Any]:
    """Operator credit or debit. Audited, because it creates value by hand."""
    if app.state.members.get(user_id) is None:
        raise HTTPException(404, "unknown member")
    try:
        delta = int(payload.get("delta"))
    except (TypeError, ValueError):
        raise HTTPException(400, "delta 必须是整数") from None
    reason = str(payload.get("reason") or "").strip()[:100]
    try:
        balance = app.state.points.add(
            user_id, delta, "admin.adjust", ref=reason, actor=user)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    app.state.members.audit(user, "points.adjust", user_id,
                            f"delta={delta} reason={reason}")
    return {"emby_user_id": user_id, "balance": balance,
            "ledger": app.state.points.ledger(user_id, 20)}


# ---- shop -------------------------------------------------------------------
@app.get("/api/shop/items", dependencies=[Depends(_auth)])
async def shop_items(enabled_only: bool = False) -> list[dict[str, Any]]:
    return app.state.shop.items(enabled_only=enabled_only, include_private=True)


@app.post("/api/shop/items", dependencies=[Depends(_auth)])
async def shop_item_create(payload: dict[str, Any] = Body(...),  # noqa: B008
                           user: str = Depends(_auth)) -> dict[str, Any]:
    try:
        return app.state.shop.create(payload, actor=user)
    except ShopError as exc:
        raise HTTPException(400, str(exc)) from None


@app.put("/api/shop/items/{item_id}", dependencies=[Depends(_auth)])
async def shop_item_update(item_id: int, payload: dict[str, Any] = Body(...),  # noqa: B008
                           user: str = Depends(_auth)) -> dict[str, Any]:
    try:
        return app.state.shop.update(item_id, payload, actor=user)
    except KeyError:
        raise HTTPException(404, "unknown item") from None
    except ShopError as exc:
        raise HTTPException(400, str(exc)) from None


@app.delete("/api/shop/items/{item_id}", dependencies=[Depends(_auth)])
async def shop_item_delete(item_id: int,
                           user: str = Depends(_auth)) -> dict[str, Any]:
    if not app.state.shop.delete(item_id, actor=user):
        raise HTTPException(404, "unknown item")
    return {"ok": True}


@app.get("/api/shop/orders", dependencies=[Depends(_auth)])
async def shop_orders(user_id: str | None = None,
                      limit: int = 50) -> list[dict[str, Any]]:
    return app.state.shop.orders(user_id=user_id, limit=limit)


# Administrative UI only. Members use the bot and the same business services.
@app.get('/api/economy/members/{user_id}', dependencies=[Depends(_auth)])
async def economy_member(user_id: str):
    return {"inventory": app.state.inventory.items(user_id),"titles": app.state.titles.titles(user_id),
                "tags": app.state.titles.states(user_id)}


@app.post('/api/economy/members/{user_id}/titles', dependencies=[Depends(_auth)])
async def economy_title_grant(user_id: str, payload: dict[str, Any] = Body(...), user: str = Depends(_auth)):  # noqa: B008
    try:
        return app.state.titles.grant(user_id,payload.get('tag'),payload.get('days',0),actor=user)
    except ValueError as exc:
        raise HTTPException(400,str(exc)) from None


@app.delete('/api/economy/members/{user_id}/titles/{title_id}', dependencies=[Depends(_auth)])
async def economy_title_revoke(user_id: str,title_id: int,user: str = Depends(_auth)):
    try:
        return await app.state.titles.revoke(user_id,title_id,actor=user)
    except ValueError as exc:
        raise HTTPException(400,str(exc)) from None


@app.post('/api/economy/members/{user_id}/titles/retry', dependencies=[Depends(_auth)])
async def economy_title_retry(user_id: str):
    await app.state.titles.sync(user_id)
    return app.state.titles.states(user_id)


# ---- media requests ---------------------------------------------------------
def _enrich_request_requester(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    member = app.state.members.get(row["emby_user_id"]) if row.get("emby_user_id") else None
    tid = str((member or {}).get("tg_user_id") or row.get("tg_user_id") or "")
    tg_bot = getattr(app.state, "telegram", None)
    profile = (getattr(tg_bot, "_tg_profiles", None) or {}).get(tid) or {}
    out["tg_user_id"] = tid
    out["tg_display_name"] = str((member or {}).get("tg_display_name") or profile.get("display_name") or "").strip()
    out["tg_username"] = str((member or {}).get("tg_username") or profile.get("username") or "").strip().lstrip("@")
    return out


@app.get("/api/requests", dependencies=[Depends(_auth)])
async def requests_list(status: str | None = None, limit: int = 100, offset: int = 0,
                        media_type: str | None = None, search: str = '') -> list[dict[str, Any]]:
    try:
        rows = app.state.requests.list(status=parse_status(status), limit=limit, offset=offset,
                                       media_type=media_type, search=search)
        return [_enrich_request_requester(r) for r in rows]
    except (RequestError, ConfigError) as exc:
        raise HTTPException(400, str(exc)) from None


@app.get("/api/requests/stats", dependencies=[Depends(_auth)])
async def requests_stats() -> dict[str, Any]:
    return app.state.requests.stats()


@app.get("/api/requests/{request_id}", dependencies=[Depends(_auth)])
async def requests_detail(request_id: int, offset: int = 0) -> dict[str, Any]:
    row = app.state.requests.get(request_id)
    if not row:
        raise HTTPException(404, '求片记录不存在')
    return dict(_enrich_request_requester(row),
                events=app.state.requests.events(request_id, internal=True, limit=21, offset=offset),
                notifications=app.state.requests.notification_status(request_id))


@app.post("/api/requests/{request_id}/claim", dependencies=[Depends(_auth)])
@app.post("/api/requests/{request_id}/resolve", dependencies=[Depends(_auth)])
async def requests_legacy_disabled(request_id: int) -> dict[str, Any]:
    raise HTTPException(410, '旧接单/二次处理接口已停用，请刷新后直接接受或拒绝待处理请求')


def _request_revision(payload: dict[str, Any]) -> int:
    revision = payload.get('revision')
    if type(revision) is not int or revision < 1:
        raise HTTPException(400, '需要当前工单 revision，请刷新')
    return revision


@app.post("/api/requests/{request_id}/accept", dependencies=[Depends(_auth)])
async def requests_accept(request_id: int, payload: dict[str, Any] = Body(...),  # noqa: B008
                          user: str = Depends(_auth)) -> dict[str, Any]:
    try:
        result = app.state.requests.finish(request_id, user, 'accepted',
                    revision=_request_revision(payload), panel_admin=True)
    except RequestError as exc:
        raise HTTPException(409, str(exc)) from None
    await _notify_request_resolved(result['request'])
    return result


@app.post("/api/requests/{request_id}/reject", dependencies=[Depends(_auth)])
async def requests_reject(request_id: int, payload: dict[str, Any] = Body(...),  # noqa: B008
                          user: str = Depends(_auth)) -> dict[str, Any]:
    try:
        result = app.state.requests.finish(request_id, user, 'rejected', note=str(payload.get('note') or ''),
                    revision=_request_revision(payload), panel_admin=True)
    except RequestError as exc:
        raise HTTPException(409, str(exc)) from None
    await _notify_request_resolved(result['request'])
    return result


@app.post("/api/requests/{request_id}/messages", dependencies=[Depends(_auth)])
async def requests_message(request_id: int, payload: dict[str, Any] = Body(...),  # noqa: B008
                           user: str = Depends(_auth)) -> dict[str, Any]:
    key = str(payload.get('key') or '')
    if not key or len(key) > 100 or type(payload.get('internal', False)) is not bool:
        raise HTTPException(400, '需要消息幂等 key 和布尔 internal')
    try:
        row = app.state.requests.message(request_id, user, str(payload.get('body') or ''),
            staff=True, internal=payload.get('internal', False), revision=_request_revision(payload),
            key=f'web:{request_id}:{user}:{key}', panel_admin=True)
    except RequestError as exc:
        raise HTTPException(409, str(exc)) from None
    await _notify_request_resolved(row)
    return row


@app.post("/api/requests/{request_id}/correct", dependencies=[Depends(_auth)])
async def requests_correct(request_id: int, payload: dict[str, Any] = Body(...),  # noqa: B008
                           user: str = Depends(_auth)) -> dict[str, Any]:
    try:
        row = app.state.requests.correct(request_id, user, str(payload.get('status') or ''),
                str(payload.get('reason') or ''), _request_revision(payload), panel_admin=True)
    except RequestError as exc:
        raise HTTPException(409, str(exc)) from None
    await _notify_request_resolved(row)
    return row


@app.post("/api/requests/{request_id}/refund", dependencies=[Depends(_auth)])
async def requests_refund(request_id: int, payload: dict[str, Any] = Body(...),  # noqa: B008
                          user: str = Depends(_auth)) -> dict[str, Any]:
    try:
        return app.state.requests.refund(request_id, user, str(payload.get('reason') or ''), panel_admin=True)
    except RequestError as exc:
        raise HTTPException(409, str(exc)) from None


@app.post("/api/requests/{request_id}/notifications/retry", dependencies=[Depends(_auth)])
async def requests_retry(request_id: int) -> dict[str, Any]:
    if not app.state.requests.get(request_id):
        raise HTTPException(404, '求片记录不存在')
    app.state.requests.retry_notifications(request_id)
    await _notify_request_resolved(app.state.requests.get(request_id))
    return {'ok': True, 'notifications': app.state.requests.notification_status(request_id)}


async def _notify_request_resolved(request: dict[str, Any]) -> None:
    # The durable outbox remains pending when transport fails; no repeated mutation.
    with contextlib.suppress(Exception):
        await app.state.telegram.notify_request_resolved(request)


@app.get("/api/settings/membership", dependencies=[Depends(_auth)])
async def membership_get() -> dict[str, Any]:
    return app.state.settings_service.membership_config()


@app.put("/api/settings/membership", dependencies=[Depends(_auth)])
async def membership_save(payload: dict[str, Any] = Body(...),  # noqa: B008
                          user: str = Depends(_auth)) -> dict[str, Any]:
    saved = app.state.settings_service.save_membership(payload)
    app.state.members.audit(user, "settings.membership", "",
                            f"enforcement={saved['enforcement_enabled']}")
    return saved


@app.get("/emby/Items/{item_id}/Images/{image_type}", include_in_schema=False)
async def cached_image(item_id: str, image_type: str, request: Request) -> Response:
    """Serve Emby artwork from local disk.

    A library grid fires dozens of poster requests and Emby re-derives each one
    every time. Point the front door here and repeat views become disk reads,
    freeing Emby's CPU exactly when the UI needs to feel instant.

    Unknown image types fall through to Emby rather than erroring: this sits on
    a public path, so it must never be the reason artwork disappears.
    """
    origin = app.state.settings_service.emby_config().get("url", "").rstrip("/")
    query = dict(request.query_params)
    passthrough = f"{origin}/emby/Items/{item_id}/Images/{image_type}"
    if query:
        passthrough = f"{passthrough}?{urlencode(query)}"

    cfg = app.state.settings_service.image_cache_config()
    if not cfg["enabled"] or image_type not in ALLOWED_IMAGE_TYPES or not origin:
        return RedirectResponse(passthrough, status_code=302)

    # Item IDs are unique within a server, not across separately configured
    # origins. Keep old cache entries for normal expiry, but never reuse them
    # for a different server's item with the same ID.
    key = _digest(origin + "\n" + app.state.images.key(item_id, image_type, query))

    async def produce() -> tuple[bytes, str, str] | None:
        emby_cfg = app.state.settings_service.emby_config()
        headers = {"X-Emby-Token": emby_cfg.get("api_key", "")}
        async with httpx.AsyncClient(
                timeout=20, verify=bool(emby_cfg.get("verify_ssl", True))) as client:
            r = await client.get(passthrough, headers=headers)
            if r.status_code != 200 or not r.content:
                return None
            return (r.content,
                    r.headers.get("content-type", "image/jpeg"),
                    r.headers.get("etag", ""))

    result = await app.state.images.fetch(key, produce)
    if not result:
        # Cache miss and upstream had nothing: let Emby answer directly so a
        # transient failure never becomes a permanently broken image.
        return RedirectResponse(passthrough, status_code=302)

    data, content_type, etag = result
    # Honour conditional requests: browsers revalidate artwork constantly, and
    # a 304 avoids re-sending megabytes of posters on every page load.
    if etag and request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    headers = {
        "Cache-Control": "public, max-age=604800",
        "X-Mediadeck-Cache": "hit",
    }
    if etag:
        headers["ETag"] = etag
    return Response(content=data, media_type=content_type, headers=headers)


activity_api.register(app, _auth)
miniapp.register(app)
register_game_admin(app, _auth)
