"""新版任务系统的领域对象。"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from ..extraction_errors import LOGIN_REQUIRED_PREFIX


class SourceKind(str, Enum):
    WEB_PAGE = "web_page"
    DIRECT_M3U8 = "direct_m3u8"


class ExtractionStatus(str, Enum):
    NOT_REQUIRED = "not_required"
    WAITING = "waiting"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"


class DownloadStatus(str, Enum):
    NOT_READY = "not_ready"
    PENDING_SELECTION = "pending_selection"
    PENDING_REVIEW = "pending_review"
    WAITING = "waiting"
    RUNNING = "running"
    MERGING = "merging"
    PAUSED = "paused"
    RETRY_WAIT = "retry_wait"
    PARTIAL_FAILURE = "partial_failure"
    COMPLETED = "completed"


class ItemStatus(str, Enum):
    UNSELECTED = "unselected"
    WAITING = "waiting"
    DOWNLOADING = "downloading"
    PAUSED = "paused"
    RETRY_WAIT = "retry_wait"
    FAILED = "failed"
    SKIPPED = "skipped"
    COMPLETED = "completed"


class SelectionMode(str, Enum):
    AUTO = "auto"
    MANUAL = "manual"


@dataclass(frozen=True)
class AppSettings:
    download_task_limit: int = 3
    extraction_task_limit: int = 3
    auto_download_threshold: int = 3
    extraction_mode: str = "smart"
    segment_threads: int = 8
    request_retries: int = 3
    task_retries: int = 1
    retry_delay_seconds: int = 30
    global_speed_limit: int = 0
    theme: str = "dark"
    log_retention_days: int = 30
    completion_notification: bool = False
    close_rule_enabled: bool = False
    close_rule: str = "tray"
    task_panel_width: int = 0
    detail_panel_width: int = 0
    window_width: int = 0
    window_height: int = 0
    item_table_header_state: str = ""
    check_updates_on_startup: bool = True
    skip_unknown_estimates: bool = False
    last_update_check_at: str = ""

    def __post_init__(self) -> None:
        ranges = {
            "download_task_limit": (1, 6),
            "extraction_task_limit": (1, 6),
            "auto_download_threshold": (1, 20),
            "segment_threads": (1, 32),
            "request_retries": (0, 10),
            "task_retries": (0, 5),
            "retry_delay_seconds": (1, 3600),
            "global_speed_limit": (0, 10**12),
            "log_retention_days": (1, 3650),
            "task_panel_width": (0, 100000),
            "detail_panel_width": (0, 100000),
            "window_width": (0, 100000),
            "window_height": (0, 100000),
        }
        for name, (minimum, maximum) in ranges.items():
            value = getattr(self, name)
            if not minimum <= value <= maximum:
                raise ValueError(f"{name} 必须在 {minimum}～{maximum} 之间")
        if self.theme not in {"dark", "light", "system"}:
            raise ValueError("theme 必须是 dark、light 或 system")
        if self.extraction_mode not in {"smart", "deep", "normal"}:
            raise ValueError("extraction_mode 必须是 smart、deep 或 normal")
        if self.close_rule not in {"tray", "exit", "smart"}:
            raise ValueError("close_rule 必须是 tray、exit 或 smart")


@dataclass(frozen=True)
class TaskSettings:
    auto_download_threshold: int = 3
    extraction_mode: str = "smart"
    preferred_extraction_mode: str = ""
    proxy: str = ""
    referer: str = ""
    user_agent: str = ""
    protected_cookie: str = ""
    speed_limit: int = 0
    segment_threads: int = 8
    request_retries: int = 3
    task_retries: int = 1
    retry_delay_seconds: int = 30
    timeout_seconds: int = 30
    allow_content_duplicate: bool = False
    # 旧任务未记录该字段时保留原行为；界面新建任务使用全局默认值。
    skip_unknown_estimates: bool = False
    failed_recovery_ids: tuple[str, ...] = ()
    preserve_completed_paths: bool = False

    def __post_init__(self) -> None:
        ranges = {
            "auto_download_threshold": (1, 20),
            "speed_limit": (0, 10**12),
            "segment_threads": (1, 32),
            "request_retries": (0, 10),
            "task_retries": (0, 5),
            "retry_delay_seconds": (1, 3600),
            "timeout_seconds": (1, 3600),
        }
        for name, (minimum, maximum) in ranges.items():
            value = getattr(self, name)
            if not minimum <= value <= maximum:
                raise ValueError(f"{name} 必须在 {minimum}～{maximum} 之间")
        if self.extraction_mode not in {"smart", "deep", "normal"}:
            raise ValueError("extraction_mode 必须是 smart、deep 或 normal")
        if self.preferred_extraction_mode not in {"", "deep", "normal"}:
            raise ValueError("preferred_extraction_mode 必须为空、deep 或 normal")


@dataclass(frozen=True)
class SiteExtractionProfile:
    hostname: str
    extraction_mode: str
    preferred_extraction_mode: str
    proxy: str
    referer: str
    user_agent: str
    protected_cookie: str
    timeout_seconds: int
    request_retries: int
    updated_at: datetime


@dataclass(frozen=True)
class SiteCompatibilityRecord:
    hostname: str
    attempts: int
    successes: int
    failures: int
    deep_successes: int
    normal_successes: int
    total_elapsed_seconds: float
    last_result: str
    last_mode: str
    last_candidate_count: int
    last_error: str
    updated_at: datetime

    @property
    def success_rate(self) -> float:
        return self.successes / self.attempts if self.attempts else 0.0

    @property
    def average_elapsed_seconds(self) -> float:
        return self.total_elapsed_seconds / self.attempts if self.attempts else 0.0


@dataclass(frozen=True)
class Task:
    id: str
    source_url: str
    source_kind: SourceKind
    name: str
    save_directory: str
    extraction_status: ExtractionStatus
    download_status: DownloadStatus
    queue_position: int
    created_at: datetime
    updated_at: datetime
    original_title: str = ""
    name_edited: bool = False
    last_error: str = ""
    retry_count: int = 0
    retry_at: datetime | None = None
    completed_at: datetime | None = None
    selection_mode: SelectionMode = SelectionMode.AUTO
    settings: TaskSettings = field(default_factory=TaskSettings)

    @property
    def login_required(self) -> bool:
        return (
            self.extraction_status is ExtractionStatus.FAILED
            and self.download_status is not DownloadStatus.COMPLETED
            and self.last_error.startswith(LOGIN_REQUIRED_PREFIX)
        )


@dataclass(frozen=True)
class CreateTaskRequest:
    addresses: str
    save_directory: str
    settings: TaskSettings = field(default_factory=TaskSettings)


@dataclass(frozen=True)
class Candidate:
    url: str
    label: str = ""
    estimated_bytes: int | None = None
    duration_seconds: float | None = None
    segment_count: int = 0
    bandwidth: int = 0
    valid: bool = True
    player_duration: float | None = None


@dataclass(frozen=True)
class DownloadItem:
    id: str
    task_id: str
    source_url: str
    label: str
    output_index: int
    status: ItemStatus
    estimated_bytes: int | None = None
    duration_seconds: float | None = None
    segment_count: int = 0
    bandwidth: int = 0
    duration_backup: bool = False
    player_duration: float | None = None
    playlist_duration: float | None = None
    file_duration: float | None = None
    integrity_error: str = ""
    valid: bool = True
    output_path: str = ""
    downloaded_bytes: int = 0
    total_bytes: int = 0
    progress_percent: float = 0.0
    speed_bps: float = 0.0
    eta_seconds: float = 0.0


@dataclass(frozen=True)
class LogEntry:
    id: int
    task_id: str
    level: str
    category: str
    message: str
    created_at: datetime


@dataclass(frozen=True)
class DeletionPreview:
    task_id: str
    output_files: tuple[Path, ...]
    total_bytes: int
