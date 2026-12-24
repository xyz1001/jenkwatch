"""Async Jenkins REST API client."""

from __future__ import annotations

import re
import time
from html import unescape
from typing import Any

import httpx

from .models import BuildRecord, BuildStatus, JobNode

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

    async def fetch_job_tree(self, depth: int = 5) -> list[JobNode]:
        """Fetch nested folders/jobs starting from base_url."""
        tree_expr = _build_tree_query(depth)
        url = f"{self.base_url}/api/json?tree={tree_expr}"
        resp = await self._client.get(url)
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
        resp = await self._client.get(f"{clean_url}/api/json?tree={tree}")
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

    async def trigger_rebuild(self, target_url: str) -> None:
        """Trigger a new build on a job or branch URL."""
        clean_url = target_url.rstrip("/")
        headers = await self._get_crumb_headers()
        resp = await self._client.post(f"{clean_url}/build", headers=headers)
        if resp.status_code == 400:
            # Parameterized job: trigger with default parameter values
            resp = await self._client.post(f"{clean_url}/buildWithParameters", headers=headers)
        resp.raise_for_status()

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
