"""Unit tests for jenkwatch."""

from __future__ import annotations

import time
from pathlib import Path

from jenkwatch.app import JenkWatchApp, format_progress_bar
from jenkwatch.config import AppConfig, MonitoredJob
from jenkwatch.jenkins import (
    _blue_ocean_run_candidates,
    normalize_git_url,
    parse_blue_ocean_nodes,
    parse_build_json,
    parse_description,
    parse_description_links,
    parse_wfapi_stages,
)
from jenkwatch.models import BuildRecord, BuildStatus, JobParameter
from jenkwatch.screens import (
    LinkPickerScreen,
    ParameterBuildScreen,
    ProjectPickerScreen,
    SettingsScreen,
    export_build_log_to_temp,
)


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


def test_parse_blue_ocean_nodes_with_parallel_branches() -> None:
    nodes = [
        {"id": "10", "displayName": "Config", "type": "STAGE", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 1400, "edges": [{"id": "20"}, {"id": "30"}]},
        {"id": "20", "displayName": "Debian12", "type": "PARALLEL", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 100, "edges": [{"id": "21"}]},
        {"id": "21", "displayName": "Debian12 Clean", "type": "STAGE", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 200, "edges": [{"id": "22"}]},
        {"id": "22", "displayName": "Debian12 Build", "type": "STAGE", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 5000, "edges": [{"id": "23"}, {"id": "26"}]},
        {"id": "23", "displayName": "Package and Archive", "type": "PARALLEL", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 100, "edges": [{"id": "24"}]},
        {"id": "24", "displayName": "Debian12 Package", "type": "STAGE", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 1700, "edges": [{"id": "25"}]},
        {"id": "25", "displayName": "Debian12 Archive", "type": "STAGE", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 1200, "edges": []},
        {"id": "26", "displayName": "Sentry", "type": "PARALLEL", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 100, "edges": [{"id": "27"}]},
        {"id": "27", "displayName": "Debian12 Sentry", "type": "STAGE", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 300, "edges": []},
        {"id": "30", "displayName": "Windows", "type": "PARALLEL", "state": "FINISHED", "result": "FAILURE", "durationInMillis": 100, "edges": [{"id": "31"}]},
        {"id": "31", "displayName": "Windows Build", "type": "STAGE", "state": "FINISHED", "result": "FAILURE", "durationInMillis": 3000, "edges": []},
    ]
    run_url = "https://ci.example.com/blue/rest/organizations/jenkins/pipelines/App/branches/main/runs/42"
    stages = parse_blue_ocean_nodes(nodes, run_url)
    assert len(stages) == 2
    assert stages[0].name == "Config"
    assert stages[1].name == "Parallel"
    assert [b.name for b in stages[1].children] == ["Debian12", "Windows"]
    debian = stages[1].children[0]
    assert [c.name for c in debian.children] == ["Debian12 Clean", "Debian12 Build", "Parallel"]
    nested_parallel = debian.children[2]
    assert [b.name for b in nested_parallel.children] == ["Package and Archive", "Sentry"]
    assert [c.name for c in nested_parallel.children[0].children] == ["Debian12 Package", "Debian12 Archive"]
    assert [c.name for c in nested_parallel.children[1].children] == ["Debian12 Sentry"]
    windows = stages[1].children[1]
    assert [c.name for c in windows.children] == ["Windows Build"]
    assert windows.status == BuildStatus.FAILURE


def test_parse_blue_ocean_nodes_flattened_parallel_reparenting() -> None:
    """Blue Ocean sometimes attaches all PARALLEL nodes to the outer Parallel fork."""
    nodes = [
        {"id": "1", "displayName": "Config", "type": "STAGE", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 1400, "edges": [{"id": "2"}]},
        {"id": "2", "displayName": "Parallel", "type": "STAGE", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 100, "edges": [{"id": "10"}, {"id": "20"}, {"id": "13"}, {"id": "16"}, {"id": "23"}, {"id": "26"}]},
        {"id": "10", "displayName": "Debian12", "type": "PARALLEL", "firstParent": "2", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 100, "edges": [{"id": "11"}]},
        {"id": "11", "displayName": "Debian12 Clean", "type": "STAGE", "firstParent": "10", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 200, "edges": [{"id": "12"}]},
        {"id": "12", "displayName": "Debian12 Build", "type": "STAGE", "firstParent": "11", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 5000, "edges": []},
        {"id": "13", "displayName": "Package and Archive", "type": "PARALLEL", "firstParent": "12", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 100, "edges": [{"id": "14"}]},
        {"id": "14", "displayName": "Debian12 Package", "type": "STAGE", "firstParent": "13", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 1700, "edges": []},
        {"id": "16", "displayName": "Sentry", "type": "PARALLEL", "firstParent": "12", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 100, "edges": []},
        {"id": "20", "displayName": "Windows", "type": "PARALLEL", "firstParent": "2", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 100, "edges": [{"id": "21"}]},
        {"id": "21", "displayName": "Windows Clean", "type": "STAGE", "firstParent": "20", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 100, "edges": [{"id": "22"}]},
        {"id": "22", "displayName": "Windows Build", "type": "STAGE", "firstParent": "21", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 6000, "edges": []},
        {"id": "23", "displayName": "Package and Archive", "type": "PARALLEL", "firstParent": "22", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 100, "edges": [{"id": "24"}]},
        {"id": "24", "displayName": "Windows Package", "type": "STAGE", "firstParent": "23", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 2000, "edges": []},
        {"id": "26", "displayName": "Sentry", "type": "PARALLEL", "firstParent": "22", "state": "FINISHED", "result": "SUCCESS", "durationInMillis": 100, "edges": []},
    ]
    run_url = "https://ci.example.com/blue/rest/organizations/jenkins/pipelines/App/branches/main/runs/42"
    stages = parse_blue_ocean_nodes(nodes, run_url)
    assert [s.name for s in stages] == ["Config", "Parallel"]
    assert [b.name for b in stages[1].children] == ["Debian12", "Windows"]
    debian = stages[1].children[0]
    assert [c.name for c in debian.children] == ["Debian12 Clean", "Debian12 Build", "Parallel"]
    assert [b.name for b in debian.children[2].children] == ["Package and Archive", "Sentry"]
    windows = stages[1].children[1]
    assert [c.name for c in windows.children] == ["Windows Clean", "Windows Build", "Parallel"]
    assert [b.name for b in windows.children[2].children] == ["Package and Archive", "Sentry"]


    # Also verify prefix-based reparenting when Blue Ocean sets firstParent to the outer fork
    nodes_outer_fp = [dict(n) for n in nodes]
    for n in nodes_outer_fp:
        if n["id"] in ("13", "23"):
            n["firstParent"] = "2"
    stages_fp = parse_blue_ocean_nodes(nodes_outer_fp, run_url)
    assert [b.name for b in stages_fp[1].children] == ["Debian12", "Windows"]
    assert [b.name for b in stages_fp[1].children[0].children[2].children] == ["Package and Archive", "Sentry"]
    assert [b.name for b in stages_fp[1].children[1].children[2].children] == ["Package and Archive", "Sentry"]


def test_parse_wfapi_stages_and_blue_ocean_candidates() -> None:
    data = {
        "stages": [
            {"id": "6", "name": "Checkout", "status": "SUCCESS", "durationMillis": 500},
            {"id": "12", "name": "Package", "status": "IN_PROGRESS", "durationMillis": 3200},
        ]
    }
    stages = parse_wfapi_stages(data, "https://ci.example.com/job/Folder/job/App/job/main/15/")
    assert len(stages) == 2
    assert stages[0].log_url == "https://ci.example.com/job/Folder/job/App/job/main/15/execution/node/6/wfapi/log"
    assert stages[1].status == BuildStatus.BUILDING

    candidates = _blue_ocean_run_candidates("https://ci.example.com/job/Folder/job/App/job/main/15/")
    assert candidates[0] == "https://ci.example.com/blue/rest/organizations/jenkins/pipelines/Folder/pipelines/App/branches/main/runs/15"


async def test_parameter_build_screen_submit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    app = JenkWatchApp()
    params = [
        JobParameter(name="ENV", param_type="ChoiceParameterDefinition", default_value="staging", choices=["staging", "prod"]),
        JobParameter(name="DRY_RUN", param_type="BooleanParameterDefinition", default_value="true"),
        JobParameter(name="TAG", param_type="StringParameterDefinition", default_value="v1.0.0"),
    ]
    submitted: dict[str, str] | None = None

    def _capture(val: dict[str, str] | None) -> None:
        nonlocal submitted
        submitted = val

    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        app.push_screen(ParameterBuildScreen("App [main]", params), _capture)
        await pilot.pause()
        await pilot.click("#param-submit")
        await pilot.pause()
        assert submitted == {"ENV": "staging", "DRY_RUN": "true", "TAG": "v1.0.0"}


def test_export_build_log_to_temp(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    rec = BuildRecord(
        job_name="Folder/App",
        job_url="https://ci.example.com/job/App/",
        branch_name="feat/test",
        target_url="https://ci.example.com/job/App/job/feat%2Ftest/",
        build_number=99,
        build_url="https://ci.example.com/job/App/job/feat%2Ftest/99/",
        status=BuildStatus.FAILURE,
        timestamp_ms=0,
        estimated_duration_ms=0,
        progress_pct=100,
    )
    out = export_build_log_to_temp(rec, "error line 1\nerror line 2")
    assert out.exists()
    assert out.name == "App_feat_test_99.log"
    assert out.read_text(encoding="utf-8") == "error line 1\nerror line 2"


async def test_link_picker_enter_opens_selected_link(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    opened: list[str] = []
    monkeypatch.setattr("jenkwatch.screens.webbrowser.open", lambda url: opened.append(url) or True)

    app = JenkWatchApp()
    links = [
        ("Win安装包", "https://dl.example.com/win.exe"),
        ("Mac安装包", "https://dl.example.com/mac.dmg"),
    ]
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        app.push_screen(LinkPickerScreen(links))
        await pilot.pause()
        assert app.screen_stack[-1].__class__.__name__ == "LinkPickerScreen"
        await pilot.press("j")
        await pilot.press("enter")
        await pilot.pause()
        assert opened == ["https://dl.example.com/mac.dmg"]
        assert app.screen_stack[-1].__class__.__name__ != "LinkPickerScreen"


async def test_project_picker_enter_confirms_selection(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    class _FakeClient:
        async def fetch_job_tree(self):
            from jenkwatch.models import JobNode

            return [
                JobNode(name="AppA", display_name="AppA", url="https://ci.example.com/job/AppA/"),
                JobNode(name="AppB", display_name="AppB", url="https://ci.example.com/job/AppB/"),
            ]

    app = JenkWatchApp()
    picked: list[MonitoredJob] | None = None

    def _capture(val: list[MonitoredJob] | None) -> None:
        nonlocal picked
        picked = val

    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        app.push_screen(ProjectPickerScreen(_FakeClient(), []), _capture)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        await pilot.press("space")
        await pilot.press("enter")
        await pilot.pause()
        assert picked is not None
        assert [j.name for j in picked] == ["AppA"]


async def test_settings_and_parameter_enter_submits(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    app = JenkWatchApp()
    saved_cfg: AppConfig | None = None

    def _capture_cfg(val: AppConfig | None) -> None:
        nonlocal saved_cfg
        saved_cfg = val

    submitted_params: dict[str, str] | None = None

    def _capture_params(val: dict[str, str] | None) -> None:
        nonlocal submitted_params
        submitted_params = val

    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()

        app.push_screen(SettingsScreen(AppConfig(jenkins_url="https://ci.example.com")), _capture_cfg)
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert saved_cfg is not None
        assert saved_cfg.jenkins_url == "https://ci.example.com"

        params = [JobParameter(name="TAG", param_type="StringParameterDefinition", default_value="v2.0.0")]
        app.push_screen(ParameterBuildScreen("App [main]", params), _capture_params)
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert submitted_params == {"TAG": "v2.0.0"}


async def test_jenkins_client_retries_transient_errors(monkeypatch) -> None:
    import httpx
    from jenkwatch.jenkins import JenkinsClient

    calls = 0

    async def _fake_get(url: str):
        nonlocal calls
        calls += 1
        req = httpx.Request("GET", url)
        if calls == 1:
            raise httpx.ConnectError("transient", request=req)
        if calls == 2:
            return httpx.Response(503, request=req)
        return httpx.Response(
            200,
            request=req,
            json={"url": "https://ci.example.com/job/App/", "displayName": "App", "builds": []},
        )

    client = JenkinsClient("https://ci.example.com")
    monkeypatch.setattr(client._client, "get", _fake_get)
    try:
        records = await client.fetch_job_builds("https://ci.example.com/job/App/", "App")
        assert records == []
        assert calls == 3
    finally:
        await client.close()


async def test_refresh_preserves_records_and_poll_retries_quickly_on_error(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    cfg = AppConfig(
        jenkins_url="https://ci.example.com",
        poll_interval_sec=30,
        monitored_jobs=[MonitoredJob(name="AppA", url="https://ci.example.com/job/AppA/")],
    )
    cfg.save()

    app = JenkWatchApp()
    attempts = 0
    sleep_delays: list[float] = []

    class _FakeClient:
        async def close(self) -> None:
            pass

        async def fetch_job_builds(self, job_url: str, job_name: str = ""):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return [
                    BuildRecord(
                        job_name="AppA",
                        job_url=job_url,
                        branch_name="main",
                        target_url=job_url,
                        build_number=1,
                        build_url=f"{job_url}1/",
                        status=BuildStatus.SUCCESS,
                        timestamp_ms=1000,
                        estimated_duration_ms=1000,
                        progress_pct=100,
                    )
                ]
            if attempts == 2:
                raise RuntimeError("temporary network failure")
            return []

    import asyncio

    orig_sleep = asyncio.sleep

    async def _fake_sleep(delay: float) -> None:
        if delay == 0:
            await orig_sleep(0)
            return
        sleep_delays.append(delay)
        if len(sleep_delays) >= 2:
            raise asyncio.CancelledError()

    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        if app._poll_task and not app._poll_task.done():
            app._poll_task.cancel()
            try:
                await app._poll_task
            except asyncio.CancelledError:
                pass
        app.client = _FakeClient()  # type: ignore[assignment]
        monkeypatch.setattr("jenkwatch.app.asyncio.sleep", _fake_sleep)
        try:
            await app._poll_loop()
        except asyncio.CancelledError:
            pass
        await pilot.pause()

        # Attempt 1 succeeded (30s sleep), attempt 2 failed (short 3s retry sleep) & preserved record
        assert sleep_delays == [30, 3]
        assert len(app._records) == 1
