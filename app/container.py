"""Application service container wiring repositories, clients, services, and scheduler."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.clients.qbittorrent import QbClientPool
from app.clients.rss import RssClient
from app.db.connection import Database
from app.db.repositories import (
    DownloadsRepo,
    EmbyRepo,
    FeedsRepo,
    GapIgnoresRepo,
    GapScanRecordsRepo,
    LowRatingAlertsRepo,
    PendingIdentRepo,
    QbRepo,
    RenamerRepo,
    RssItemsRepo,
    RssRulesRepo,
    SettingsRepo,
    SubscriptionsRepo,
    TmdbCatalogRepo,
    TmdbMappingsRepo,
)
from app.services.cd2_cleanup_service import Cd2CleanupService
from app.services.hotlist_service import HotlistService
from app.services.library_service import LibraryService
from app.services.media_wall_service import MediaWallService
from app.services.qb_manager_service import QbManagerService
from app.services.renamer_service import RenamerService
from app.services.rss_rule_service import RssRuleService
from app.services.scheduler import BackgroundScheduler
from app.services.tmdb_resolver import TmdbResolver


@dataclass
class ServiceContainer:
    """Holds initialized repositories, clients, services, and background scheduler."""

    db: Database
    settings_repo: SettingsRepo
    feeds_repo: FeedsRepo
    rss_items_repo: RssItemsRepo
    catalog_repo: TmdbCatalogRepo
    mappings_repo: TmdbMappingsRepo
    subs_repo: SubscriptionsRepo
    pending_ident_repo: PendingIdentRepo
    low_rating_alerts_repo: LowRatingAlertsRepo
    downloads_repo: DownloadsRepo
    qb_repo: QbRepo
    renamer_repo: RenamerRepo
    emby_repo: EmbyRepo
    gap_ignores_repo: GapIgnoresRepo
    gap_records_repo: GapScanRecordsRepo
    rss_rules_repo: RssRulesRepo
    qb_pool: QbClientPool
    rss_client: RssClient
    tmdb_resolver: TmdbResolver
    library_service: LibraryService
    wall_service: MediaWallService
    rss_rule_service: RssRuleService
    qb_manager_service: QbManagerService
    renamer_service: RenamerService
    cd2_cleanup_service: Cd2CleanupService
    hotlist_service: HotlistService
    scheduler: BackgroundScheduler


def build_container(db: Database, *, data_dir: Path | None = None) -> ServiceContainer:
    """Wire all clean-slate media-hub repositories and services."""
    base_dir = data_dir or db.db_path.parent
    posters_dir = base_dir / "posters"
    icons_dir = base_dir / "icons"

    settings_repo = SettingsRepo(db)
    feeds_repo = FeedsRepo(db)
    rss_items_repo = RssItemsRepo(db)
    catalog_repo = TmdbCatalogRepo(db)
    mappings_repo = TmdbMappingsRepo(db)
    subs_repo = SubscriptionsRepo(db)
    pending_ident_repo = PendingIdentRepo(db)
    low_rating_alerts_repo = LowRatingAlertsRepo(db)
    downloads_repo = DownloadsRepo(db)
    qb_repo = QbRepo(db)
    renamer_repo = RenamerRepo(db)
    emby_repo = EmbyRepo(db)
    gap_ignores_repo = GapIgnoresRepo(db)
    gap_records_repo = GapScanRecordsRepo(db)
    rss_rules_repo = RssRulesRepo(db)

    qb_pool = QbClientPool()
    rss_client = RssClient()

    tmdb_resolver = TmdbResolver(
        settings_repo=settings_repo,
        catalog_repo=catalog_repo,
        mappings_repo=mappings_repo,
        emby_repo=emby_repo,
        posters_dir=posters_dir,
    )
    library_service = LibraryService(
        settings_repo=settings_repo,
        emby_repo=emby_repo,
        catalog_repo=catalog_repo,
        gap_ignores_repo=gap_ignores_repo,
        tmdb_resolver=tmdb_resolver,
        renamer_repo=renamer_repo,
        subs_repo=subs_repo,
        gap_records_repo=gap_records_repo,
    )
    qb_manager_service = QbManagerService(
        settings_repo,
        qb_repo,
        qb_pool,
        pending_ident_repo=pending_ident_repo,
        tmdb_resolver=tmdb_resolver,
        downloads_repo=downloads_repo,
        rss_rules_repo=rss_rules_repo,
        emby_repo=emby_repo,
    )
    wall_service = MediaWallService(
        settings_repo=settings_repo,
        feeds_repo=feeds_repo,
        rss_items_repo=rss_items_repo,
        catalog_repo=catalog_repo,
        subs_repo=subs_repo,
        pending_ident_repo=pending_ident_repo,
        downloads_repo=downloads_repo,
        qb_repo=qb_repo,
        renamer_repo=renamer_repo,
        emby_repo=emby_repo,
        qb_pool=qb_pool,
        rss_client=rss_client,
        tmdb_resolver=tmdb_resolver,
        icons_dir=icons_dir,
        gap_ignores_repo=gap_ignores_repo,
        low_rating_alerts_repo=low_rating_alerts_repo,
    )
    wall_service.qb_manager_service = qb_manager_service
    qb_manager_service.wall_service = wall_service
    library_service.wall_service = wall_service
    rss_rule_service = RssRuleService(
        settings_repo=settings_repo,
        feeds_repo=feeds_repo,
        rss_items_repo=rss_items_repo,
        rss_rules_repo=rss_rules_repo,
        downloads_repo=downloads_repo,
        qb_repo=qb_repo,
        qb_pool=qb_pool,
    )
    wall_service.rss_ingest._run_rss_rules_cb = rss_rule_service.run_rules
    wall_service.rss_ingest.rss_rules_repo = rss_rules_repo
    wall_service.planner.rss_rules_repo = rss_rules_repo

    renamer_service = RenamerService(
        settings_repo,
        renamer_repo,
        qb_repo,
        qb_pool,
        tmdb_resolver=tmdb_resolver,
        rss_items_repo=rss_items_repo,
        downloads_repo=downloads_repo,
        tmdb_mappings_repo=mappings_repo,
        pending_ident_repo=pending_ident_repo,
        rss_rules_repo=rss_rules_repo,
    )
    rss_rule_service.renamer_service = renamer_service
    qb_manager_service.renamer_service = renamer_service
    wall_service.renamer_service = renamer_service
    cd2_cleanup_service = Cd2CleanupService(
        settings_repo=settings_repo,
        qb_repo=qb_repo,
        downloads_repo=downloads_repo,
        qb_pool=qb_pool,
        emby_repo=emby_repo,
        renamer_repo=renamer_repo,
        tmdb_resolver=tmdb_resolver,
        library_service=library_service,
    )
    wall_service.cd2_cleanup_service = cd2_cleanup_service
    hotlist_service = HotlistService(
        settings_repo=settings_repo,
        catalog_repo=catalog_repo,
        mappings_repo=mappings_repo,
        subs_repo=subs_repo,
        emby_repo=emby_repo,
        rss_items_repo=rss_items_repo,
        downloads_repo=downloads_repo,
        tmdb_resolver=tmdb_resolver,
        wall_service=wall_service,
        low_rating_alerts_repo=low_rating_alerts_repo,
        cd2_cleanup_service=cd2_cleanup_service,
    )

    def _emby_sync_interval() -> int:
        emby_cfg = settings_repo.get("emby") or {}
        mins = max(5, int(emby_cfg.get("sync_interval_minutes", 15) or 15))
        return mins * 60

    def _run_emby_sync_and_reconcile() -> dict[str, Any]:
        res = library_service.sync_emby_library()
        if isinstance(res, dict) and res.get("status") == "ok":
            wall_service.sync_wall_state(refresh_tmdb=False)
        return res

    scheduler = BackgroundScheduler()
    scheduler.register(
        "emby_sync",
        _emby_sync_interval(),
        _run_emby_sync_and_reconcile,
        interval_fn=_emby_sync_interval,
    )
    scheduler.register("rss_poll", 60, wall_service.poll_all_feeds)
    scheduler.register("qb_watch", 3, renamer_service.watch_new_torrents, manual_triggerable=False)
    scheduler.register("qb_manager", 300, qb_manager_service.run_cycle)
    scheduler.register("renamer", 60, renamer_service.run_all)
    scheduler.register(
        "cd2_cleanup",
        300,
        lambda: cd2_cleanup_service.check_and_cleanup(execute=True, respect_cooldown=True),
    )
    scheduler.register("upgrade_cleanup", 300, wall_service.cleanup_superseded)
    scheduler.register("hotlist_sync", 1800, hotlist_service.run_scheduled_sync)

    return ServiceContainer(
        db=db,
        settings_repo=settings_repo,
        feeds_repo=feeds_repo,
        rss_items_repo=rss_items_repo,
        catalog_repo=catalog_repo,
        mappings_repo=mappings_repo,
        subs_repo=subs_repo,
        pending_ident_repo=pending_ident_repo,
        low_rating_alerts_repo=low_rating_alerts_repo,
        downloads_repo=downloads_repo,
        qb_repo=qb_repo,
        renamer_repo=renamer_repo,
        emby_repo=emby_repo,
        gap_ignores_repo=gap_ignores_repo,
        gap_records_repo=gap_records_repo,
        rss_rules_repo=rss_rules_repo,
        qb_pool=qb_pool,
        rss_client=rss_client,
        tmdb_resolver=tmdb_resolver,
        library_service=library_service,
        wall_service=wall_service,
        rss_rule_service=rss_rule_service,
        qb_manager_service=qb_manager_service,
        renamer_service=renamer_service,
        cd2_cleanup_service=cd2_cleanup_service,
        hotlist_service=hotlist_service,
        scheduler=scheduler,
    )
