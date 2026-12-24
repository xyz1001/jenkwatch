"""Configuration and monitored job list persistence."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path


def get_config_dir() -> Path:
    """Return cross-platform config directory for jenkwatch."""
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "jenkwatch"


def get_config_path() -> Path:
    return get_config_dir() / "config.json"


@dataclass
class MonitoredJob:
    name: str
    url: str


@dataclass
class AppConfig:
    jenkins_url: str = ""
    username: str = ""
    api_token: str = ""
    verify_tls: bool = True
    poll_interval_sec: int = 8
    notify_on_complete: bool = True
    theme: str = ""
    monitored_jobs: list[MonitoredJob] = field(default_factory=list)

    @property
    def is_configured(self) -> bool:
        return bool(self.jenkins_url.strip())

    def save(self, path: Path | None = None) -> None:
        target = path or get_config_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        data = asdict(self)
        target.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    @classmethod
    def load(cls, path: Path | None = None) -> AppConfig:
        target = path or get_config_path()
        if not target.exists():
            return cls()
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return cls()
        jobs = [
            MonitoredJob(name=item.get("name", ""), url=item.get("url", ""))
            for item in raw.get("monitored_jobs", [])
            if item.get("url")
        ]
        return cls(
            jenkins_url=raw.get("jenkins_url", ""),
            username=raw.get("username", ""),
            api_token=raw.get("api_token", ""),
            verify_tls=raw.get("verify_tls", True),
            poll_interval_sec=max(3, int(raw.get("poll_interval_sec", 8))),
            notify_on_complete=bool(raw.get("notify_on_complete", True)),
            theme=str(raw.get("theme", "")),
            monitored_jobs=jobs,
        )
