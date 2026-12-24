"""Async Jenkins REST API client."""

from __future__ import annotations

import asyncio
import re
import time
from html import unescape
from typing import Any
from urllib.parse import urlparse

import httpx

from .models import BuildRecord, BuildStatus, JobNode, JobParameter, PipelineStage

_BUILD_FIELDS = (
    "number,url,timestamp,building,result,description,estimatedDuration,"
    "changeSets[items[commitId,msg,author[fullName]]],"
    "culprits[fullName],"
    "actions[remoteUrls,causes[userId]]"
)

_LINK_RE = re.compile(r'<a\s+[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
_BREAK_RE = re.compile(r"(?:<br\s*/?>|</p>|</div>|</li>)", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")


def parse_description_links(raw: str | None) -> list[tuple[str, str]]:
    """Extract all (label, url) pairs from HTML anchor tags."""
    if not raw:
        return []
    links: list[tuple[str, str]] = []
    for match in _LINK_RE.finditer(raw):
        url = unescape(match.group(1)).strip()
        label = " ".join(unescape(_TAG_RE.sub("", match.group(2))).split())
        if url:
            links.append((label or url, url))
    return links


def parse_description(raw: str | None) -> tuple[str, str]:
    """Flatten HTML Jenkins description into a clean single line and extract first link URL."""
    if not raw:
        return "", ""
    links = parse_description_links(raw)
    first_url = links[0][1] if links else ""

    with_separators = _BREAK_RE.sub(" | ", raw)
    stripped = unescape(_TAG_RE.sub("", with_separators))
    single_line = " ".join(stripped.split())
    parts = [p.strip() for p in single_line.split("|") if p.strip()]
    cleaned = " | ".join(parts)
    return cleaned, first_url


def _build_tree_query(depth: int = 5) -> str:
    layer = "displayName,name,url"
    for _ in range(depth - 1):
        layer = f"displayName,name,url,jobs[{layer}]"
    return layer


def _compute_progress(building: bool, timestamp_ms: int, estimated_ms: int) -> int:
    if not building:
        return 100
    if estimated_ms <= 0 or timestamp_ms <= 0:
        return 0
    elapsed = max(0, int(time.time() * 1000) - timestamp_ms)
    pct = int((elapsed / estimated_ms) * 100)
    return max(1, min(99, pct))


def _parse_status(building: bool, result: str | None) -> BuildStatus:
    if building:
        return BuildStatus.BUILDING
    if not result:
        return BuildStatus.UNKNOWN
    try:
        return BuildStatus(result.upper())
    except ValueError:
        return BuildStatus.UNKNOWN


def _extract_commit_and_author(data: dict[str, Any]) -> tuple[str, str, str]:
    commit_id = ""
    commit_msg = ""
    author = ""

    change_sets = data.get("changeSets") or []
    if change_sets and isinstance(change_sets, list):
        items = change_sets[0].get("items") or []
        if items:
            latest = items[-1]
            commit_id = str(latest.get("commitId") or "")[:8]
            commit_msg = " ".join(str(latest.get("msg") or "").split())
            author_obj = latest.get("author") or {}
            author = str(author_obj.get("fullName") or "")

    for culprit in data.get("culprits") or []:
        name = str(culprit.get("fullName") or "").strip()
        if name:
            author = name
            break

    if not author:
        for action in data.get("actions") or []:
            for cause in action.get("causes") or []:
                uid = str(cause.get("userId") or "").strip()
                if uid:
                    author = uid
                    break
            if author:
                break

    return commit_id, commit_msg, author


def normalize_git_url(raw_url: str) -> str:
    """Convert git remote URL (HTTPS or SSH) to a browsable web URL."""
    url = raw_url.strip()
    if not url:
        return ""
    if url.startswith("git@") and ":" in url:
        host_and_path = url[4:]
        host, path = host_and_path.split(":", 1)
        url = f"https://{host}/{path}"
    elif url.startswith("ssh://git@"):
        rest = url[len("ssh://git@") :]
        url = f"https://{rest}"
    if url.endswith(".git"):
        url = url[:-4]
    return url.rstrip("/")


def _extract_git_url(data: dict[str, Any]) -> str:
    for action in data.get("actions") or []:
        remote_urls = action.get("remoteUrls") or []
        if remote_urls and isinstance(remote_urls, list):
            normalized = normalize_git_url(str(remote_urls[0] or ""))
            if normalized:
                return normalized
    return ""


def parse_build_json(
    job_name: str,
    job_url: str,
    branch_name: str,
    target_url: str,
    data: dict[str, Any],
) -> BuildRecord:
    building = bool(data.get("building", False))
    timestamp_ms = int(data.get("timestamp") or 0)
    estimated_ms = int(data.get("estimatedDuration") or 0)
    status = _parse_status(building, data.get("result"))
    progress_pct = _compute_progress(building, timestamp_ms, estimated_ms)
    desc_links = parse_description_links(data.get("description"))
    desc, desc_url = parse_description(data.get("description"))
    commit_id, commit_msg, author = _extract_commit_and_author(data)
    git_url = _extract_git_url(data)

    return BuildRecord(
        job_name=job_name,
        job_url=job_url,
        branch_name=branch_name,
        target_url=target_url,
        build_number=int(data.get("number") or 0),
        build_url=str(data.get("url") or ""),
        status=status,
        timestamp_ms=timestamp_ms,
        estimated_duration_ms=estimated_ms,
        progress_pct=progress_pct,
        commit_id=commit_id,
        commit_message=commit_msg,
        author=author,
        description=desc,
        description_url=desc_url,
        description_links=desc_links,
        git_url=git_url,
    )


def _map_stage_status(raw_status: str | None, state: str | None = None) -> BuildStatus:
    state_up = (state or "").upper()
    if state_up == "RUNNING":
        return BuildStatus.BUILDING
    status_up = (raw_status or "").upper()
    if status_up in ("IN_PROGRESS", "PAUSED_PENDING_INPUT"):
        return BuildStatus.BUILDING
    if status_up in ("SUCCESS", "SUCCEEDED"):
        return BuildStatus.SUCCESS
    if status_up in ("FAILED", "FAILURE"):
        return BuildStatus.FAILURE
    if status_up == "UNSTABLE":
        return BuildStatus.UNSTABLE
    if status_up == "ABORTED":
        return BuildStatus.ABORTED
    if state_up == "QUEUED":
        return BuildStatus.BUILDING
    return BuildStatus.UNKNOWN


def _blue_ocean_run_candidates(build_url: str) -> list[str]:
    """Derive Blue Ocean REST run URL candidates from a classic Jenkins build URL."""
    parsed = urlparse(build_url.rstrip("/"))
    if not parsed.scheme or not parsed.netloc:
        return []
    path = parsed.path.strip("/")
    if "/job/" not in f"/{path}" and not path.startswith("job/"):
        return []
    parts = [p for p in path.split("/") if p]
    if not parts or not parts[-1].isdigit():
        return []
    build_num = parts[-1]
    # Extract segments after each 'job'
    job_segments: list[str] = []
    prefix_segments: list[str] = []
    in_jobs = False
    i = 0
    while i < len(parts) - 1:
        if parts[i] == "job":
            in_jobs = True
            if i + 1 < len(parts) - 1:
                job_segments.append(parts[i + 1])
                i += 2
                continue
        if not in_jobs:
            prefix_segments.append(parts[i])
        i += 1
    if not job_segments:
        return []
    prefix = f"/{'/'.join(prefix_segments)}" if prefix_segments else ""
    root = f"{parsed.scheme}://{parsed.netloc}{prefix}/blue/rest/organizations/jenkins"
    candidates: list[str] = []
    if len(job_segments) >= 2:
        parent_path = "/pipelines/".join(job_segments[:-1])
        branch = job_segments[-1]
        candidates.append(f"{root}/pipelines/{parent_path}/branches/{branch}/runs/{build_num}")
    full_path = "/pipelines/".join(job_segments)
    candidates.append(f"{root}/pipelines/{full_path}/runs/{build_num}")
    return candidates


def parse_blue_ocean_nodes(nodes: list[dict[str, Any]], run_url: str) -> list[PipelineStage]:
    """Parse Blue Ocean /nodes/ DAG JSON into a hierarchical tree using edges."""
    clean_run = run_url.rstrip("/")
    by_id: dict[str, PipelineStage] = {}
    raw_by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    edges: dict[str, list[str]] = {}
    in_degree: dict[str, int] = {}

    for node in nodes:
        node_id = str(node.get("id") or "")
        if not node_id:
            continue
        node_type = str(node.get("type") or "").upper()
        stage = PipelineStage(
            stage_id=node_id,
            name=str(node.get("displayName") or node_id),
            status=_map_stage_status(node.get("result"), node.get("state")),
            duration_ms=int(node.get("durationInMillis") or 0),
            is_parallel_branch=(node_type == "PARALLEL"),
            log_url=f"{clean_run}/nodes/{node_id}/log/",
        )
        by_id[node_id] = stage
        raw_by_id[node_id] = node
        order.append(node_id)
        in_degree[node_id] = 0

    for node_id in order:
        next_ids = [
            str(e.get("id") or "")
            for e in (raw_by_id[node_id].get("edges") or [])
            if str(e.get("id") or "") in by_id
        ]
        edges[node_id] = next_ids
        for nxt in next_ids:
            in_degree[nxt] = in_degree.get(nxt, 0) + 1

    # If edges are absent (legacy/mock payload), fall back to firstParent grouping
    has_any_edges = any(edges.values())
    if not has_any_edges:
        return _parse_blue_ocean_by_first_parent(order, by_id, raw_by_id)

    visited: set[str] = set()

    def _walk_chain(start_id: str, target_list: list[PipelineStage], stop_at_join: bool) -> str | None:
        curr: str | None = start_id
        while curr and curr in by_id:
            if stop_at_join and in_degree.get(curr, 0) > 1:
                return curr
            if curr in visited:
                return None
            visited.add(curr)
            stage = by_id[curr]
            target_list.append(stage)

            next_ids = edges.get(curr, [])
            if len(next_ids) == 0:
                return None
            if len(next_ids) == 1:
                curr = next_ids[0]
                continue

            # Fork: multiple parallel branches
            if stage.name.lower() == "parallel" and not stage.is_parallel_branch:
                group = stage
            else:
                group = PipelineStage(
                    stage_id=f"__parallel_{curr}",
                    name="Parallel",
                    status=BuildStatus.SUCCESS,
                    duration_ms=0,
                    is_parallel_branch=False,
                    log_url="",
                )
                target_list.append(group)

            join_candidates: list[str] = []
            for branch_head_id in next_ids:
                if branch_head_id in visited or branch_head_id not in by_id:
                    continue
                visited.add(branch_head_id)
                branch_stage = by_id[branch_head_id]
                group.children.append(branch_stage)
                branch_next = edges.get(branch_head_id, [])
                if len(branch_next) == 1:
                    join_id = _walk_chain(branch_next[0], branch_stage.children, stop_at_join=True)
                    if join_id:
                        join_candidates.append(join_id)
                elif len(branch_next) > 1:
                    # Branch itself immediately forks
                    sub_group = PipelineStage(
                        stage_id=f"__parallel_{branch_head_id}",
                        name="Parallel",
                        status=BuildStatus.SUCCESS,
                        duration_ms=0,
                        is_parallel_branch=False,
                        log_url="",
                    )
                    branch_stage.children.append(sub_group)
                    for sub_id in branch_next:
                        if sub_id not in visited and sub_id in by_id:
                            visited.add(sub_id)
                            sub_stage = by_id[sub_id]
                            sub_group.children.append(sub_stage)
                            for sn in edges.get(sub_id, []):
                                j = _walk_chain(sn, sub_stage.children, stop_at_join=True)
                                if j:
                                    join_candidates.append(j)
                    _sync_group_status(sub_group)
                _sync_group_status(branch_stage)

            _sync_group_status(group)
            curr = join_candidates[0] if join_candidates else None
        return None

    roots: list[PipelineStage] = []
    for node_id in order:
        if node_id not in visited and in_degree.get(node_id, 0) == 0:
            _walk_chain(node_id, roots, stop_at_join=False)
    for node_id in order:
        if node_id not in visited:
            _walk_chain(node_id, roots, stop_at_join=False)

    _reparent_nested_parallels(roots, by_id, raw_by_id)
    return roots


def _reparent_nested_parallels(
    roots: list[PipelineStage],
    by_id: dict[str, PipelineStage],
    raw_by_id: dict[str, dict[str, Any]],
) -> None:
    """Move PARALLEL branches whose firstParent is inside a sibling branch into a nested Parallel group."""
    # Map each stage_id -> (parent_list, index) for all non-parallel stages inside branches
    owner_branch: dict[str, PipelineStage] = {}

    def _index_branch_descendants(node: PipelineStage, enclosing_branch: PipelineStage | None) -> None:
        if enclosing_branch is not None:
            owner_branch[node.stage_id] = enclosing_branch
        next_enclosing = node if node.is_parallel_branch else enclosing_branch
        for child in node.children:
            _index_branch_descendants(child, next_enclosing)

    for r in roots:
        _index_branch_descendants(r, None)

    def _process_group(group: PipelineStage) -> None:
        if not group.children:
            return
        kept: list[PipelineStage] = []
        nested_groups: dict[str, PipelineStage] = {}

        # Candidate sibling branches that have their own stages (e.g. Debian12, Windows)
        sibling_branches = [c for c in group.children if c.is_parallel_branch]

        def _match_branch_by_prefix(branch_node: PipelineStage) -> PipelineStage | None:
            names_to_check = [branch_node.name] + [c.name for c in branch_node.children]
            for sib in sibling_branches:
                if sib is branch_node or not sib.name:
                    continue
                prefix_space = f"{sib.name} "
                prefix_dash = f"{sib.name}-"
                if any(n.startswith(prefix_space) or n.startswith(prefix_dash) for n in names_to_check):
                    return sib
            return None

        for child in group.children:
            raw = raw_by_id.get(child.stage_id, {})
            first_parent = str(raw.get("firstParent") or "")
            target_branch = owner_branch.get(first_parent)
            attach_after_id = first_parent

            if (target_branch is None or target_branch is child) and child.is_parallel_branch:
                matched = _match_branch_by_prefix(child)
                if matched is not None:
                    target_branch = matched
                    attach_after_id = matched.children[-1].stage_id if matched.children else matched.stage_id

            if child.is_parallel_branch and target_branch is not None and target_branch is not child:
                group_key = f"{target_branch.stage_id}:{attach_after_id}"
                if group_key not in nested_groups:
                    sub = PipelineStage(
                        stage_id=f"__nested_parallel_{target_branch.stage_id}_{attach_after_id}",
                        name="Parallel",
                        status=BuildStatus.SUCCESS,
                        duration_ms=0,
                        is_parallel_branch=False,
                        log_url="",
                    )
                    nested_groups[group_key] = sub
                    insert_idx = len(target_branch.children)
                    for idx, item in enumerate(target_branch.children):
                        if item.stage_id == attach_after_id:
                            insert_idx = idx + 1
                            break
                    target_branch.children.insert(insert_idx, sub)
                nested_groups[group_key].children.append(child)
                _sync_group_status(nested_groups[group_key])
            else:
                kept.append(child)

        # Pair remaining childless PARALLEL branches (e.g. Sentry) into nested_groups that lack them
        if nested_groups:
            final_kept: list[PipelineStage] = []
            group_list = list(nested_groups.values())
            for child in kept:
                if child.is_parallel_branch and not child.children:
                    placed = False
                    for ng in group_list:
                        if not any(c.name == child.name for c in ng.children):
                            ng.children.append(child)
                            _sync_group_status(ng)
                            placed = True
                            break
                    if placed:
                        continue
                final_kept.append(child)
            kept = final_kept

        group.children = kept
        for branch in group.children:
            _sync_group_status(branch)
        _sync_group_status(group)

    def _walk_groups(nodes: list[PipelineStage]) -> None:
        for node in list(nodes):
            if node.stage_id.startswith("__nested_parallel_"):
                continue
            if node.name.lower() == "parallel" and not node.is_parallel_branch and node.children:
                _process_group(node)
            _walk_groups(node.children)

    _walk_groups(roots)


def _sync_group_status(group: PipelineStage) -> None:
    if not group.children:
        return
    statuses = [c.status for c in group.children]
    if BuildStatus.FAILURE in statuses:
        group.status = BuildStatus.FAILURE
    elif BuildStatus.BUILDING in statuses:
        group.status = BuildStatus.BUILDING
    elif BuildStatus.ABORTED in statuses:
        group.status = BuildStatus.ABORTED
    elif BuildStatus.UNSTABLE in statuses:
        group.status = BuildStatus.UNSTABLE
    elif all(s == BuildStatus.SUCCESS for s in statuses):
        group.status = BuildStatus.SUCCESS
    group.duration_ms = max([group.duration_ms] + [c.duration_ms for c in group.children])


def _parse_blue_ocean_by_first_parent(
    order: list[str],
    by_id: dict[str, PipelineStage],
    raw_by_id: dict[str, dict[str, Any]],
) -> list[PipelineStage]:
    roots: list[PipelineStage] = []
    attached: set[str] = set()
    for node_id in order:
        first_parent = str(raw_by_id[node_id].get("firstParent") or "")
        if first_parent and first_parent in by_id:
            parent_type = str(raw_by_id[first_parent].get("type") or "").upper()
            node_type = str(raw_by_id[node_id].get("type") or "").upper()
            if parent_type == "PARALLEL" or node_type == "PARALLEL":
                by_id[first_parent].children.append(by_id[node_id])
                attached.add(node_id)
    for node_id in order:
        if node_id not in attached:
            roots.append(by_id[node_id])
    return roots


def parse_wfapi_stages(data: dict[str, Any], build_url: str) -> list[PipelineStage]:
    """Parse standard Pipeline /wfapi/describe JSON into PipelineStage list."""
    clean_url = build_url.rstrip("/")
    stages: list[PipelineStage] = []
    for item in data.get("stages") or []:
        stage_id = str(item.get("id") or "")
        stages.append(
            PipelineStage(
                stage_id=stage_id,
                name=str(item.get("name") or stage_id),
                status=_map_stage_status(item.get("status")),
                duration_ms=int(item.get("durationMillis") or 0),
                log_url=f"{clean_url}/execution/node/{stage_id}/wfapi/log" if stage_id else "",
            )
        )
    return stages


class JenkinsClient:
    """Async Jenkins REST API wrapper."""

    def __init__(
        self,
        base_url: str,
        username: str = "",
        api_token: str = "",
        verify_tls: bool = True,
        timeout: float = 15.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        auth = (username, api_token) if username or api_token else None
        self._client = httpx.AsyncClient(
            auth=auth,
            verify=verify_tls,
            timeout=timeout,
            follow_redirects=True,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _get_with_retry(
        self,
        url: str,
        *,
        retries: int = 2,
        backoff_sec: float = 0.5,
    ) -> httpx.Response:
        """Issue a GET request, retrying transient transport errors and 502/503/504."""
        for attempt in range(retries + 1):
            try:
                resp = await self._client.get(url)
                if resp.status_code in (502, 503, 504) and attempt < retries:
                    await asyncio.sleep(backoff_sec * (attempt + 1))
                    continue
                return resp
            except httpx.TransportError:
                if attempt < retries:
                    await asyncio.sleep(backoff_sec * (attempt + 1))
                    continue
                raise
        raise RuntimeError("Unreachable")

    async def fetch_job_tree(self, depth: int = 5) -> list[JobNode]:
        """Fetch nested folders/jobs starting from base_url."""
        tree_expr = _build_tree_query(depth)
        url = f"{self.base_url}/api/json?tree={tree_expr}"
        resp = await self._get_with_retry(url)
        resp.raise_for_status()
        payload = resp.json()
        return [self._parse_job_node(item) for item in payload.get("jobs") or []]

    def _parse_job_node(self, raw: dict[str, Any]) -> JobNode:
        children = [self._parse_job_node(c) for c in (raw.get("jobs") or [])]
        return JobNode(
            name=str(raw.get("name") or ""),
            display_name=str(raw.get("displayName") or raw.get("name") or ""),
            url=str(raw.get("url") or ""),
            children=children,
        )

    async def fetch_job_builds(self, job_url: str, job_name: str = "") -> list[BuildRecord]:
        """Fetch latest build for a job (handles both multi-branch and single jobs)."""
        clean_url = job_url.rstrip("/")
        tree = (
            f"url,displayName,"
            f"jobs[url,displayName,buildable,builds[{_BUILD_FIELDS}]{{,1}}],"
            f"builds[{_BUILD_FIELDS}]{{,1}}"
        )
        resp = await self._get_with_retry(f"{clean_url}/api/json?tree={tree}")
        resp.raise_for_status()
        data = resp.json()

        resolved_name = job_name or str(data.get("displayName") or clean_url.split("/")[-1])
        records: list[BuildRecord] = []

        sub_jobs = data.get("jobs")
        if sub_jobs:
            for branch in sub_jobs:
                if not branch.get("buildable", True):
                    continue
                branch_name = str(branch.get("displayName") or "")
                branch_url = str(branch.get("url") or "")
                builds = branch.get("builds") or []
                if builds:
                    records.append(
                        parse_build_json(resolved_name, clean_url, branch_name, branch_url, builds[0])
                    )
        else:
            builds = data.get("builds") or []
            if builds:
                records.append(
                    parse_build_json(resolved_name, clean_url, "-", clean_url, builds[0])
                )

        return records

    async def _get_crumb_headers(self) -> dict[str, str]:
        try:
            resp = await self._client.get(f"{self.base_url}/crumbIssuer/api/json")
            if resp.status_code == 200:
                data = resp.json()
                field = data.get("crumbRequestField")
                crumb = data.get("crumb")
                if field and crumb:
                    return {str(field): str(crumb)}
        except httpx.HTTPError:
            pass
        return {}

    async def trigger_rebuild(
        self, target_url: str, parameters: dict[str, str] | None = None
    ) -> None:
        """Trigger a new build on a job or branch URL."""
        clean_url = target_url.rstrip("/")
        headers = await self._get_crumb_headers()
        if parameters:
            resp = await self._client.post(
                f"{clean_url}/buildWithParameters",
                data=parameters,
                headers=headers,
            )
        else:
            resp = await self._client.post(f"{clean_url}/build", headers=headers)
            if resp.status_code == 400:
                resp = await self._client.post(
                    f"{clean_url}/buildWithParameters", headers=headers
                )
        resp.raise_for_status()

    async def stop_build(self, build_url: str) -> None:
        """Stop/abort a running Jenkins build."""
        clean_url = build_url.rstrip("/")
        headers = await self._get_crumb_headers()
        resp = await self._client.post(f"{clean_url}/stop", headers=headers)
        resp.raise_for_status()

    async def fetch_job_parameters(self, target_url: str) -> list[JobParameter]:
        """Fetch parameter definitions for a job or branch."""
        clean_url = target_url.rstrip("/")
        tree = (
            "property[parameterDefinitions[name,type,description,"
            "defaultParameterValue[value],choices]],"
            "actions[parameterDefinitions[name,type,description,"
            "defaultParameterValue[value],choices]]"
        )
        resp = await self._get_with_retry(f"{clean_url}/api/json?tree={tree}")
        resp.raise_for_status()
        data = resp.json()

        raw_defs: list[dict[str, Any]] = []
        for container_key in ("property", "actions"):
            for item in data.get(container_key) or []:
                defs = item.get("parameterDefinitions")
                if defs:
                    raw_defs.extend(defs)

        seen: set[str] = set()
        params: list[JobParameter] = []
        for item in raw_defs:
            name = str(item.get("name") or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            default_obj = item.get("defaultParameterValue") or {}
            raw_default = default_obj.get("value")
            default_val = "" if raw_default is None else str(raw_default)
            choices = [str(c) for c in (item.get("choices") or [])]
            if not default_val and choices:
                default_val = choices[0]
            params.append(
                JobParameter(
                    name=name,
                    param_type=str(item.get("type") or "StringParameterDefinition"),
                    description=str(item.get("description") or "").strip(),
                    default_value=default_val,
                    choices=choices,
                )
            )
        return params

    async def fetch_pipeline_stages(self, build_url: str) -> list[PipelineStage]:
        """Fetch pipeline stages (with parallel branches) via Blue Ocean or wfapi."""
        clean_url = build_url.rstrip("/")
        for run_url in _blue_ocean_run_candidates(clean_url):
            try:
                resp = await self._client.get(f"{run_url}/nodes/")
                if resp.status_code == 200:
                    nodes = resp.json()
                    if isinstance(nodes, list) and nodes:
                        return parse_blue_ocean_nodes(nodes, run_url)
            except httpx.HTTPError:
                continue

        # Fallback to standard Pipeline wfapi
        try:
            resp = await self._client.get(f"{clean_url}/wfapi/describe")
            if resp.status_code != 200:
                return []
            data = resp.json()
            stages = parse_wfapi_stages(data, clean_url)
            for stage in stages:
                if stage.stage_id:
                    await self._enrich_wfapi_parallel(clean_url, stage)
            return stages
        except httpx.HTTPError:
            return []

    async def _enrich_wfapi_parallel(self, build_url: str, stage: PipelineStage) -> None:
        try:
            resp = await self._client.get(
                f"{build_url}/execution/node/{stage.stage_id}/wfapi/describe"
            )
            if resp.status_code != 200:
                return
            data = resp.json()
            flow_nodes = data.get("stageFlowNodes") or []
            for node in flow_nodes:
                # Parallel branches appear as child nodes with parentNodes pointing to the parallel fork
                node_id = str(node.get("id") or "")
                name = str(node.get("name") or "")
                if not node_id or not name or node_id == stage.stage_id:
                    continue
                if name.startswith("Branch: "):
                    branch_label = name[len("Branch: ") :].strip()
                    stage.children.append(
                        PipelineStage(
                            stage_id=node_id,
                            name=branch_label,
                            status=_map_stage_status(node.get("status")),
                            duration_ms=int(node.get("durationMillis") or 0),
                            is_parallel_branch=True,
                            log_url=f"{build_url}/execution/node/{node_id}/wfapi/log",
                        )
                    )
        except httpx.HTTPError:
            pass

    async def fetch_stage_log(self, stage: PipelineStage) -> str:
        """Fetch log output for a single pipeline stage or parallel branch."""
        if not stage.log_url:
            return ""
        # For Blue Ocean node logs, try /steps/ first so parallel branches with identical names stay isolated
        if stage.log_url.endswith("/log/"):
            steps_url = stage.log_url[:-4] + "steps/"
            try:
                steps_resp = await self._client.get(steps_url)
                if steps_resp.status_code == 200:
                    steps = steps_resp.json()
                    if isinstance(steps, list) and steps:
                        chunks: list[str] = []
                        for step in steps:
                            step_id = str(step.get("id") or "")
                            if not step_id:
                                continue
                            step_log_resp = await self._client.get(f"{steps_url}{step_id}/log/")
                            if step_log_resp.status_code == 200 and step_log_resp.text:
                                chunks.append(step_log_resp.text.rstrip("\n"))
                        if chunks:
                            return "\n".join(chunks)
            except httpx.HTTPError:
                pass

        resp = await self._client.get(stage.log_url)
        resp.raise_for_status()
        content_type = resp.headers.get("content-type", "")
        if "json" in content_type or stage.log_url.endswith("/wfapi/log"):
            data = resp.json()
            raw_text = str(data.get("text") or "")
            return _TAG_RE.sub("", unescape(raw_text))
        return resp.text

    async def fetch_console_log(self, build_url: str, start: int = 0) -> tuple[str, int, bool]:
        """Fetch incremental console log text from Jenkins."""
        clean_url = build_url.rstrip("/")
        resp = await self._client.get(
            f"{clean_url}/logText/progressiveText",
            params={"start": start},
        )
        if resp.status_code == 404:
            # Fallback to full consoleText
            full_resp = await self._client.get(f"{clean_url}/consoleText")
            full_resp.raise_for_status()
            text = full_resp.text
            return text, len(text.encode("utf-8")), False
        resp.raise_for_status()
        next_start = int(resp.headers.get("X-Text-Size", start))
        has_more = resp.headers.get("X-More-Data", "false").lower() == "true"
        return resp.text, next_start, has_more
