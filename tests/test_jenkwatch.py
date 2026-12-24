"""Unit tests for jenkwatch."""

from __future__ import annotations

import time
from pathlib import Path

from jenkwatch.app import JenkWatchApp, format_progress_bar
from jenkwatch.config import AppConfig, MonitoredJob
from jenkwatch.jenkins import normalize_git_url, parse_build_json, parse_description, parse_description_links
from jenkwatch.models import BuildStatus


def test_parse_description_with_html_link() -> None:
    raw = '构建产物: <a href="https://artifactory.example.com/pkg.zip">App_v1.2.3.zip</a>'
    text, url = parse_description(raw)
    assert text == "构建产物: App_v1.2.3.zip"
    assert url == "https://artifactory.example.com/pkg.zip"


def test_parse_description_multiline_html_to_single_line() -> None:
    raw = "<p>分支: main</p><p>版本: <b>1.0.0</b><br/>产物: <a href='https://dl.example.com/a.exe'>a.exe</a></p>"
    text, url = parse_description(raw)
    assert "\n" not in text
    assert text == "分支: main | 版本: 1.0.0 | 产物: a.exe"
    assert url == "https://dl.example.com/a.exe"


def test_parse_description_multiple_links() -> None:
    raw = '<a href="https://dl.example.com/win.exe">Win安装包</a> | <a href="https://dl.example.com/mac.dmg">Mac安装包</a>'
    links = parse_description_links(raw)
    assert links == [
        ("Win安装包", "https://dl.example.com/win.exe"),
        ("Mac安装包", "https://dl.example.com/mac.dmg"),
    ]


def test_parse_build_json_building_and_commit() -> None:
    now_ms = int(time.time() * 1000)
    payload = {
        "number": 42,
        "url": "https://ci.example.com/job/App/job/main/42/",
        "timestamp": now_ms - 30_000,
        "building": True,
        "result": None,
        "estimatedDuration": 60_000,
        "description": '<a href="https://dl.example.com/1.exe">Installer</a>',
        "changeSets": [
            {
                "items": [
                    {
                        "commitId": "abcdef1234567890",
                        "msg": "fix: resolve crash on startup",
                        "author": {"fullName": "Alice"},
                    }
                ]
            }
        ],
        "culprits": [{"fullName": "Bob"}],
        "actions": [{"remoteUrls": ["git@git.example.com:team/app.git"]}],
    }
    rec = parse_build_json(
        job_name="App",
        job_url="https://ci.example.com/job/App/",
        branch_name="main",
        target_url="https://ci.example.com/job/App/job/main/",
        data=payload,
    )
    assert rec.build_number == 42
    assert rec.status == BuildStatus.BUILDING
    assert 40 <= rec.progress_pct <= 65
    assert rec.commit_id == "abcdef12"
    assert rec.commit_message == "fix: resolve crash on startup"
    assert rec.author == "Bob"
    assert rec.description == "Installer"
    assert rec.description_url == "https://dl.example.com/1.exe"
    assert rec.git_url == "https://git.example.com/team/app"


def test_normalize_git_url() -> None:
    assert normalize_git_url("https://github.com/user/repo.git") == "https://github.com/user/repo"
    assert normalize_git_url("git@gitlab.example.com:group/proj.git") == "https://gitlab.example.com/group/proj"
    assert normalize_git_url("ssh://git@git.example.com/group/proj.git") == "https://git.example.com/group/proj"


def test_config_roundtrip(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    cfg = AppConfig(
        jenkins_url="https://jenkins.example.com/view/MyView",
        username="tester",
        api_token="secret-token",
        verify_tls=False,
        poll_interval_sec=5,
        notify_on_complete=True,
        theme="nord",
        monitored_jobs=[MonitoredJob(name="MyApp", url="https://jenkins.example.com/job/MyApp/")],
    )
    cfg.save(cfg_path)
    loaded = AppConfig.load(cfg_path)
    assert loaded.jenkins_url == "https://jenkins.example.com/view/MyView"
    assert loaded.username == "tester"
    assert loaded.api_token == "secret-token"
    assert loaded.verify_tls is False
    assert loaded.poll_interval_sec == 5
    assert loaded.theme == "nord"
    assert len(loaded.monitored_jobs) == 1
    assert loaded.monitored_jobs[0].name == "MyApp"


def test_format_progress_bar() -> None:
    assert format_progress_bar(50) == " 50%"
    assert format_progress_bar(100) == "100%"


async def test_tui_app_launches_cleanly(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    app = JenkWatchApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        # Unconfigured app opens SettingsScreen automatically
        assert app.screen_stack[-1].__class__.__name__ == "SettingsScreen"
        await pilot.press("escape")
        await pilot.pause()
        assert app.query_one("#builds-table") is not None
        app.theme = "nord"
        await pilot.pause()
        assert AppConfig.load().theme == "nord"
