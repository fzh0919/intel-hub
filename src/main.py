"""Application composition root, secret-redacting logging, and reverse graceful shutdown (L5)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
import time
from collections.abc import Sequence
from typing import Any

from src.api.app import ApiServer, build_api_app
from src.bot.commands import BotCommands
from src.bot.handlers import BotHandler
from src.bot.telegram_client import TelegramClient
from src.briefing_service import BriefingService
from src.collectors.manager import CollectorManager
from src.common.time_utils import ms_to_iso_uk, now_utc_ms
from src.config import AppConfig, EnvSettings, load_app_config, load_settings
from src.dry_run import DryRunEdition, dry_run
from src.engine.dedup import DedupService
from src.engine.event_linker import EventLinker
from src.engine.event_pool import EventAwareIntelRepo
from src.engine.entity_normalizer import EntityNormalizer
from src.engine.query_service import QueryService
from src.engine.rate_limiter import RateLimiter
from src.liveness import Liveness
from src.ops_notifier import OpsNotifier
from src.pipeline.llm_client import LLMClient
from src.pipeline.web_search import TavilySearchClient
from src.pipeline.worker import BackgroundWorker
from src.redaction import redact_text
from src.source_registry import SourceRegistry
from src.scheduler import COMPONENTS as SCHEDULER_COMPONENTS, Scheduler
from src.storage.db.catalog_repo import CatalogRepo
from src.storage.db.core import IntelDatabase
from src.storage.db.digest_repo import DigestRepo
from src.storage.db.entity_repo import EntityRepo
from src.storage.db.intel_repo import IntelRepo
from src.storage.db.preference_repo import PreferenceRepo
from src.breaking_alerts import BreakingAlerts
from src.engine.preferences import PersonalizedIntelRepo
from src.storage.db.raw_repo import RawRepo
from src.storage.db.event_repo import EventRepo
from src.storage.db.state_repo import StateRepo
from src.storage.db.story_repo import StoryRepo
from src.storage.markdown_archive import MarkdownArchive
from src.version import __version__

logger = logging.getLogger(__name__)

_LOOP_MAX_SILENCE_SEC = 180.0
_WORKER_MAX_SILENCE_SEC = 1800.0  # one long article may take several slow model calls with retries


class SecretRedactingFilter(logging.Filter):
    """Logging filter that masks known secrets and Bearer/bot tokens."""

    def __init__(self, secrets: tuple[str, ...]) -> None:
        super().__init__()
        self._secrets = secrets

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        record.msg = redact_text(msg, self._secrets)
        record.args = ()
        return True


def configure_logging(secrets: tuple[str, ...] = ()) -> None:
    """Configure root stdout logging with secret redaction."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for existing in list(root.handlers):
        root.removeHandler(existing)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    handler.addFilter(SecretRedactingFilter(secrets))
    root.addHandler(handler)


class IntelHubApp:
    """Top-level L0-L5 orchestrator owning startup and reverse graceful shutdown."""

    def __init__(
        self,
        settings: EnvSettings,
        app_config: AppConfig,
        *,
        no_bot: bool = False,
        api_port_override: int | None = None,
    ) -> None:
        self.settings = settings
        self.app_config = app_config
        self.no_bot = no_bot
        self._started_mono = time.monotonic()
        self.liveness = Liveness(settings.INTEL_HEARTBEAT_PATH)
        secrets = settings.secret_values()

        self._init_storage_and_engine(settings, app_config)
        self._init_pipeline_and_collectors(settings, app_config, secrets)
        self._init_surface(settings, app_config, secrets, no_bot=no_bot, api_port_override=api_port_override)

    def _init_storage_and_engine(self, settings: EnvSettings, app_config: AppConfig) -> None:
        self.db = IntelDatabase(settings.INTEL_DB_PATH)
        self.raw_repo = RawRepo(self.db)
        self.intel_repo = IntelRepo(self.db)
        self.entity_repo = EntityRepo(self.db)
        self.digest_repo = DigestRepo(self.db)
        self.story_repo = StoryRepo(self.db)
        self.state_repo = StateRepo(self.db)
        self.event_repo = EventRepo(self.db)
        self.preference_repo = PreferenceRepo(self.db)
        self.markdown_archive = MarkdownArchive(settings.INTEL_ARCHIVE_DIR)

        alias_lookup = app_config.build_alias_lookup()
        self.dedup_service = DedupService(self.raw_repo)
        self.entity_normalizer = EntityNormalizer(alias_lookup)
        self.query_service = QueryService(
            self.intel_repo, self.entity_repo, self.digest_repo,
            alias_lookup=alias_lookup, story_repo=self.story_repo, event_repo=self.event_repo,
        )
        self.rate_limiter = RateLimiter(
            self.digest_repo,
            max_rpm=settings.LLM_MAX_RPM,
            daily_request_budget=settings.LLM_DAILY_REQUEST_BUDGET,
            daily_token_budget=settings.LLM_DAILY_TOKEN_BUDGET,
            reserved_ratio=settings.LLM_RESERVED_BUDGET_RATIO,
        )

    def _init_pipeline_and_collectors(
        self, settings: EnvSettings, app_config: AppConfig, secrets: tuple[str, ...]
    ) -> None:
        self.ops_notifier = OpsNotifier(settings.OPS_NOTIFY_URL, settings.OPS_NOTIFY_TOKEN, secrets=secrets)

        async def _collector_notify(severity: str, title: str, message: str) -> None:
            await self.ops_notifier.send(message, severity=severity, title=title, alert_key=title)  # type: ignore[arg-type]

        async def _model_switch(notice: str) -> None:
            await self.ops_notifier.send(notice, severity="WARN", title="模型端点切换", alert_key=notice[:20])

        self.collector_manager = CollectorManager(
            app_config.sources,
            self.raw_repo,
            self.dedup_service.ingest_if_new,
            notify_fn=_collector_notify,
            reddit_user_agent=settings.REDDIT_USER_AGENT,
            reddit_client_id=settings.REDDIT_CLIENT_ID,
            reddit_client_secret=settings.REDDIT_CLIENT_SECRET,
            github_token=settings.GITHUB_TOKEN,
            default_poll_interval_minutes=app_config.pipeline.collection_interval_minutes,
            max_sources_per_sweep=app_config.pipeline.max_sources_per_sweep,
            validator_store=self.state_repo,
            article_extractor=app_config.pipeline.article_extractor,
        )
        self.sources = SourceRegistry(app_config.sources, self.state_repo, self.collector_manager.set_sources)
        self.llm_client = LLMClient(
            settings,
            self.rate_limiter,
            self.digest_repo,
            worker_reasoning_effort=app_config.pipeline.worker_reasoning_effort,
            synthesis_reasoning_effort=app_config.pipeline.synthesis_reasoning_effort,
            on_switch=_model_switch,
        )
        self.web_search = TavilySearchClient(
            settings.tavily_api_keys(),
            digest_repo=self.digest_repo,
            monthly_limit_per_key=settings.TAVILY_MONTHLY_KEY_LIMIT,
            secrets=secrets,
        )
        self.worker = self._build_worker(settings, app_config, secrets)

    def _build_worker(
        self, settings: EnvSettings, app_config: AppConfig, secrets: tuple[str, ...]
    ) -> BackgroundWorker:
        async def _worker_alert(severity: str, message: str) -> None:
            await self.ops_notifier.send(message, severity=severity, alert_key="worker_failed_ceiling")  # type: ignore[arg-type]

        return BackgroundWorker(
            raw_repo=self.raw_repo,
            intel_repo=self.intel_repo,
            entity_normalizer=self.entity_normalizer,
            llm_client=self.llm_client,
            rate_limiter=self.rate_limiter,
            triage_min_score=app_config.pipeline.triage_min_score,
            prompt_version=app_config.pipeline.prompt_version,
            model_name=settings.LLM_MODEL,
            poll_seconds=app_config.pipeline.worker_poll_seconds,
            peak_poll_seconds=app_config.pipeline.worker_peak_poll_seconds,
            peak_extract_batch=app_config.pipeline.worker_peak_extract_batch,
            peak_triage_batch=app_config.pipeline.worker_peak_triage_batch,
            peak_windows_utc=app_config.pipeline.llm_peak_windows_utc,
            triage_request_size=app_config.pipeline.triage_request_size,
            event_linker=EventLinker(self.event_repo) if app_config.pipeline.event_merging != "off" else None,
            secrets=secrets,
            on_ops_alert=_worker_alert,
            on_alive=lambda: self.liveness.beat("worker"),
        )

    def _build_briefings(self, settings: EnvSettings, app_config: AppConfig) -> BriefingService:
        candidates: Any = self.intel_repo
        if app_config.pipeline.event_merging == "on":
            candidates = EventAwareIntelRepo(self.intel_repo, self.event_repo)
        return BriefingService(
            llm_client=self.llm_client,
            intel_repo=PersonalizedIntelRepo(candidates, self.preference_repo),
            digest_repo=self.digest_repo,
            markdown_archive=self.markdown_archive,
            telegram_client=self.telegram_client,
            ops_notifier=self.ops_notifier,
            settings=settings,
            pipeline_config=app_config.pipeline,
            digest_min_score=app_config.pipeline.digest_min_score,
            story_repo=self.story_repo,
            web_search=self.web_search,
            raw_repo=self.raw_repo,
            state_repo=self.state_repo,
            excluded_source_ids=app_config.digest_excluded_source_ids(),
            on_progress=lambda: self.liveness.beat("briefing"),
        )

    def _build_bot(self, settings: EnvSettings, app_config: AppConfig, secrets: tuple[str, ...]) -> BotHandler:
        commands = BotCommands(
            collector_manager=self.collector_manager,
            query_service=self.query_service,
            raw_repo=self.raw_repo,
            digest_repo=self.digest_repo,
            rate_limiter=self.rate_limiter,
            llm_client=self.llm_client,
            db=self.db,
            briefings=self.briefings,
            web_search=self.web_search,
            qa_web_mode=app_config.pipeline.qa_web_mode,
            state=self.state_repo,
            source_registry=self.sources,
            preferences=self.preference_repo,
        )
        assert self.telegram_client is not None
        return BotHandler(
            telegram_client=self.telegram_client,
            commands=commands,
            allowed_chat_id=settings.TELEGRAM_CHAT_ID,
            ops_notifier=self.ops_notifier,
            secrets=secrets,
            state=self.state_repo,
            on_alive=lambda: self.liveness.beat("bot"),
        )

    def _init_surface(
        self,
        settings: EnvSettings,
        app_config: AppConfig,
        secrets: tuple[str, ...],
        *,
        no_bot: bool,
        api_port_override: int | None,
    ) -> None:
        self.telegram_client = None if no_bot else TelegramClient(settings.TELEGRAM_BOT_TOKEN, secrets=secrets)
        self.briefings = self._build_briefings(settings, app_config)
        self.bot_handler = None if no_bot else self._build_bot(settings, app_config, secrets)
        self.scheduler = Scheduler(
            briefings=self.briefings,
            collector_manager=self.collector_manager,
            digest_repo=self.digest_repo,
            db=self.db,
            ops_notifier=self.ops_notifier,
            settings=settings,
            pipeline_config=app_config.pipeline,
            beat_fn=self.liveness.beat,
            alerts=BreakingAlerts(
                intel_repo=self.intel_repo, event_repo=self.event_repo, preferences=self.preference_repo,
                state=self.state_repo, telegram_client=self.telegram_client, chat_id=settings.TELEGRAM_CHAT_ID,
                excluded_source_ids=app_config.digest_excluded_source_ids()),
        )
        api_app = build_api_app(
            ingest_token=settings.INTEL_INGEST_TOKEN,
            read_token=settings.INTEL_READ_TOKEN,
            dedup_service=self.dedup_service,
            query_service=self.query_service,
            db=self.db,
            raw_repo=self.raw_repo,
            catalog=CatalogRepo(self.db),
            secrets=secrets,
            started_mono=self._started_mono,
            ops_notifier=self.ops_notifier,
        )
        port = settings.INTEL_API_PORT if api_port_override is None else api_port_override
        self.api_server = ApiServer(api_app, host=settings.INTEL_API_HOST, port=port)

    async def start(self) -> None:
        """Initialize DB and start HTTP API, worker, scheduler, and optional Telegram bot."""
        await self.db.init()
        await self.sources.load()
        await self.api_server.start()
        self.liveness.register("worker", max_silence_sec=_WORKER_MAX_SILENCE_SEC)
        self.worker.start()
        for component in SCHEDULER_COMPONENTS:
            self.liveness.register(component, max_silence_sec=_LOOP_MAX_SILENCE_SEC)
        self.scheduler.start()
        if self.bot_handler is not None:
            self.liveness.register("bot", max_silence_sec=_LOOP_MAX_SILENCE_SEC)
            self.bot_handler.start()
        enabled_sources = sum(1 for item in self.sources.list_all() if item.config.enabled)
        started_uk = ms_to_iso_uk(now_utc_ms())
        await self.ops_notifier.send(
            (
                f"Intel Hub 个人情报中枢 v{__version__} 已于 {started_uk} 启动就绪"
                f"（启用信源 {enabled_sources} 个，日预算 {self.settings.LLM_DAILY_TOKEN_BUDGET:,} tokens）。"
            ),
            severity="INFO",
            title=f"v{__version__} 启动上线",
            alert_key="intel_hub_startup",
            cooldown_sec=60,
        )
        logger.info("IntelHubApp started (no_bot=%s, api_port=%s)", self.no_bot, self.api_server.port)

    async def close(self) -> None:
        """Reverse graceful shutdown: API -> bot & scheduler -> worker -> HTTP clients -> SQLite."""
        steps: list[tuple[str, object]] = [("api_server", self.api_server.close())]
        if self.bot_handler is not None:
            steps.append(("bot_handler", self.bot_handler.close()))
        steps.extend([
            ("scheduler", self.scheduler.close()),
            ("worker", self.worker.close()),
            ("collector_manager", self.collector_manager.close()),
            ("web_search", self.web_search.close()),
            ("llm_client", self.llm_client.close()),
        ])
        if self.telegram_client is not None:
            steps.append(("telegram_client", self.telegram_client.close()))
        steps.extend([
            ("ops_notifier", self.ops_notifier.close()),
            ("db", self.db.close()),
        ])

        for name, coro in steps:
            try:
                await coro  # type: ignore[misc]
            except Exception as exc:
                logger.warning("Shutdown step '%s' raised: %s", name, redact_text(str(exc), self.settings.secret_values()))


async def run_dry(edition: DryRunEdition) -> None:
    """Write one issue and print it; the service itself may keep running next to this."""
    settings = load_settings()
    configure_logging(settings.secret_values())
    logging.getLogger().setLevel(logging.WARNING)
    app_config = load_app_config(settings.INTEL_CONFIG_PATH)
    app_config.activate()
    app = IntelHubApp(settings, app_config, no_bot=True)
    try:
        await app.db.init()
        print(await dry_run(app.briefings, app.digest_repo, edition))
    finally:
        await app.close()


async def run_forever(*, no_bot: bool = False) -> None:
    """Run IntelHubApp until SIGTERM or SIGINT."""
    settings = load_settings()
    configure_logging(settings.secret_values())
    app_config = load_app_config(settings.INTEL_CONFIG_PATH)
    app_config.activate()
    app = IntelHubApp(settings, app_config, no_bot=no_bot)
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await app.start()
        await stop_event.wait()
    finally:
        await app.close()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint supporting --no-bot for local development."""
    parser = argparse.ArgumentParser(description="Intel Hub 24/7 intelligence service")
    parser.add_argument("--no-bot", action="store_true", help="Disable Telegram Long Polling")
    parser.add_argument(
        "--dry-run", choices=("am", "pm", "weekly"), help="Write one issue and print it; nothing is sent or stored")
    args = parser.parse_args(argv)
    try:
        asyncio.run(run_dry(args.dry_run) if args.dry_run else run_forever(no_bot=args.no_bot))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
