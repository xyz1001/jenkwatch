"""Main Textual application for jenkwatch."""

from __future__ import annotations

import asyncio
import webbrowser
from datetime import datetime

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.css.query import NoMatches
from textual.widgets import DataTable, Footer, Input, Static

from .clipboard import copy_text_to_clipboard
from .config import AppConfig, MonitoredJob
from .jenkins import JenkinsClient
from .models import BuildRecord, BuildStatus
from .notifier import send_notification
from .screens import (
    LinkPickerScreen,
    LogViewerScreen,
    ParameterBuildScreen,
    ProjectPickerScreen,
    SettingsScreen,
    export_build_log_to_temp,
)


def format_progress_bar(pct: int) -> str:
    return f"{pct:>3d}%"


def format_status(status: BuildStatus) -> Text:
    styles = {
        BuildStatus.BUILDING: ("● 构建中", "bold yellow"),
        BuildStatus.SUCCESS: ("✓ 成功", "bold green"),
        BuildStatus.FAILURE: ("✗ 失败", "bold red"),
        BuildStatus.UNSTABLE: ("! 不稳定", "bold magenta"),
        BuildStatus.ABORTED: ("⊘ 已中止", "dim white"),
        BuildStatus.UNKNOWN: ("? 未知", "dim"),
    }
    label, style = styles.get(status, ("? 未知", "dim"))
    return Text(label, style=style)


def format_timestamp(ts_ms: int) -> str:
    if ts_ms <= 0:
        return "-"
    dt = datetime.fromtimestamp(ts_ms / 1000)
    return dt.strftime("%m-%d %H:%M")


class JenkWatchApp(App[None]):
    """Cross-platform Vim-style Jenkins TUI."""

    BINDINGS = [
        Binding("j", "cursor_down", "下移", show=False),
        Binding("k", "cursor_up", "上移", show=False),
        Binding("g", "cursor_top", "顶部", show=False),
        Binding("G", "cursor_bottom", "底部", show=False),
        Binding("enter", "open_stages", "阶段视图"),
        Binding("l", "open_full_logs", "完整日志"),
        Binding("e", "export_log", "导出日志"),
        Binding("o", "open_jenkins_web", "打开Jenkins"),
        Binding("O", "open_git_web", "打开Git"),
        Binding("u", "open_desc_links", "说明链接"),
        Binding("c", "copy_description", "复制说明"),
        Binding("r", "rebuild", "触发构建"),
        Binding("p", "rebuild_with_params", "带参构建"),
        Binding("x", "stop_build", "中止构建"),
        Binding("R", "refresh_now", "刷新"),
        Binding("a", "pick_projects", "管理项目"),
        Binding("d", "remove_project", "移除项目"),
        Binding("slash", "focus_filter", "过滤"),
        Binding("s", "open_settings", "设置"),
        Binding("q", "quit", "退出"),
        Binding("escape", "clear_filter", "清除过滤", show=False),
    ]

    DEFAULT_CSS = """
    #status-bar {
        display: none;
        height: 1;
        background: $panel;
        color: $text-muted;
        padding: 0 1;
    }
    #status-bar.visible {
        display: block;
    }
    #filter-input {
        display: none;
    }
    #filter-input.visible {
        display: block;
    }
    #builds-table {
        height: 1fr;
    }
    #commit-bar {
        height: 1;
        background: $panel;
        color: $text-muted;
        padding: 0 1;
    }
    #detail-bar {
        height: 1;
        background: $panel;
        color: $text;
        padding: 0 1;
    }
    """

    def __init__(self) -> None:
        super().__init__()
        self.config = AppConfig.load()
        if self.config.theme:
            self.theme = self.config.theme
        self.client: JenkinsClient | None = None
        self._records: dict[str, BuildRecord] = {}
        self._visible_keys: list[str] = []
        self._last_build_states: dict[str, BuildStatus] = {}
        self._initial_sync_done = False
        self._filter_text = ""
        self._poll_task: asyncio.Task[None] | None = None

    def watch_theme(self, new_theme: str) -> None:
        if hasattr(self, "config") and new_theme and new_theme != self.config.theme:
            self.config.theme = new_theme
            self.config.save()

    def compose(self) -> ComposeResult:
        yield Input(placeholder="过滤项目/分支/提交 (Enter 确认, Esc 清除)...", id="filter-input")
        yield DataTable(id="builds-table", cursor_type="row")
        yield Static("提交: -", id="commit-bar")
        yield Static("说明: -", id="detail-bar")
        yield Static("就绪", id="status-bar")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#builds-table", DataTable)
        table.add_columns("项目", "分支", "#", "状态", "进度", "提交", "提交人", "描述", "时间")
        table.focus()

        if not self.config.is_configured:
            self.action_open_settings()
        else:
            self._init_client()
            self._start_polling()

    async def on_unmount(self) -> None:
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
        if self.client:
            await self.client.close()

    def _init_client(self) -> None:
        if self.client:
            asyncio.create_task(self.client.close())
        self.client = JenkinsClient(
            base_url=self.config.jenkins_url,
            username=self.config.username,
            api_token=self.config.api_token,
            verify_tls=self.config.verify_tls,
        )

    def _start_polling(self) -> None:
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def _poll_loop(self) -> None:
        while True:
            ok = await self._refresh_all()
            if not ok:
                delay = min(3, self.config.poll_interval_sec)
            else:
                has_building = any(r.status == BuildStatus.BUILDING for r in self._records.values())
                delay = 3 if has_building else self.config.poll_interval_sec
            await asyncio.sleep(delay)

    async def _refresh_all(self) -> bool:
        try:
            status_bar = self.query_one("#status-bar", Static)
        except NoMatches:
            return True
        if not self.client or not self.config.is_configured:
            status_bar.update("未配置 Jenkins，按 s 打开设置")
            status_bar.add_class("visible")
            return True
        if not self.config.monitored_jobs:
            status_bar.update("尚未添加监控项目，按 a 从 Jenkins 目录勾选项目")
            status_bar.add_class("visible")
            self._records.clear()
            self._render_table()
            return True

        tasks = [
            self.client.fetch_job_builds(job.url, job.name)
            for job in self.config.monitored_jobs
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        new_records: dict[str, BuildRecord] = {}
        errors = 0
        for job, res in zip(self.config.monitored_jobs, results):
            if isinstance(res, Exception):
                errors += 1
                job_url_key = job.url.rstrip("/")
                for rec_key, rec in self._records.items():
                    if rec.job_url.rstrip("/") == job_url_key:
                        new_records[rec_key] = rec
                continue
            for rec in res:
                new_records[rec.key] = rec
                await self._check_notify(rec)

        self._records = new_records
        self._initial_sync_done = True
        self._render_table()

        if errors:
            status_bar.update(f"同步完成: {errors} 个项目拉取失败，将自动重试")
            status_bar.add_class("visible")
            return False
        status_bar.remove_class("visible")
        return True

    async def _check_notify(self, rec: BuildRecord) -> None:
        prev = self._last_build_states.get(rec.build_key)
        self._last_build_states[rec.build_key] = rec.status

        if not self._initial_sync_done or not self.config.notify_on_complete:
            return
        if prev == BuildStatus.BUILDING and rec.status != BuildStatus.BUILDING:
            status_text = {
                BuildStatus.SUCCESS: "构建成功",
                BuildStatus.FAILURE: "构建失败",
                BuildStatus.UNSTABLE: "构建不稳定",
                BuildStatus.ABORTED: "构建已中止",
            }.get(rec.status, rec.status.value)
            title = f"{rec.short_job_name} #{rec.build_number} {status_text}"
            body = f"分支: {rec.branch_name}"
            if rec.commit_message:
                body += f" | {rec.commit_message[:50]}"
            await send_notification(title, body)

    def _render_table(self) -> None:
        try:
            table = self.query_one("#builds-table", DataTable)
        except NoMatches:
            return
        prev_row = table.cursor_row
        table.clear()

        q = self._filter_text.strip().lower()
        items = sorted(
            self._records.values(),
            key=lambda r: (r.status != BuildStatus.BUILDING, -r.timestamp_ms),
        )
        if q:
            items = [
                r
                for r in items
                if q in r.job_name.lower()
                or q in r.branch_name.lower()
                or q in r.commit_message.lower()
                or q in r.author.lower()
                or q in r.description.lower()
            ]

        self._visible_keys = [r.key for r in items]
        for rec in items:
            commit_col = f"{rec.commit_id} {rec.commit_message}".strip()
            if len(commit_col) > 36:
                commit_col = commit_col[:33] + "..."
            desc_col = rec.description[:39] + "..." if len(rec.description) > 42 else rec.description
            table.add_row(
                rec.short_job_name,
                rec.branch_name,
                f"#{rec.build_number}",
                format_status(rec.status),
                format_progress_bar(rec.progress_pct),
                commit_col or "-",
                rec.author or "-",
                desc_col or "-",
                format_timestamp(rec.timestamp_ms),
                key=rec.key,
            )

        if items:
            table.move_cursor(row=min(prev_row, len(items) - 1), animate=False)
        self._update_detail_bar()

    def _update_detail_bar(self) -> None:
        try:
            commit_bar = self.query_one("#commit-bar", Static)
            detail_bar = self.query_one("#detail-bar", Static)
        except NoMatches:
            return
        rec = self._selected_record()
        if not rec:
            commit_bar.update("提交: -")
            detail_bar.update("说明: -")
            return

        commit_text = f"{rec.commit_id} {rec.commit_message}".strip()
        if rec.author and commit_text:
            commit_bar.update(Text(f"提交: {commit_text} ({rec.author})"))
        elif commit_text:
            commit_bar.update(Text(f"提交: {commit_text}"))
        elif rec.author:
            commit_bar.update(Text(f"提交: ({rec.author})"))
        else:
            commit_bar.update("提交: -")

        if not rec.description and not rec.description_links:
            detail_bar.update("说明: -")
            return
        if rec.description_links:
            parts: list[str | tuple[str, str]] = ["说明: "]
            for idx, (label, url) in enumerate(rec.description_links):
                if idx > 0:
                    parts.append(" | ")
                parts.append((label, f"bold cyan underline link {url}"))
            detail_bar.update(Text.assemble(*parts))
        else:
            detail_bar.update(Text(f"说明: {rec.description}"))

    @on(DataTable.RowHighlighted, "#builds-table")
    def _on_row_highlighted(self) -> None:
        self._update_detail_bar()

    def _selected_record(self) -> BuildRecord | None:
        try:
            table = self.query_one("#builds-table", DataTable)
        except NoMatches:
            return None
        row = table.cursor_row
        if row < 0 or row >= len(self._visible_keys):
            return None
        return self._records.get(self._visible_keys[row])

    def action_cursor_down(self) -> None:
        table = self.query_one("#builds-table", DataTable)
        if table.has_focus:
            table.action_cursor_down()

    def action_cursor_up(self) -> None:
        table = self.query_one("#builds-table", DataTable)
        if table.has_focus:
            table.action_cursor_up()

    def action_cursor_top(self) -> None:
        table = self.query_one("#builds-table", DataTable)
        if table.has_focus and self._visible_keys:
            table.move_cursor(row=0, animate=False)

    def action_cursor_bottom(self) -> None:
        table = self.query_one("#builds-table", DataTable)
        if table.has_focus and self._visible_keys:
            table.move_cursor(row=len(self._visible_keys) - 1, animate=False)

    def action_focus_filter(self) -> None:
        inp = self.query_one("#filter-input", Input)
        inp.add_class("visible")
        inp.focus()

    def action_clear_filter(self) -> None:
        inp = self.query_one("#filter-input", Input)
        if inp.has_focus or inp.has_class("visible"):
            inp.remove_class("visible")
            inp.value = ""
            self._filter_text = ""
            self._render_table()
            self.query_one("#builds-table", DataTable).focus()

    @on(Input.Changed, "#filter-input")
    def _on_filter_changed(self, event: Input.Changed) -> None:
        self._filter_text = event.value
        self._render_table()

    @on(Input.Submitted, "#filter-input")
    def _on_filter_submitted(self) -> None:
        self.query_one("#builds-table", DataTable).focus()

    @on(DataTable.RowSelected, "#builds-table")
    def _on_row_selected(self) -> None:
        self.action_open_stages()

    def action_open_stages(self) -> None:
        rec = self._selected_record()
        if not rec or not self.client:
            self.notify("请先选择一个构建记录", severity="warning")
            return
        self.push_screen(LogViewerScreen(self.client, rec, start_full=False))

    def action_open_full_logs(self) -> None:
        rec = self._selected_record()
        if not rec or not self.client:
            self.notify("请先选择一个构建记录", severity="warning")
            return
        self.push_screen(LogViewerScreen(self.client, rec, start_full=True))

    @work(exclusive=True)
    async def action_export_log(self) -> None:
        rec = self._selected_record()
        if not rec or not self.client:
            self.notify("请先选择一个构建记录", severity="warning")
            return
        try:
            content, _, _ = await self.client.fetch_console_log(rec.build_url, start=0)
            out_path = export_build_log_to_temp(rec, content)
            path_str = str(out_path)
            if not copy_text_to_clipboard(path_str):
                self.copy_to_clipboard(path_str)
            self.notify(f"已导出日志并复制路径: {path_str}")
        except Exception as exc:
            self.notify(f"导出日志失败: {exc}", severity="error")

    def action_open_jenkins_web(self) -> None:
        rec = self._selected_record()
        if not rec:
            self.notify("请先选择一个构建记录", severity="warning")
            return
        url = rec.build_url or rec.target_url
        if not url:
            self.notify("未找到 Jenkins 页面链接", severity="warning")
            return
        webbrowser.open(url)
        self.notify(f"已打开 Jenkins: {url}")

    def action_open_git_web(self) -> None:
        rec = self._selected_record()
        if not rec:
            self.notify("请先选择一个构建记录", severity="warning")
            return
        url = rec.git_url or rec.description_url
        if not url:
            self.notify("该构建未包含 Git 仓库地址", severity="warning")
            return
        webbrowser.open(url)
        self.notify(f"已打开 Git: {url}")

    def action_open_desc_links(self) -> None:
        rec = self._selected_record()
        if not rec:
            self.notify("请先选择一个构建记录", severity="warning")
            return
        links = rec.description_links or ([(rec.description or rec.description_url, rec.description_url)] if rec.description_url else [])
        if not links:
            self.notify("该构建说明中没有超链接", severity="warning")
            return
        if len(links) == 1:
            webbrowser.open(links[0][1])
            self.notify(f"已打开链接: {links[0][1]}")
            return
        self.push_screen(LinkPickerScreen(links))

    def action_copy_description(self) -> None:
        rec = self._selected_record()
        if not rec:
            self.notify("请先选择一个构建记录", severity="warning")
            return
        if not rec.description and not rec.description_url:
            self.notify("该构建没有说明内容", severity="warning")
            return
        if rec.description_url and rec.description_url not in rec.description:
            content = f"{rec.description} ({rec.description_url})".strip()
        else:
            content = rec.description or rec.description_url
        if not copy_text_to_clipboard(content):
            self.copy_to_clipboard(content)
        self.notify("已复制构建说明到剪贴板")

    @work(exclusive=True)
    async def action_rebuild(self) -> None:
        rec = self._selected_record()
        if not rec or not self.client:
            self.notify("请先选择一个项目", severity="warning")
            return
        try:
            await self.client.trigger_rebuild(rec.target_url)
            self.notify(f"已触发构建: {rec.short_job_name} [{rec.branch_name}]")
            await asyncio.sleep(1.5)
            await self._refresh_all()
        except Exception as exc:
            self.notify(f"触发构建失败: {exc}", severity="error")

    @work(exclusive=True)
    async def action_rebuild_with_params(self) -> None:
        rec = self._selected_record()
        if not rec or not self.client:
            self.notify("请先选择一个项目", severity="warning")
            return
        try:
            params = await self.client.fetch_job_parameters(rec.target_url)
        except Exception as exc:
            self.notify(f"获取参数定义失败: {exc}", severity="error")
            return
        if not params:
            self.notify("该任务无参数定义，请按 r 直接触发构建")
            return

        def _on_submit(values: dict[str, str] | None) -> None:
            if values is None:
                return
            self._trigger_with_params(rec, values)

        self.push_screen(
            ParameterBuildScreen(f"{rec.short_job_name} [{rec.branch_name}]", params),
            _on_submit,
        )

    @work(exclusive=True)
    async def _trigger_with_params(self, rec: BuildRecord, values: dict[str, str]) -> None:
        if not self.client:
            return
        try:
            await self.client.trigger_rebuild(rec.target_url, parameters=values)
            self.notify(f"已带参触发构建: {rec.short_job_name} [{rec.branch_name}]")
            await asyncio.sleep(1.5)
            await self._refresh_all()
        except Exception as exc:
            self.notify(f"触发构建失败: {exc}", severity="error")

    @work(exclusive=True)
    async def action_stop_build(self) -> None:
        rec = self._selected_record()
        if not rec or not self.client:
            self.notify("请先选择一个构建记录", severity="warning")
            return
        if rec.status != BuildStatus.BUILDING:
            self.notify("当前构建未在运行中", severity="warning")
            return
        try:
            await self.client.stop_build(rec.build_url)
            self.notify(f"已发送中止请求: {rec.short_job_name} #{rec.build_number}")
            await asyncio.sleep(1.5)
            await self._refresh_all()
        except Exception as exc:
            self.notify(f"中止构建失败: {exc}", severity="error")

    @work(exclusive=True)
    async def action_refresh_now(self) -> None:
        await self._refresh_all()

    def action_remove_project(self) -> None:
        rec = self._selected_record()
        if not rec:
            return
        target = rec.job_url.rstrip("/")
        self.config.monitored_jobs = [
            j for j in self.config.monitored_jobs if j.url.rstrip("/") != target
        ]
        self.config.save()
        self._records = {
            k: v for k, v in self._records.items() if v.job_url.rstrip("/") != target
        }
        self._render_table()
        self.notify(f"已移除监控项目: {rec.short_job_name}")

    def action_pick_projects(self) -> None:
        if not self.client or not self.config.is_configured:
            self.notify("请先按 s 配置 Jenkins 连接", severity="warning")
            return

        def _on_picked(selected: list[MonitoredJob] | None) -> None:
            if selected is None:
                return
            self.config.monitored_jobs = selected
            self.config.save()
            self._initial_sync_done = False
            self.notify(f"已更新监控列表 ({len(selected)} 个项目)")
            self.action_refresh_now()

        self.push_screen(ProjectPickerScreen(self.client, self.config.monitored_jobs), _on_picked)

    def action_open_settings(self) -> None:
        def _on_saved(updated: AppConfig | None) -> None:
            if updated is None:
                return
            self.config = updated
            self.config.save()
            self._init_client()
            self._initial_sync_done = False
            self._start_polling()
            self.notify("设置已保存")

        self.push_screen(SettingsScreen(self.config), _on_saved)


def main() -> None:
    app = JenkWatchApp()
    app.run()


if __name__ == "__main__":
    main()
