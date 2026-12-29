"""Domain-scoped SQLite repositories for media-hub."""

from app.db.repos.core import (
    LowRatingAlertsRepo,
    PendingIdentRepo,
    SettingsRepo,
    TmdbCatalogRepo,
    TmdbMappingsRepo,
)
from app.db.repos.downloader import QbRepo, RenamerRepo
from app.db.repos.library import EmbyRepo, GapIgnoresRepo, GapScanRecordsRepo
from app.db.repos.rss import FeedsRepo, RssItemsRepo, RssRulesRepo
from app.db.repos.subscriptions import DownloadsRepo, SubscriptionsRepo

__all__ = [
    "DownloadsRepo",
    "EmbyRepo",
    "FeedsRepo",
    "GapIgnoresRepo",
    "GapScanRecordsRepo",
    "LowRatingAlertsRepo",
    "PendingIdentRepo",
    "QbRepo",
    "RenamerRepo",
    "RssItemsRepo",
    "RssRulesRepo",
    "SettingsRepo",
    "SubscriptionsRepo",
    "TmdbCatalogRepo",
    "TmdbMappingsRepo",
]
