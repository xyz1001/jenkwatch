"""Modal and full-screen views for jenkwatch."""

from __future__ import annotations

import asyncio
import re
import tempfile
import webbrowser
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    Button,
    Checkbox,
    Footer,
    Input,
    Label,
    OptionList,
    RichLog,
    Select,
    Static,
    Tree,
)
from textual.widgets.option_list import Option
from textual.widgets.tree import TreeNode

from .clipboard import copy_text_to_clipboard
from .config import AppConfig, MonitoredJob
from .jenkins import JenkinsClient
from .models import BuildRecord, BuildStatus, JobNode, JobParameter, PipelineStage


class SettingsScreen(ModalScreen[AppConfig | None]):
    """Modal dialog for Jenkins connection and app preferences."""

    BINDINGS = [
        Binding("escape", "cancel", "取消", show=True),
    ]

    DEFAULT_CSS = """
    SettingsScreen {
        align: center middle;
    }
    #settings-box {
        width: 72;
        height: auto;
        border: thick $accent;
        background: $surface;
        padding: 1 2;
    }
    #settings-title {
        text-style: bold;
        margin-bottom: 1;
        color: $accent;
    }
    .field-label {
        margin-top: 1;
        color: $text-muted;
    }
    #settings-actions {
        margin-top: 1;
        height: auto;
        align: right middle;
    }
    #settings-actions Button {
        margin-left: 1;
    }
    """

    def __init__(self, config: AppConfig) -> None:
        super().__init__()
        self._config = config

    def compose(self) -> ComposeResult:
        with Container(id="settings-box"):
            yield Label("Jenkins 连接与偏好设置", id="settings-title")
            yield Label("Jenkins URL (支持视图或根路径, 如 https://ci.example.com/view/MyView)", classes="field-label")
            yield Input(value=self._config.jenkins_url, placeholder="https://jenkins.example.com", id="url-input")
            yield Label("用户名 (Username)", classes="field-label")
            yield Input(value=self._config.username, placeholder="username", id="user-input")
            yield Label("API Token (在 Jenkins 用户安全设置中生成)", classes="field-label")
            yield Input(
                value=self._config.api_token,
                placeholder="api token",
                password=True,
                id="token-input",
            )
            yield Label("轮询间隔 (秒)", classes="field-label")
            yield Input(value=str(self._config.poll_interval_sec), placeholder="8", id="poll-input")
            yield Checkbox("校验证书 (自签名 HTTPS 可取消勾选)", value=self._config.verify_tls, id="tls-check")
            yield Checkbox("构建完成时发送系统通知", value=self._config.notify_on_complete, id="notify-check")
            with Horizontal(id="settings-actions"):
                yield Button("取消 (Esc)", variant="default", id="btn-cancel")
                yield Button("保存", variant="primary", id="btn-save")

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Input.Submitted)
    def _on_input_submitted(self) -> None:
        self._on_save()

    @on(Button.Pressed, "#btn-cancel")
    def _on_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#btn-save")
    def _on_save(self) -> None:
        url = self.query_one("#url-input", Input).value.strip().rstrip("/")
        username = self.query_one("#user-input", Input).value.strip()
        token = self.query_one("#token-input", Input).value.strip()
        poll_raw = self.query_one("#poll-input", Input).value.strip()
        try:
            poll_sec = max(3, int(poll_raw))
        except ValueError:
            poll_sec = 8
        verify_tls = self.query_one("#tls-check", Checkbox).value
        notify = self.query_one("#notify-check", Checkbox).value

        updated = AppConfig(
            jenkins_url=url,
            username=username,
            api_token=token,
            verify_tls=verify_tls,
            poll_interval_sec=poll_sec,
            notify_on_complete=notify,
            theme=self._config.theme,
            monitored_jobs=list(self._config.monitored_jobs),
        )
        self.dismiss(updated)


class ProjectPickerScreen(ModalScreen[list[MonitoredJob] | None]):
    """Vim-friendly checkbox picker for selecting Jenkins jobs to monitor."""

    BINDINGS = [
        Binding("escape", "cancel", "取消"),
        Binding("q", "cancel", "取消"),
        Binding("j", "cursor_down", "下移", show=False),
        Binding("k", "cursor_up", "上移", show=False),
        Binding("g", "cursor_top", "顶部", show=False),
        Binding("G", "cursor_bottom", "底部", show=False),
        Binding("space", "toggle_selected", "勾选/取消"),
        Binding("slash", "focus_filter", "搜索"),
        Binding("enter", "confirm", "确认保存"),
    ]

    DEFAULT_CSS = """
    ProjectPickerScreen {
        align: center middle;
    }
    #picker-box {
        width: 86%;
        height: 84%;
        border: thick $accent;
        background: $surface;
        padding: 1 2;
    }
    #picker-header {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    #picker-filter {
        margin-bottom: 1;
    }
    #picker-list {
        height: 1fr;
        border: solid $panel;
    }
    #picker-status {
        height: 1;
        margin-top: 1;
        color: $text-muted;
    }
    #picker-actions {
        margin-top: 1;
        height: auto;
        align: right middle;
    }
    #picker-actions Button {
        margin-left: 1;
    }
    """

    def __init__(self, client: JenkinsClient, current_jobs: list[MonitoredJob]) -> None:
        super().__init__()
        self._client = client
        self._selected: dict[str, MonitoredJob] = {
            job.url.rstrip("/"): job for job in current_jobs
        }
        self._flat_items: list[tuple[str, JobNode]] = []
        self._visible_items: list[tuple[str, JobNode]] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="picker-box"):
            yield Label("选择要监控的 Jenkins 项目 (Space 勾选, / 搜索, Enter 确认)", id="picker-header")
            yield Input(placeholder="输入关键字过滤项目 (Esc 返回列表)...", id="picker-filter")
            yield OptionList(id="picker-list")
            yield Static("正在加载项目列表...", id="picker-status")
            with Horizontal(id="picker-actions"):
                yield Button("取消 (q/Esc)", id="picker-cancel")
                yield Button("确认保存 (Enter)", variant="primary", id="picker-save")

    def on_mount(self) -> None:
        self.query_one("#picker-list", OptionList).focus()
        self._load_tree()

    @work(exclusive=True)
    async def _load_tree(self) -> None:
        status = self.query_one("#picker-status", Static)
        try:
            roots = await self._client.fetch_job_tree()
            self._flat_items = []
            self._flatten_tree(roots, prefix="")
            self._render_options("")
            status.update(f"共 {len(self._flat_items)} 个项目，已勾选 {len(self._selected)} 个")
        except Exception as exc:
            status.update(f"加载失败: {exc}")

    def _flatten_tree(self, nodes: list[JobNode], prefix: str) -> None:
        for node in nodes:
            path_label = f"{prefix}/{node.display_name}" if prefix else node.display_name
            if node.is_folder:
                self._flatten_tree(node.children, path_label)
            else:
                self._flat_items.append((path_label, node))

    def _render_options(self, query: str) -> None:
        opt_list = self.query_one("#picker-list", OptionList)
        prev_idx = opt_list.highlighted or 0
        opt_list.clear_options()
        q = query.strip().lower()
        self._visible_items = [
            (label, node)
            for label, node in self._flat_items
            if not q or q in label.lower() or q in node.url.lower()
        ]
        for label, node in self._visible_items:
            key = node.url.rstrip("/")
            if key in self._selected:
                prompt = Text.assemble(("[✓] ", "bold green"), label)
            else:
                prompt = Text.assemble(("[ ] ", "dim"), label)
            opt_list.add_option(Option(prompt, id=key))
        if self._visible_items:
            opt_list.highlighted = min(prev_idx, len(self._visible_items) - 1)

    @on(Input.Changed, "#picker-filter")
    def _on_filter_changed(self, event: Input.Changed) -> None:
        self._render_options(event.value)

    @on(Input.Submitted, "#picker-filter")
    def _on_filter_submitted(self) -> None:
        self.query_one("#picker-list", OptionList).focus()

    def action_focus_filter(self) -> None:
        self.query_one("#picker-filter", Input).focus()

    def action_cursor_down(self) -> None:
        opt_list = self.query_one("#picker-list", OptionList)
        if not opt_list.has_focus:
            return
        opt_list.action_cursor_down()

    def action_cursor_up(self) -> None:
        opt_list = self.query_one("#picker-list", OptionList)
        if not opt_list.has_focus:
            return
        opt_list.action_cursor_up()

    def action_cursor_top(self) -> None:
        opt_list = self.query_one("#picker-list", OptionList)
        if opt_list.has_focus and self._visible_items:
            opt_list.highlighted = 0

    def action_cursor_bottom(self) -> None:
        opt_list = self.query_one("#picker-list", OptionList)
        if opt_list.has_focus and self._visible_items:
            opt_list.highlighted = len(self._visible_items) - 1

    def action_toggle_selected(self) -> None:
        opt_list = self.query_one("#picker-list", OptionList)
        if not opt_list.has_focus or opt_list.highlighted is None:
            return
        idx = opt_list.highlighted
        if idx < 0 or idx >= len(self._visible_items):
            return
        label, node = self._visible_items[idx]
        key = node.url.rstrip("/")
        if key in self._selected:
            del self._selected[key]
        else:
            self._selected[key] = MonitoredJob(name=label, url=node.url)
        filter_val = self.query_one("#picker-filter", Input).value
        self._render_options(filter_val)
        opt_list.highlighted = idx
        self.query_one("#picker-status", Static).update(
            f"共 {len(self._flat_items)} 个项目，已勾选 {len(self._selected)} 个"
        )

    @on(OptionList.OptionSelected, "#picker-list")
    def _on_option_selected(self) -> None:
        self.action_confirm()

    def action_confirm(self) -> None:
        if self.query_one("#picker-filter", Input).has_focus:
            self.query_one("#picker-list", OptionList).focus()
            return
        self.dismiss(list(self._selected.values()))

    def action_cancel(self) -> None:
        filter_input = self.query_one("#picker-filter", Input)
        if filter_input.has_focus:
            self.query_one("#picker-list", OptionList).focus()
            return
        self.dismiss(None)

    @on(Button.Pressed, "#picker-cancel")
    def _on_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#picker-save")
    def _on_save(self) -> None:
        self.dismiss(list(self._selected.values()))


class LogViewerScreen(Screen[None]):
    """Blue Ocean-style collapsible Pipeline stage tree & lazy log viewer."""

    BINDINGS = [
        Binding("escape", "close", "返回"),
        Binding("q", "close", "返回"),
        Binding("tab", "toggle_pane", "切换面板"),
        Binding("ctrl+h", "focus_tree", "左侧阶段树", show=False),
        Binding("ctrl+l", "focus_log", "右侧日志区", show=False),
        Binding("h", "collapse_or_tree", "折叠/树", show=False),
        Binding("j", "nav_down", "下移/下滚", show=False),
        Binding("k", "nav_up", "上移/上滚", show=False),
        Binding("g", "nav_top", "顶部"),
        Binding("G", "nav_bottom", "底部"),
        Binding("ctrl+d", "page_down", "下翻半页"),
        Binding("ctrl+u", "page_up", "上翻半页"),
        Binding("space", "toggle_expand", "展开/折叠"),
        Binding("enter", "select_stage", "加载日志"),
        Binding("f", "toggle_follow", "自动跟踪"),
        Binding("e", "export_log", "导出日志"),
        Binding("r", "refresh_log", "刷新"),
        Binding("slash", "focus_search", "搜索"),
    ]

    DEFAULT_CSS = """
    #log-meta {
        height: 1;
        background: $panel;
        color: $text;
        padding: 0 1;
    }
    #log-search {
        display: none;
    }
    #log-search.visible {
        display: block;
    }
    #log-body {
        height: 1fr;
    }
    #stage-tree {
        width: 40;
        height: 1fr;
        border-right: solid $panel;
        display: none;
    }
    #stage-tree.visible {
        display: block;
    }
    #log-view {
        width: 1fr;
        height: 1fr;
    }
    """

    def __init__(self, client: JenkinsClient, record: BuildRecord, start_full: bool = False) -> None:
        super().__init__()
        self._client = client
        self._record = record
        self._start_full = start_full
        self._offset = 0
        self._has_more = True
        self._follow = True
        self._lines: list[str] = []
        self._search_query = ""
        self._poll_task: asyncio.Task[None] | None = None
        self._has_stages = False
        self._log_loaded = False
        self._active_stage: PipelineStage | None = None

    def compose(self) -> ComposeResult:
        yield Static(
            f"{self._record.short_job_name} [{self._record.branch_name}] #{self._record.build_number} | 加载阶段中...",
            id="log-meta",
        )
        yield Input(placeholder="搜索日志关键字 (Enter 确认, Esc 关闭搜索)...", id="log-search")
        with Horizontal(id="log-body"):
            yield Tree("Pipeline", id="stage-tree")
            yield RichLog(id="log-view", highlight=True, markup=False, wrap=True, auto_scroll=True)
        yield Footer()

    def on_mount(self) -> None:
        tree = self.query_one("#stage-tree", Tree)
        tree.show_root = False
        self._poll_task = asyncio.create_task(self._init_and_stream())

    def on_unmount(self) -> None:
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()

    async def _init_and_stream(self) -> None:
        await self._load_stages()
        tree = self.query_one("#stage-tree", Tree)
        log_view = self.query_one("#log-view", RichLog)
        if self._start_full or not self._has_stages:
            log_view.focus()
            self._log_loaded = True
            self._active_stage = None
            await self._fetch_full_chunk()
        else:
            tree.focus()
            log_view.write("请从左侧阶段树选择节点并按 Enter 加载日志（Space 展开/折叠，e 导出日志）。")
            self._update_meta("未加载日志 (按 Enter 加载)", is_live=(self._record.status == BuildStatus.BUILDING))

        while True:
            await asyncio.sleep(2.5)
            if self._has_stages and self._record.status == BuildStatus.BUILDING:
                await self._load_stages()
            if not self._log_loaded:
                if self._record.status != BuildStatus.BUILDING:
                    break
                continue
            if self._active_stage is None:
                if self._has_more:
                    await self._fetch_full_chunk()
                elif self._record.status != BuildStatus.BUILDING:
                    break
            else:
                if self._record.status == BuildStatus.BUILDING:
                    await self._fetch_stage_log(self._active_stage)
                else:
                    break

    async def _load_stages(self) -> None:
        stages = await self._client.fetch_pipeline_stages(self._record.build_url)
        tree = self.query_one("#stage-tree", Tree)
        if not stages:
            tree.remove_class("visible")
            self._has_stages = False
            return

        self._has_stages = True
        tree.clear()
        tree.root.add_leaf(Text("▸ 完整控制台日志 (Full)", style="bold cyan"), data=None)
        for stage in stages:
            self._add_stage_node(tree.root, stage)
        tree.root.expand()
        tree.add_class("visible")

    def _add_stage_node(self, parent: TreeNode[PipelineStage | None], stage: PipelineStage) -> None:
        label = self._format_stage_label(stage)
        if stage.children:
            node = parent.add(label, data=stage, expand=True)
            for child in stage.children:
                self._add_stage_node(node, child)
        else:
            parent.add_leaf(label, data=stage)

    @staticmethod
    def _format_stage_label(stage: PipelineStage) -> Text:
        icons = {
            BuildStatus.SUCCESS: ("✓ ", "bold green"),
            BuildStatus.FAILURE: ("✗ ", "bold red"),
            BuildStatus.BUILDING: ("● ", "bold yellow"),
            BuildStatus.UNSTABLE: ("! ", "bold magenta"),
            BuildStatus.ABORTED: ("⊘ ", "dim white"),
            BuildStatus.UNKNOWN: ("○ ", "dim"),
        }
        icon, style = icons.get(stage.status, ("○ ", "dim"))
        dur = f" ({stage.duration_ms / 1000:.1f}s)" if stage.duration_ms > 0 else ""
        is_fork = not stage.is_parallel_branch and any(c.is_parallel_branch for c in stage.children)
        parallel_tag = " [并行]" if is_fork else ""
        return Text.assemble((icon, style), stage.name, (parallel_tag, "cyan"), (dur, "dim"))

    async def _fetch_full_chunk(self) -> None:
        meta = self.query_one("#log-meta", Static)
        log_widget = self.query_one("#log-view", RichLog)
        try:
            text, next_offset, has_more = await self._client.fetch_console_log(
                self._record.build_url, start=self._offset
            )
            self._offset = next_offset
            self._has_more = has_more
            if text:
                new_lines = text.splitlines()
                self._lines.extend(new_lines)
                q = self._search_query.lower()
                for line in new_lines:
                    if not q or q in line.lower():
                        log_widget.write(line)
            self._update_meta("完整日志", is_live=self._has_more)
        except Exception as exc:
            meta.update(f"日志加载失败: {exc}")
            self._has_more = False

    async def _fetch_stage_log(self, stage: PipelineStage) -> None:
        meta = self.query_one("#log-meta", Static)
        if not stage.log_url:
            self._lines = []
            self.query_one("#log-view", RichLog).clear()
            self.query_one("#log-view", RichLog).write("该分组节点无独立日志，请展开并选择其子阶段。")
            self._update_meta(stage.name, is_live=False)
            return
        try:
            text = await self._client.fetch_stage_log(stage)
            self._lines = text.splitlines()
            self._rerender_filtered()
            self._update_meta(f"Stage: {stage.name}", is_live=(stage.status == BuildStatus.BUILDING))
        except Exception as exc:
            meta.update(f"Stage 日志加载失败: {exc}")

    def _update_meta(self, scope: str, is_live: bool) -> None:
        meta = self.query_one("#log-meta", Static)
        follow_txt = "ON" if self._follow else "OFF"
        live_txt = "构建中(实时)" if is_live else "已完成"
        meta.update(
            f"{self._record.short_job_name} [{self._record.branch_name}] #{self._record.build_number} | "
            f"{scope} | {live_txt} | 行数: {len(self._lines)} | 跟踪(f): {follow_txt}"
        )

    def _rerender_filtered(self) -> None:
        log_widget = self.query_one("#log-view", RichLog)
        log_widget.clear()
        q = self._search_query.lower()
        for line in self._lines:
            if not q or q in line.lower():
                log_widget.write(line)

    def action_close(self) -> None:
        search = self.query_one("#log-search", Input)
        if search.has_focus or search.has_class("visible"):
            search.remove_class("visible")
            if self._search_query:
                self._search_query = ""
                search.value = ""
                self._rerender_filtered()
            self.query_one("#log-view", RichLog).focus()
            return
        self.app.pop_screen()

    def action_toggle_pane(self) -> None:
        tree = self.query_one("#stage-tree", Tree)
        log_view = self.query_one("#log-view", RichLog)
        if not tree.has_class("visible"):
            log_view.focus()
            return
        if tree.has_focus:
            log_view.focus()
        else:
            tree.focus()

    def action_focus_tree(self) -> None:
        tree = self.query_one("#stage-tree", Tree)
        if tree.has_class("visible"):
            tree.focus()

    def action_focus_log(self) -> None:
        self.query_one("#log-view", RichLog).focus()

    def action_collapse_or_tree(self) -> None:
        tree = self.query_one("#stage-tree", Tree)
        if tree.has_focus:
            node = tree.cursor_node
            if node and node.allow_expand and node.is_expanded:
                node.collapse()
        elif tree.has_class("visible"):
            tree.focus()

    def action_toggle_expand(self) -> None:
        tree = self.query_one("#stage-tree", Tree)
        if tree.has_focus and tree.cursor_node and tree.cursor_node.allow_expand:
            tree.cursor_node.toggle()

    def action_focus_search(self) -> None:
        search = self.query_one("#log-search", Input)
        search.add_class("visible")
        search.focus()

    @on(Input.Submitted, "#log-search")
    def _on_search_submit(self, event: Input.Submitted) -> None:
        self._search_query = event.value.strip()
        self._rerender_filtered()
        self.query_one("#log-view", RichLog).focus()

    def action_nav_down(self) -> None:
        tree = self.query_one("#stage-tree", Tree)
        if tree.has_focus:
            tree.action_cursor_down()
        else:
            self.query_one("#log-view", RichLog).scroll_down(animate=False)

    def action_nav_up(self) -> None:
        tree = self.query_one("#stage-tree", Tree)
        if tree.has_focus:
            tree.action_cursor_up()
        else:
            self.query_one("#log-view", RichLog).scroll_up(animate=False)

    def action_nav_top(self) -> None:
        tree = self.query_one("#stage-tree", Tree)
        if tree.has_focus:
            tree.move_cursor_to_line(0)
        else:
            self.query_one("#log-view", RichLog).scroll_home(animate=False)

    def action_nav_bottom(self) -> None:
        tree = self.query_one("#stage-tree", Tree)
        if tree.has_focus:
            tree.move_cursor_to_line(max(0, tree.last_line))
        else:
            self.query_one("#log-view", RichLog).scroll_end(animate=False)

    def action_page_down(self) -> None:
        self.query_one("#log-view", RichLog).scroll_page_down(animate=False)

    def action_page_up(self) -> None:
        self.query_one("#log-view", RichLog).scroll_page_up(animate=False)

    @on(Tree.NodeSelected, "#stage-tree")
    def _on_tree_node_selected(self, event: Tree.NodeSelected[PipelineStage | None]) -> None:
        self._load_tree_node(event.node)

    def action_select_stage(self) -> None:
        tree = self.query_one("#stage-tree", Tree)
        if not tree.has_focus or tree.cursor_node is None:
            return
        self._load_tree_node(tree.cursor_node)

    @work(exclusive=True)
    async def _load_tree_node(self, node: TreeNode[PipelineStage | None]) -> None:
        selected = node.data
        if isinstance(selected, PipelineStage) and not selected.log_url and selected.children:
            node.toggle()
            return
        self._active_stage = selected
        self._log_loaded = True
        self._lines = []
        self._offset = 0
        self._has_more = True
        log_view = self.query_one("#log-view", RichLog)
        log_view.clear()
        log_view.focus()
        if selected is None:
            await self._fetch_full_chunk()
        else:
            await self._fetch_stage_log(selected)

    def action_toggle_follow(self) -> None:
        self._follow = not self._follow
        log_widget = self.query_one("#log-view", RichLog)
        log_widget.auto_scroll = self._follow
        if self._follow:
            log_widget.scroll_end(animate=False)

    @work(exclusive=True)
    async def action_refresh_log(self) -> None:
        await self._load_stages()
        if not self._log_loaded:
            return
        if self._active_stage is None:
            await self._fetch_full_chunk()
        else:
            await self._fetch_stage_log(self._active_stage)

    @work(exclusive=True)
    async def action_export_log(self) -> None:
        if self._log_loaded and self._lines:
            content = "\n".join(self._lines)
        else:
            try:
                if self._active_stage is not None and self._active_stage.log_url:
                    content = await self._client.fetch_stage_log(self._active_stage)
                else:
                    content, _, _ = await self._client.fetch_console_log(self._record.build_url, start=0)
            except Exception as exc:
                self.app.notify(f"导出日志失败: {exc}", severity="error")
                return
        out_path = export_build_log_to_temp(self._record, content, stage=self._active_stage)
        path_str = str(out_path)
        if not copy_text_to_clipboard(path_str):
            self.app.copy_to_clipboard(path_str)
        self.app.notify(f"已导出日志并复制路径: {path_str}")


def _sanitize_filename(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\s]+', "_", name).strip("_") or "build"


def export_build_log_to_temp(
    record: BuildRecord, content: str, stage: PipelineStage | None = None
) -> Path:
    """Save build or stage log to a temp file and return its path."""
    export_dir = Path(tempfile.gettempdir()) / "jenkwatch"
    export_dir.mkdir(parents=True, exist_ok=True)
    job = _sanitize_filename(record.short_job_name)
    branch = _sanitize_filename(record.branch_name)
    suffix = f"_{_sanitize_filename(stage.name)}" if stage else ""
    out_path = export_dir / f"{job}_{branch}_{record.build_number}{suffix}.log"
    out_path.write_text(content, encoding="utf-8")
    return out_path


class ParameterBuildScreen(ModalScreen[dict[str, str] | None]):
    """Modal dialog for filling Jenkins build parameters."""

    BINDINGS = [
        Binding("escape", "cancel", "取消"),
    ]

    DEFAULT_CSS = """
    ParameterBuildScreen {
        align: center middle;
    }
    #param-box {
        width: 76;
        height: auto;
        max-height: 85%;
        border: thick $accent;
        background: $surface;
        padding: 1 2;
    }
    #param-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    #param-scroll {
        height: auto;
        max-height: 14;
    }
    .param-label {
        margin-top: 1;
        text-style: bold;
    }
    .param-desc {
        color: $text-muted;
    }
    #param-actions {
        margin-top: 1;
        height: auto;
        align: right middle;
    }
    #param-actions Button {
        margin-left: 1;
    }
    """

    def __init__(self, job_title: str, parameters: list[JobParameter]) -> None:
        super().__init__()
        self._job_title = job_title
        self._parameters = parameters

    def compose(self) -> ComposeResult:
        with Vertical(id="param-box"):
            yield Label(f"带参数触发构建: {self._job_title}", id="param-title")
            with VerticalScroll(id="param-scroll"):
                for idx, param in enumerate(self._parameters):
                    yield Label(param.name, classes="param-label")
                    if param.description:
                        yield Label(param.description, classes="param-desc")
                    widget_id = f"param-val-{idx}"
                    if "Boolean" in param.param_type:
                        checked = param.default_value.lower() == "true"
                        yield Checkbox(param.name, value=checked, id=widget_id)
                    elif param.choices:
                        options = [(c, c) for c in param.choices]
                        default = param.default_value if param.default_value in param.choices else param.choices[0]
                        yield Select(options, value=default, id=widget_id)
                    else:
                        is_pwd = "Password" in param.param_type
                        yield Input(value=param.default_value, password=is_pwd, id=widget_id)
            with Horizontal(id="param-actions"):
                yield Button("取消 (Esc)", id="param-cancel")
                yield Button("触发构建", variant="primary", id="param-submit")

    def on_mount(self) -> None:
        if self._parameters:
            self.query_one("#param-val-0").focus()
        else:
            self.query_one("#param-submit", Button).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Input.Submitted)
    def _on_input_submitted(self) -> None:
        self._on_submit()

    @on(Button.Pressed, "#param-cancel")
    def _on_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#param-submit")
    def _on_submit(self) -> None:
        values: dict[str, str] = {}
        for idx, param in enumerate(self._parameters):
            widget_id = f"#param-val-{idx}"
            if "Boolean" in param.param_type:
                val = "true" if self.query_one(widget_id, Checkbox).value else "false"
            elif param.choices:
                sel = self.query_one(widget_id, Select).value
                val = "" if sel is Select.BLANK else str(sel)
            else:
                val = self.query_one(widget_id, Input).value
            values[param.name] = val
        self.dismiss(values)


class LinkPickerScreen(ModalScreen[None]):
    """Vim-friendly modal to open or copy links from build description."""

    BINDINGS = [
        Binding("escape", "close", "关闭"),
        Binding("q", "close", "关闭"),
        Binding("j", "cursor_down", "下移", show=False),
        Binding("k", "cursor_up", "上移", show=False),
        Binding("enter", "open_selected", "打开链接"),
        Binding("o", "open_selected", "打开链接"),
        Binding("c", "copy_selected", "复制链接"),
        Binding("y", "copy_selected", "复制链接", show=False),
    ]

    DEFAULT_CSS = """
    LinkPickerScreen {
        align: center middle;
    }
    #link-box {
        width: 82%;
        height: auto;
        max-height: 70%;
        border: thick $accent;
        background: $surface;
        padding: 1 2;
    }
    #link-header {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    #link-list {
        height: auto;
        max-height: 16;
        border: solid $panel;
    }
    #link-actions {
        margin-top: 1;
        height: auto;
        align: right middle;
    }
    #link-actions Button {
        margin-left: 1;
    }
    """

    def __init__(self, links: list[tuple[str, str]]) -> None:
        super().__init__()
        self._links = links

    def compose(self) -> ComposeResult:
        with Vertical(id="link-box"):
            yield Label("构建说明中的超链接 (Enter/o 打开, c 复制, q/Esc 关闭)", id="link-header")
            yield OptionList(id="link-list")
            with Horizontal(id="link-actions"):
                yield Button("复制链接 (c)", id="link-copy")
                yield Button("打开链接 (Enter)", variant="primary", id="link-open")
                yield Button("关闭 (Esc)", id="link-close")

    def on_mount(self) -> None:
        opt_list = self.query_one("#link-list", OptionList)
        for idx, (label, url) in enumerate(self._links, start=1):
            opt_list.add_option(
                Option(Text.assemble((f"[{idx}] ", "bold cyan"), (label, "bold"), f"  ({url})"))
            )
        if self._links:
            opt_list.highlighted = 0
        opt_list.focus()

    def _current_url(self) -> str | None:
        opt_list = self.query_one("#link-list", OptionList)
        idx = opt_list.highlighted
        if idx is None or idx < 0 or idx >= len(self._links):
            return None
        return self._links[idx][1]

    def action_cursor_down(self) -> None:
        self.query_one("#link-list", OptionList).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one("#link-list", OptionList).action_cursor_up()

    @on(OptionList.OptionSelected, "#link-list")
    def _on_option_selected(self) -> None:
        self.action_open_selected()

    def action_open_selected(self) -> None:
        url = self._current_url()
        if url:
            webbrowser.open(url)
            self.app.notify(f"已打开链接: {url}")
            self.dismiss(None)

    def action_copy_selected(self) -> None:
        url = self._current_url()
        if url:
            if not copy_text_to_clipboard(url):
                self.app.copy_to_clipboard(url)
            self.app.notify(f"已复制链接: {url}")

    def action_close(self) -> None:
        self.dismiss(None)

    def on_key(self, event) -> None:
        if event.character and event.character.isdigit():
            idx = int(event.character) - 1
            if 0 <= idx < len(self._links):
                url = self._links[idx][1]
                webbrowser.open(url)
                self.app.notify(f"已打开链接: {url}")
                self.dismiss(None)
                event.stop()

    @on(Button.Pressed, "#link-open")
    def _on_open_btn(self) -> None:
        self.action_open_selected()

    @on(Button.Pressed, "#link-copy")
    def _on_copy_btn(self) -> None:
        self.action_copy_selected()

    @on(Button.Pressed, "#link-close")
    def _on_close_btn(self) -> None:
        self.dismiss(None)
