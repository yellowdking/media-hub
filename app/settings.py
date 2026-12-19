"""Runtime configuration from environment variables."""

import os
from dataclasses import dataclass
from pathlib import Path

APP_VERSION = "1.15.13"


@dataclass(frozen=True)
class AppSettings:
    """Process-level runtime paths and server settings."""

    data_dir: Path
    db_path: Path
    posters_dir: Path
    icons_dir: Path
    log_level: str
    port: int
    auth_password: str = ""


def get_settings() -> AppSettings:
    data_dir = Path(os.environ.get("DATA_DIR", "/data"))
    return AppSettings(
        data_dir=data_dir,
        db_path=data_dir / "media_hub.db",
        posters_dir=data_dir / "posters",
        icons_dir=data_dir / "icons",
        log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        port=int(os.environ.get("PORT", "18088")),
        auth_password=os.environ.get("AUTH_PASSWORD", "").strip(),
    )
