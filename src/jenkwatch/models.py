"""Data models for Jenkins jobs, branches, and builds."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class BuildStatus(str, Enum):
    BUILDING = "BUILDING"
    SUCCESS = "SUCCESS"
    FAILURE = "FAILURE"
    UNSTABLE = "UNSTABLE"
    ABORTED = "ABORTED"
    UNKNOWN = "UNKNOWN"


@dataclass
class JobNode:
    """Represents a folder or job in the Jenkins tree."""

    name: str
    display_name: str
    url: str
    children: list[JobNode] = field(default_factory=list)

    @property
    def is_folder(self) -> bool:
        return len(self.children) > 0


@dataclass
class BuildRecord:
    """Represents a single build entry for display in the TUI."""

    job_name: str
    job_url: str
    branch_name: str
    target_url: str  # Job or branch URL used to trigger rebuild
    build_number: int
    build_url: str
    status: BuildStatus
    timestamp_ms: int
    estimated_duration_ms: int
    progress_pct: int
    commit_id: str = ""
    commit_message: str = ""
    author: str = ""
    description: str = ""
    description_url: str = ""
    description_links: list[tuple[str, str]] = field(default_factory=list)
    git_url: str = ""

    @property
    def short_job_name(self) -> str:
        """Return only the leaf job name without folder prefixes."""
        return self.job_name.rsplit("/", 1)[-1]

    @property
    def key(self) -> str:
        """Unique key per monitored job+branch."""
        return self.target_url.rstrip("/")

    @property
    def build_key(self) -> str:
        """Unique key per specific build run."""
        return f"{self.target_url.rstrip('/')}/{self.build_number}"


@dataclass
class JobParameter:
    """Represents a Jenkins build parameter definition."""

    name: str
    param_type: str
    description: str = ""
    default_value: str = ""
    choices: list[str] = field(default_factory=list)


@dataclass
class PipelineStage:
    """Represents a Jenkins Pipeline stage or parallel branch."""

    stage_id: str
    name: str
    status: BuildStatus
    duration_ms: int = 0
    is_parallel_branch: bool = False
    log_url: str = ""
    children: list[PipelineStage] = field(default_factory=list)
