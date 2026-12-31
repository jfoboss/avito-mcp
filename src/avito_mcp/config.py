"""Settings read from environment variables."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

CHROME_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
)


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value).expanduser() if value else default


def default_chrome() -> Path:
    """First installed Chrome/Chromium; otherwise the usual path for this OS."""
    for candidate in CHROME_CANDIDATES:
        if Path(candidate).exists():
            return Path(candidate)
    found = shutil.which("chrome") or shutil.which("google-chrome") or shutil.which("chromium")
    if found:
        return Path(found)
    if os.name == "nt":
        return Path(CHROME_CANDIDATES[0])
    if hasattr(os, "uname") and os.uname().sysname == "Darwin":
        return Path(CHROME_CANDIDATES[2])
    return Path(CHROME_CANDIDATES[3])


@dataclass(frozen=True)
class Config:
    home: Path
    profile_dir: Path
    chrome_binary: Path
    cdp_port: int
    min_nav_interval: float
    cooldown_seconds: int
    shots_dir: Path
    database_path: Path
    upload_roots: tuple[Path, ...]
    download_root: Path
    chrome_args: tuple[str, ...]
    before_start_cmd: str
    after_idle_cmd: str
    idle_seconds: int
    transport: str
    http_host: str
    http_port: int
    api_client_id: str = field(default="", repr=False)
    api_client_secret: str = field(default="", repr=False)
    api_timeout: float = 30.0

    @property
    def cdp_url(self) -> str:
        return f"http://127.0.0.1:{self.cdp_port}"

    @property
    def api_configured(self) -> bool:
        return bool(self.api_client_id and self.api_client_secret)


def load_config() -> Config:
    home = _env_path("AVITO_MCP_HOME", Path.home() / ".avito-mcp")
    upload_default = home / "uploads"
    roots_value = os.environ.get("AVITO_MCP_UPLOAD_ROOTS", "")
    upload_roots = tuple(
        Path(value).expanduser() for value in roots_value.split(os.pathsep) if value.strip()
    ) or (upload_default,)
    return Config(
        home=home,
        profile_dir=_env_path("AVITO_MCP_PROFILE", home / "chrome-profile"),
        chrome_binary=_env_path("AVITO_MCP_CHROME", default_chrome()),
        cdp_port=int(os.environ.get("AVITO_MCP_PORT", "9333")),
        min_nav_interval=float(os.environ.get("AVITO_MCP_MIN_INTERVAL", "5")),
        cooldown_seconds=int(os.environ.get("AVITO_MCP_COOLDOWN_SECONDS", "1200")),
        shots_dir=home / "screenshots",
        database_path=_env_path("AVITO_MCP_DATABASE", home / "avito.db"),
        upload_roots=upload_roots,
        download_root=_env_path("AVITO_MCP_DOWNLOAD_ROOT", home / "downloads"),
        chrome_args=tuple(os.environ.get("AVITO_MCP_CHROME_ARGS", "").split()),
        before_start_cmd=os.environ.get("AVITO_MCP_BEFORE_START", ""),
        after_idle_cmd=os.environ.get("AVITO_MCP_AFTER_IDLE", ""),
        idle_seconds=int(os.environ.get("AVITO_MCP_IDLE_SECONDS", "0")),
        transport=os.environ.get("AVITO_MCP_TRANSPORT", "stdio"),
        http_host=os.environ.get("AVITO_MCP_HTTP_HOST", "127.0.0.1"),
        http_port=int(os.environ.get("AVITO_MCP_HTTP_PORT", "8793")),
        api_client_id=os.environ.get("AVITO_CLIENT_ID", ""),
        api_client_secret=os.environ.get("AVITO_CLIENT_SECRET", ""),
        api_timeout=float(os.environ.get("AVITO_API_TIMEOUT", "30")),
    )
