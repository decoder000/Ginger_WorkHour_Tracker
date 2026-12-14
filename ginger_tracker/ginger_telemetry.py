"""Safe, non-locking read-only telemetry reader for ``C:\\Ginger 2026``.

Monitors ``C:\\Ginger 2026\\LOG``, ``C:\\Ginger 2026\\user``,
``C:\\Ginger 2026\\user_conf``, ``C:\\Ginger 2026\\.gingerprop``, and
``C:\\Ginger 2026\\config\\config.ini`` strictly in shared-read / read-only mode
so concurrent ``ginger-2025.exe`` instances never experience file-lock
conflicts. Missing or custom paths degrade gracefully with zero errors.
"""

from __future__ import annotations

from collections import Counter
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Protocol


DEFAULT_GINGER_2026_DIR = Path(r"C:\Ginger 2026")
ENV_GINGER_TELEMETRY_DIR = "GINGER_TELEMETRY_DIR"

_MAX_LOG_READ_BYTES = 2 * 1024 * 1024
_MAX_STATE_READ_BYTES = 2 * 1024 * 1024
_PRIME_HEAD_BYTES = 32 * 1024
_PRIME_TAIL_BYTES = 64 * 1024
_MAX_PARTIAL_LINE_BYTES = 256 * 1024

# Intra-telemetry cooldown for unnamed submission events on the same stream/user
_STREAM_SUBMIT_COOLDOWN_S = 6.0
# Retention window before a completed task key can be counted again (e.g. rework)
_TASK_KEY_DEDUP_WINDOW_S = 20.0
_TOPO_CHECK_COOLDOWN_S = 1.0

_GLOG_FILENAME_RE = re.compile(
    r"^(?P<level>Info|Warning|Error|Fatal)\.(?P<rest>(?P<stamp>\d{8}-\d{6})\.(?P<pid>\d+)(?:\..+)?)\.log$",
    re.IGNORECASE,
)
_GENERIC_PID_FILENAME_RE = re.compile(
    r"(?:^|[._-])(?:pid[_-]?)?(?P<pid>\d{2,7})(?:[._-]|$)",
    re.IGNORECASE,
)

_GLOG_LEVEL_PRIORITY = {
    "info": 0,
    "warning": 1,
    "error": 2,
    "fatal": 3,
}

# Log body extraction patterns (verified against live ginger-2025.exe glog traces)
_LOG_MEM_PID_RE = re.compile(r"@@@Mem:[0-9.]+;\s*pid:(\d+)")
_LOG_USER_ID_RE = re.compile(
    r'(?:\buser_id:\s*"([A-Za-z0-9_.-]+)"|\buserID:\s*([A-Za-z0-9_.-]+))'
)
_LOG_WS_ID_RE = re.compile(r'"id"\s*:\s*"([^"]+)"')
_LOG_WS_ROLE_RE = re.compile(r'"role"\s*:\s*"([^"]+)"')

_LOG_ROLE_FIELD_RE = re.compile(
    r'\b(?P<field>labeler_id|labeler_name|checker_id|checker_name|judger_id|judger_name|reviewer_id|reviewer_name):\s*"(?P<val>[^"]*)"'
)
_LOG_TASK_NAME_RE = re.compile(r'\btask_name:\s*"([^"]+)"')
_LOG_TASK_ID_RE = re.compile(r"\btask_id:\s*(\d+)")
_LOG_ADD_BUFFER_RE = re.compile(r"######Add Buffer:(\S+)")
_LOG_KEY_CHANGED_RE = re.compile(r"log key changed:[^;]*;\s*new key:(\S*)")
_LOG_DOWNLOAD_FINISHED_RE = re.compile(
    r"(?:\bDownLoad Finished\b|##fetchTaskFinish Finish\b)",
    re.IGNORECASE,
)

_LOG_TOPO_CHECK_RE = re.compile(
    r"(?:\bTopology Check Time:[0-9.]+|\bContextUpdateTopologyCheck\b)"
)
_LOG_LINTER_ERR_RE = re.compile(r"linter_check\.cpp:\d+\]\s*Has error:\s*(\d+)")
_LOG_BOUNDARY_LINT_RE = re.compile(r"\bBoundary Lint Info Size:\s*(\d+)")

_LOG_SUBMIT_TASK_RE = re.compile(
    r"@!!\s*(?:submitTask|Submit task start):(\S+)"
)
_LOG_TOPO_FINISH_RE = re.compile(r"@!!\s*topo check finish:(\S+)")
_LOG_SUBMIT_POST_ENTER_RE = re.compile(
    r"enter post\(\):\s*server_url:\s*\S+/submit_user_task\b"
)
_LOG_SUBMIT_POST_END_RE = re.compile(
    r"end post\(\)\s*server_url:\s*\S+/submit_user_task;\s*curl_code:\s*(-?\d+);\s*http_code:\s*(\d+)"
)
_LOG_SUBMIT_FINISH_RE = re.compile(r"(?:^|\]\s*)Submit Finish\s*$")
_LOG_SUBMIT_CODE_RE = re.compile(r"(?:^|\]\s*)submit code:\s*(-?\d+)\s*$")

# State & config file patterns
_GINGERPROP_TITLE_RE = re.compile(r"<title>([^<]+)</title>", re.IGNORECASE)
_KV_QUOTED_RE = re.compile(r'^\s*([A-Za-z_][A-Za-z0-9_]*)\s*[:=]\s*"([^"]*)"\s*$')
_KV_BARE_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*[:=]\s*([^\s{#]+)\s*$")

# Task History counter patterns (INI, protobuf-text, JSON, or log lines)
_HIST_SUBMITTED_RE = re.compile(
    r'(?:"?(?:submitted(?:_count|_tasks|_maps)?|total_submitted|Submitted)"?\s*[:=]\s*(\d+))',
    re.IGNORECASE,
)
_HIST_UNDER_REVIEW_RE = re.compile(
    r'(?:"?(?:under[\s_-]?review(?:_count|_tasks|_maps)?|reviewing(?:_count|_tasks)?|in[\s_-]?review(?:_count|_tasks)?|pending[\s_-]?review(?:_count|_tasks)?|Under\s+Review)"?\s*[:=]\s*(\d+))',
    re.IGNORECASE,
)
_HIST_APPROVED_RE = re.compile(
    r'(?:"?(?:approved(?:_count|_tasks|_maps)?|accepted(?:_count|_tasks)?|passed(?:_count|_tasks)?|Approved)"?\s*[:=]\s*(\d+))',
    re.IGNORECASE,
)
_LOG_TASK_STATUS_RE = re.compile(
    r'(?:"?(?:task_status|review_status|audit_status|status)"?\s*[:=]\s*"?(APPROVED|ACCEPTED|PASSED|REVIEW_PASSED|UNDER_REVIEW|UNDER REVIEW|IN_REVIEW|IN REVIEW|REVIEWING|PENDING_REVIEW|CHECKING|SUBMITTED)"?)',
    re.IGNORECASE,
)

_APPROVED_STATUSES = frozenset(
    {"approved", "accepted", "passed", "review_passed", "audit_passed", "completed_approved"}
)
_UNDER_REVIEW_STATUSES = frozenset(
    {
        "under_review",
        "under review",
        "reviewing",
        "in_review",
        "in review",
        "pending_review",
        "pending review",
        "checking",
        "auditing",
        "waiting_review",
    }
)
_SUBMITTED_STATUSES = frozenset({"submitted", "finished", "completed", "done"})
_STATUS_RANK = {"": 0, "submitted": 1, "under_review": 2, "approved": 3}


class DebugSink(Protocol):
    @property
    def enabled(self) -> bool: ...

    def log_event(self, tag: str, message: str) -> None: ...


def default_ginger_dir() -> Path:
    override = os.environ.get(ENV_GINGER_TELEMETRY_DIR, "").strip()
    if override:
        return Path(override)
    return DEFAULT_GINGER_2026_DIR


# ----------------------------------------------------------------------
# Non-Locking Shared-Read File I/O (FILE_SHARE_READ|WRITE|DELETE on Win32)
# ----------------------------------------------------------------------
if sys.platform == "win32":
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _GENERIC_READ = 0x80000000
    _FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004  # READ | WRITE | DELETE
    _OPEN_EXISTING = 3
    _FILE_ATTRIBUTE_NORMAL = 0x00000080
    _FILE_FLAG_SEQUENTIAL_SCAN = 0x08000000
    _FILE_BEGIN = 0
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    _CreateFileW = _k32.CreateFileW
    _CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _CreateFileW.restype = wintypes.HANDLE

    _GetFileSizeEx = _k32.GetFileSizeEx
    _GetFileSizeEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_longlong)]
    _GetFileSizeEx.restype = wintypes.BOOL

    _SetFilePointerEx = _k32.SetFilePointerEx
    _SetFilePointerEx.argtypes = [
        wintypes.HANDLE,
        ctypes.c_longlong,
        ctypes.POINTER(ctypes.c_longlong),
        wintypes.DWORD,
    ]
    _SetFilePointerEx.restype = wintypes.BOOL

    _ReadFile = _k32.ReadFile
    _ReadFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    _ReadFile.restype = wintypes.BOOL

    _CloseHandle = _k32.CloseHandle
    _CloseHandle.argtypes = [wintypes.HANDLE]
    _CloseHandle.restype = wintypes.BOOL


def shared_read_range(
    path: Path,
    offset: int = 0,
    max_bytes: int = _MAX_LOG_READ_BYTES,
) -> tuple[bytes, int] | None:
    """Read up to ``max_bytes`` starting at ``offset`` using non-locking
    shared-read semantics. Returns ``(data, total_file_size)`` or ``None`` if
    the file cannot be opened."""
    if max_bytes <= 0:
        return b"", 0

    if sys.platform == "win32":
        handle = _CreateFileW(
            str(path),
            _GENERIC_READ,
            _FILE_SHARE_ALL,
            None,
            _OPEN_EXISTING,
            _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_SEQUENTIAL_SCAN,
            None,
        )
        if not handle or handle == _INVALID_HANDLE_VALUE:
            return None
        try:
            total_ll = ctypes.c_longlong(0)
            if not _GetFileSizeEx(handle, ctypes.byref(total_ll)):
                return None
            total_size = int(total_ll.value)
            start = max(0, total_size + offset) if offset < 0 else max(0, offset)
            if start >= total_size:
                return b"", total_size
            if start > 0:
                if not _SetFilePointerEx(
                    handle, ctypes.c_longlong(start), None, _FILE_BEGIN
                ):
                    return None
            remaining = min(max_bytes, total_size - start)
            chunks: list[bytes] = []
            buf_size = min(65536, remaining)
            buf = ctypes.create_string_buffer(buf_size)
            read_dw = wintypes.DWORD(0)
            while remaining > 0:
                to_read = min(buf_size, remaining)
                ok = _ReadFile(handle, buf, to_read, ctypes.byref(read_dw), None)
                if not ok or read_dw.value == 0:
                    break
                got = int(read_dw.value)
                chunks.append(buf.raw[:got])
                remaining -= got
            return b"".join(chunks), total_size
        except OSError:
            return None
        finally:
            _CloseHandle(handle)

    # Non-Windows POSIX fallback
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        total_size = int(st.st_size)
        start = max(0, total_size + offset) if offset < 0 else max(0, offset)
        if start >= total_size:
            return b"", total_size
        if start > 0:
            os.lseek(fd, start, os.SEEK_SET)
        remaining = min(max_bytes, total_size - start)
        chunks = []
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks), total_size
    except OSError:
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def shared_read_text(path: Path, max_bytes: int = _MAX_STATE_READ_BYTES) -> str | None:
    res = shared_read_range(path, offset=0, max_bytes=max_bytes)
    if res is None:
        return None
    raw, _ = res
    return raw.decode("utf-8", errors="replace")


def _safe_stat_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def _clean_role_id(raw: str) -> str:
    val = raw.strip()
    if not val or val in ("0", "0:0"):
        return ""
    return val


def _extract_id_prefix(role_val: str) -> str:
    cleaned = _clean_role_id(role_val)
    if not cleaned:
        return ""
    return cleaned.split(":", 1)[0].strip()


# ----------------------------------------------------------------------
# Telemetry Data Structures
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class TaskHistoryMetrics:
    submitted: int = 0
    under_review: int = 0
    approved: int = 0
    source: str = ""
    updated_at: float = 0.0


@dataclass(frozen=True)
class TelemetryEvent:
    kind: str  # "map_submitted" | "task_loaded" | "topology_checked" | "topology_error" | "topology_cleared"
    ts: float
    source: str  # "telemetry_log" | "telemetry_state"
    detail: str
    event_key: str
    pid: int = 0
    user_id: str = ""
    role: str = ""
    task_id: str = ""
    task_name: str = ""


@dataclass
class UserMetadata:
    user_id: str
    role: str = ""
    display_name: str = ""
    labeler_id: str = ""
    checker_id: str = ""
    judger_id: str = ""
    reviewer_id: str = ""
    active_task_id: str = ""
    active_task_name: str = ""
    project_id: str = ""
    last_pid: int = 0


@dataclass(frozen=True)
class CachedTaskEntry:
    section: str  # "EDITING" | "REVIEWING" | "REVISION" | "FINISHED" | "SUBMITTED" | "APPROVED" | ...
    task_id: str
    name: str
    task_type: str = ""
    project_id: str = ""
    labeler_id: str = ""
    checker_id: str = ""
    judger_id: str = ""
    reviewer_id: str = ""
    submitted: bool = False
    status: str = ""
    under_review: bool = False
    approved: bool = False


@dataclass
class _LogStreamState:
    session_key: str
    path: Path
    offset: int = 0
    pid: int = 0
    user_id: str = ""
    role: str = ""
    labeler_id: str = ""
    checker_id: str = ""
    judger_id: str = ""
    reviewer_id: str = ""
    current_task_id: str = ""
    current_task_name: str = ""
    submitting_task_id: str = ""
    submitting_task_name: str = ""
    submit_error_blocked: bool = False
    submitted_in_attempt: bool = False
    in_submit_post: bool = False
    last_submit_ts: float = -1e9
    last_topo_check_ts: float = -1e9
    last_meta_digest: tuple[str, ...] = ()


def classify_task_status(
    section: str = "",
    status: str = "",
    *,
    submitted: bool = False,
    under_review: bool = False,
    approved: bool = False,
) -> str:
    """Normalize a task's review/history state into ``approved``,
    ``under_review``, ``submitted``, or ``""``."""
    st_norm = (status or "").strip().casefold().replace("-", "_")
    sec_norm = (section or "").strip().casefold().replace("-", "_")
    if approved or st_norm in _APPROVED_STATUSES or sec_norm in _APPROVED_STATUSES:
        return "approved"
    if under_review or st_norm in _UNDER_REVIEW_STATUSES or sec_norm in _UNDER_REVIEW_STATUSES:
        return "under_review"
    if submitted or st_norm in _SUBMITTED_STATUSES or sec_norm in _SUBMITTED_STATUSES:
        return "submitted"
    return ""


def parse_task_history_counters(text: str) -> dict[str, int]:
    """Extract explicit Task History counters (``submitted``, ``under_review``,
    ``approved``) from INI, protobuf-text, JSON, or log text."""
    out: dict[str, int] = {}
    if not text:
        return out
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                _extract_json_history_counters(obj, out)
        except (ValueError, TypeError):
            pass
    for key, pat in (
        ("submitted", _HIST_SUBMITTED_RE),
        ("under_review", _HIST_UNDER_REVIEW_RE),
        ("approved", _HIST_APPROVED_RE),
    ):
        for m in pat.finditer(text):
            try:
                val = int(m.group(1))
            except (ValueError, TypeError):
                continue
            if val >= 0:
                out[key] = max(out.get(key, 0), val)
    return out


def _extract_json_history_counters(obj: dict, out: dict[str, int], depth: int = 0) -> None:
    if depth > 4:
        return
    for raw_k, raw_v in obj.items():
        k_norm = str(raw_k).strip().casefold().replace(" ", "_").replace("-", "_")
        if isinstance(raw_v, bool):
            continue
        if isinstance(raw_v, int) and raw_v >= 0:
            if k_norm in ("submitted", "submitted_count", "submitted_tasks", "submitted_maps", "total_submitted"):
                out["submitted"] = max(out.get("submitted", 0), raw_v)
            elif k_norm in (
                "under_review",
                "under_review_count",
                "under_review_tasks",
                "reviewing",
                "reviewing_count",
                "in_review",
                "in_review_count",
                "pending_review",
                "pending_review_count",
            ):
                out["under_review"] = max(out.get("under_review", 0), raw_v)
            elif k_norm in ("approved", "approved_count", "approved_tasks", "accepted", "accepted_count", "passed", "passed_count"):
                out["approved"] = max(out.get("approved", 0), raw_v)
        elif isinstance(raw_v, dict):
            _extract_json_history_counters(raw_v, out, depth + 1)


def parse_task_cache_text(text: str) -> list[CachedTaskEntry]:
    """Parse ``C:\\Ginger 2026\\user\\<uid>\\task_cache.txt`` protobuf-text blocks."""
    entries: list[CachedTaskEntry] = []
    depth = 0
    top_section = ""
    concrete_depth: int | None = None
    fields: dict[str, str] = {}

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        # Count braces outside double quotes
        in_quotes = False
        esc = False
        opens = 0
        closes = 0
        for ch in line:
            if esc:
                esc = False
                continue
            if ch == "\\":
                esc = True
                continue
            if ch == '"':
                in_quotes = not in_quotes
                continue
            if not in_quotes:
                if ch == "{":
                    opens += 1
                elif ch == "}":
                    closes += 1

        if opens > 0 and closes == 0:
            block_name = line.split("{", 1)[0].strip()
            if depth == 0 and block_name:
                top_section = block_name.upper()
            elif block_name == "concrete_task" and concrete_depth is None:
                concrete_depth = depth + opens
                fields = {}
            depth += opens
            continue

        if concrete_depth is not None and depth >= concrete_depth:
            m_q = _KV_QUOTED_RE.match(line)
            if m_q:
                k, v = m_q.group(1), m_q.group(2)
                if k in ("status", "task_status", "review_status", "audit_status", "state"):
                    fields["status"] = v
                elif depth == concrete_depth or k not in fields:
                    fields[k] = v
            else:
                m_b = _KV_BARE_RE.match(line)
                if m_b:
                    k, v = m_b.group(1), m_b.group(2)
                    if k in ("submitted", "approved", "under_review", "in_review"):
                        fields[k] = v.casefold()
                    elif k in ("status", "task_status", "review_status", "audit_status", "state"):
                        fields["status"] = v
                    elif depth == concrete_depth:
                        fields[k] = v

        if closes > 0:
            new_depth = max(0, depth + opens - closes)
            if concrete_depth is not None and new_depth < concrete_depth:
                tid = fields.get("id", "").strip()
                tname = fields.get("name", "").strip()
                if tid == "0":
                    tid = ""
                if tid or tname:
                    entries.append(
                        CachedTaskEntry(
                            section=top_section,
                            task_id=tid,
                            name=tname,
                            task_type=fields.get("type", ""),
                            project_id=fields.get("project_id", ""),
                            labeler_id=_clean_role_id(fields.get("labeler_id", "")),
                            checker_id=_clean_role_id(fields.get("checker_id", "")),
                            judger_id=_clean_role_id(fields.get("judger_id", "")),
                            reviewer_id=_clean_role_id(fields.get("reviewer_id", "")),
                            submitted=(fields.get("submitted") == "true"),
                            status=fields.get("status", ""),
                            under_review=(
                                fields.get("under_review") == "true"
                                or fields.get("in_review") == "true"
                            ),
                            approved=(fields.get("approved") == "true"),
                        )
                    )
                concrete_depth = None
                fields = {}
            if new_depth == 0:
                top_section = ""
            depth = new_depth
        else:
            depth = max(0, depth + opens - closes)

    return entries


def parse_user_status_task_history_details(
    text: str,
) -> tuple[list[str], dict[str, str], dict[str, int]]:
    """Extract ordered ``task_names``, optional per-task status map, and
    explicit Task History counters from ``user_status_info.ini``."""
    names: list[str] = []
    statuses: dict[str, str] = {}
    counters = parse_task_history_counters(text)
    in_history = False
    history_depth = 0
    depth = 0
    last_name = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if not in_history:
            if line.startswith("task_history") and "{" in line:
                in_history = True
                opens = line.count("{")
                closes = line.count("}")
                history_depth = depth + opens
                depth = max(0, depth + opens - closes)
                if depth < history_depth:
                    in_history = False
                continue
            if depth == 0 and line.startswith("cmt_template_info") and "{" in line:
                break
            depth = max(0, depth + line.count("{") - line.count("}"))
        else:
            m_q = _KV_QUOTED_RE.match(line)
            m_b = None if m_q else _KV_BARE_RE.match(line)
            m = m_q or m_b
            if m:
                k, v = m.group(1), m.group(2).strip()
                if k in ("task_names", "task_name", "name") and v:
                    names.append(v)
                    last_name = v
                    statuses.setdefault(v, "submitted")
                elif k in ("status", "task_status", "review_status", "audit_status", "state") and last_name:
                    cls = classify_task_status(status=v)
                    if cls:
                        statuses[last_name] = cls
            depth = max(0, depth + line.count("{") - line.count("}"))
            if depth < history_depth:
                in_history = False
                last_name = ""
    return names, statuses, counters


def parse_user_status_task_history(text: str) -> list[str]:
    """Extract ordered ``task_names`` entries inside ``task_history { ... }``
    from ``user_status_info.ini``."""
    names, _statuses, _counters = parse_user_status_task_history_details(text)
    return names


class GingerTelemetryReader:
    """Safe, incremental read-only telemetry monitor for ``C:\\Ginger 2026``."""

    def __init__(
        self,
        ginger_dir: Path | str | None = DEFAULT_GINGER_2026_DIR,
        *,
        debug_logger: DebugSink | None = None,
        prime_existing: bool = True,
        auto_adopt_exe: bool = False,
    ) -> None:
        self.ginger_dir: Path | None = (
            Path(ginger_dir) if ginger_dir is not None else None
        )
        self.debug_logger = debug_logger
        self.prime_existing = bool(prime_existing)
        self.auto_adopt_exe = bool(auto_adopt_exe)

        self.categories: tuple[str, ...] = ()
        self.software_config: dict[str, str] = {}
        self.user_conf_values: dict[str, str] = {}
        self.users: dict[str, UserMetadata] = {}
        self.pid_to_user: dict[int, str] = {}
        self.user_to_pid: dict[str, int] = {}

        self._streams: dict[str, _LogStreamState] = {}
        self._stat_cache: dict[Path, tuple[int, int]] = {}
        self._active_task_by_user: dict[str, str] = {}
        self._finished_cache_keys_by_user: dict[str, set[str]] = {}
        self._editing_cache_keys_by_user: dict[str, set[str]] = {}
        self._history_counts_by_user: dict[str, Counter[str]] = {}
        self._task_status_by_source: dict[str, dict[str, str]] = {}
        self._explicit_history_by_source: dict[str, dict[str, int]] = {}
        self.task_history: TaskHistoryMetrics = TaskHistoryMetrics()

        # Deduplication registries (key -> last_emitted_ts)
        self._completed_task_keys: dict[str, float] = {}
        self._last_user_submit_ts: dict[str, float] = {}
        # Priming is lazy: it runs on the first poll() (i.e. on the background
        # worker thread) so constructing the reader never blocks the UI thread.
        self._primed = False

    @property
    def primed(self) -> bool:
        return self._primed

    # ------------------------------------------------------------------
    # Lifecycle & Configuration
    # ------------------------------------------------------------------
    def set_ginger_dir(self, ginger_dir: Path | str | None) -> None:
        """Update the configured Ginger root directory and reset cached state."""
        new_path = Path(str(ginger_dir).strip()) if ginger_dir is not None and str(ginger_dir).strip() else None
        if new_path == self.ginger_dir:
            return
        self.ginger_dir = new_path
        self.reset()
        self._log("TELEMETRY_META", f"Configured Ginger folder updated to {str(new_path) if new_path else '(disabled)'!r}")

    def adopt_exe_path(self, exe_path: str) -> None:
        """If ``auto_adopt_exe`` is enabled and ``ginger_dir`` does not exist,
        adopt the parent directory of a running ``ginger-2025.exe`` when it has
        Ginger telemetry structure (``LOG/``, ``user/``, ``user_conf/``, or ``.gingerprop``)."""
        if not self.auto_adopt_exe or not exe_path:
            return
        try:
            if self.ginger_dir is not None and self.ginger_dir.is_dir():
                return
            candidate = Path(exe_path).resolve().parent
            if (
                (candidate / "LOG").is_dir()
                or (candidate / "user").is_dir()
                or (candidate / "user_conf").is_dir()
                or (candidate / ".gingerprop").is_file()
            ):
                self.ginger_dir = candidate
                self._primed = False
        except OSError:
            pass

    def reset(self) -> None:
        """Clear cached state and re-prime current EOF/snapshots so historical
        events prior to the reset are not re-emitted."""
        self._streams.clear()
        self._stat_cache.clear()
        self._active_task_by_user.clear()
        self._finished_cache_keys_by_user.clear()
        self._editing_cache_keys_by_user.clear()
        self._history_counts_by_user.clear()
        self._task_status_by_source.clear()
        self._explicit_history_by_source.clear()
        self.task_history = TaskHistoryMetrics()
        self._completed_task_keys.clear()
        self._last_user_submit_ts.clear()
        self._primed = False

    def clear_dedup_history(self) -> None:
        """Clear recent submission deduplication keys (e.g. after Undo)."""
        self._completed_task_keys.clear()
        self._last_user_submit_ts.clear()
        for st in self._streams.values():
            st.submitted_in_attempt = False
            st.last_submit_ts = -1e9

    def prime(self, now: float | None = None) -> None:
        """Snapshot pre-existing logs and state files without emitting
        historical submission increments."""
        ts = time.time() if now is None else now
        self._poll_internal(ts, priming=True)
        self._primed = True

    def log_metadata_summary(self) -> None:
        """Write a concise summary of known ``C:\\Ginger 2026`` metadata to
        ``detection_debug.log`` when diagnostic logging is toggled ON."""
        if self.debug_logger is None or not self.debug_logger.enabled:
            return
        root_str = str(self.ginger_dir) if self.ginger_dir is not None else "(disabled)"
        exists = False
        try:
            exists = bool(self.ginger_dir is not None and self.ginger_dir.is_dir())
        except OSError:
            exists = False
        self._log(
            "TELEMETRY_META",
            f"root={root_str!r} exists={exists} categories={len(self.categories)} "
            f"users={sorted(self.users.keys())} pid_map={dict(self.pid_to_user)} "
            f"task_history=(submitted={self.task_history.submitted}, "
            f"under_review={self.task_history.under_review}, approved={self.task_history.approved})",
        )
        for uid, umeta in sorted(self.users.items()):
            self._log(
                "TELEMETRY_META",
                f"user_id={uid!r} role={umeta.role!r} name={umeta.display_name!r} "
                f"labeler_id={umeta.labeler_id!r} checker_id={umeta.checker_id!r} "
                f"active_task_id={umeta.active_task_id!r} active_task_name={umeta.active_task_name!r} "
                f"pid={umeta.last_pid}",
            )

    # ------------------------------------------------------------------
    # Metadata Lookup Helpers (for HWND <-> PID <-> User correlation)
    # ------------------------------------------------------------------
    def metadata_for_pid(self, pid: int) -> tuple[str, str, str, str]:
        """Return ``(user_id, role, task_id, task_name)`` known for ``pid``."""
        if pid <= 0:
            return ("", "", "", "")
        best_stream: _LogStreamState | None = None
        for st in self._streams.values():
            if st.pid == pid:
                best_stream = st
        uid = self.pid_to_user.get(pid, "") or (best_stream.user_id if best_stream else "")
        umeta = self.users.get(uid) if uid else None
        role = (
            (best_stream.role if best_stream and best_stream.role else "")
            or (umeta.role if umeta else "")
        )
        stream_tname = (
            (best_stream.submitting_task_name or best_stream.current_task_name)
            if best_stream
            else ""
        )
        stream_tid = (
            (best_stream.submitting_task_id or best_stream.current_task_id)
            if best_stream
            else ""
        )
        tname = stream_tname or (umeta.active_task_name if umeta else "")
        # Never reuse a stale umeta.active_task_id when the log stream has
        # already moved on to a different task name without a task_id yet.
        use_umeta_tid = (
            umeta is not None
            and bool(umeta.active_task_id)
            and (
                not stream_tname
                or not umeta.active_task_name
                or stream_tname == umeta.active_task_name
            )
        )
        tid = stream_tid or (umeta.active_task_id if use_umeta_tid and umeta else "")
        return (uid, role, tid, tname)

    def pid_for_user(self, user_id: str) -> int:
        if not user_id:
            return 0
        return self.user_to_pid.get(user_id, 0)

    # ------------------------------------------------------------------
    # Poll Entry Point
    # ------------------------------------------------------------------
    def poll(self, now: float | None = None) -> list[TelemetryEvent]:
        """Poll ``C:\\Ginger 2026`` for newly appended log events and state
        transitions. Safe to invoke on every worker tick; never raises."""
        ts = time.time() if now is None else now
        if self.prime_existing and not self._primed:
            self.prime(ts)
            return []
        self._primed = True
        return self._poll_internal(ts, priming=False)

    def _poll_internal(self, now: float, *, priming: bool) -> list[TelemetryEvent]:
        root = self.ginger_dir
        if root is None:
            return []
        try:
            if not root.is_dir():
                return []
        except OSError:
            return []

        events: list[TelemetryEvent] = []
        self._scan_gingerprop(root)
        self._scan_config_ini(root)
        self._scan_user_conf(root, now)
        events.extend(self._scan_logs(root / "LOG", now, priming=priming))
        events.extend(self._scan_users(root / "user", now, priming=priming))
        self._recompute_task_history(now)
        return events

    def _evict_stat_prefix(self, prefix_dir: Path, keep: set[Path] | None = None) -> None:
        keep_set = keep or set()
        for cached_path in [p for p in self._stat_cache if p not in keep_set]:
            try:
                if cached_path == prefix_dir or prefix_dir in cached_path.parents:
                    self._stat_cache.pop(cached_path, None)
            except Exception:
                pass

    def _recompute_task_history(self, now: float) -> None:
        merged_status: dict[str, str] = {}
        sources_used: list[str] = []
        for src_key, tmap in self._task_status_by_source.items():
            if tmap:
                sources_used.append(src_key.split(":", 1)[0])
            for tkey, st in tmap.items():
                prev = merged_status.get(tkey, "")
                if _STATUS_RANK.get(st, 0) > _STATUS_RANK.get(prev, 0):
                    merged_status[tkey] = st

        derived_submitted = sum(1 for st in merged_status.values() if st == "submitted")
        derived_under_review = sum(1 for st in merged_status.values() if st == "under_review")
        derived_approved = sum(1 for st in merged_status.values() if st == "approved")

        exp_submitted = 0
        exp_under_review = 0
        exp_approved = 0
        for src_key, cnts in self._explicit_history_by_source.items():
            if cnts:
                sources_used.append(src_key.split(":", 1)[0])
            exp_submitted = max(exp_submitted, cnts.get("submitted", 0))
            exp_under_review = max(exp_under_review, cnts.get("under_review", 0))
            exp_approved = max(exp_approved, cnts.get("approved", 0))

        sub = max(derived_submitted, exp_submitted)
        rev = max(derived_under_review, exp_under_review)
        app = max(derived_approved, exp_approved)
        src_desc = ",".join(sorted(set(sources_used)))

        prev_m = self.task_history
        if (sub, rev, app) != (prev_m.submitted, prev_m.under_review, prev_m.approved):
            self.task_history = TaskHistoryMetrics(
                submitted=sub,
                under_review=rev,
                approved=app,
                source=src_desc,
                updated_at=now,
            )
            self._log(
                "TELEMETRY_HISTORY",
                f"Task History updated: submitted={sub} under_review={rev} approved={app} source={src_desc!r}",
            )

    def _log(self, tag: str, message: str) -> None:
        if self.debug_logger is not None and self.debug_logger.enabled:
            self.debug_logger.log_event(tag, message)

    def _ensure_user(self, user_id: str) -> UserMetadata:
        um = self.users.get(user_id)
        if um is None:
            um = UserMetadata(user_id=user_id)
            self.users[user_id] = um
        return um

    def _bind_pid_user(self, pid: int, user_id: str) -> None:
        if pid > 0 and user_id:
            self.pid_to_user[pid] = user_id
            self.user_to_pid[user_id] = pid
            um = self._ensure_user(user_id)
            um.last_pid = pid

    def _infer_role_from_ids(
        self,
        user_id: str,
        *,
        labeler_id: str = "",
        checker_id: str = "",
        judger_id: str = "",
        reviewer_id: str = "",
        explicit_role: str = "",
    ) -> tuple[str, str]:
        """Infer ``(role, display_name)`` for ``user_id`` from task assignment fields."""
        role = explicit_role.strip().casefold()
        disp = ""
        pairs = (
            ("reviewer", reviewer_id),
            ("judger", judger_id),
            ("checker", checker_id),
            ("labeler", labeler_id),
        )
        for candidate_role, raw_val in pairs:
            cleaned = _clean_role_id(raw_val)
            if not cleaned:
                continue
            parts = cleaned.split(":", 1)
            id_part = parts[0].strip()
            name_part = parts[1].strip() if len(parts) > 1 and parts[1].strip() != "0" else ""
            if user_id and id_part == user_id:
                if not role:
                    role = candidate_role
                if name_part and not disp:
                    disp = name_part
        return role, disp

    # ------------------------------------------------------------------
    # 1. Static / Config Readers (.gingerprop, config.ini, user_conf)
    # ------------------------------------------------------------------
    def _scan_gingerprop(self, root: Path) -> None:
        prop_path = root / ".gingerprop"
        sig = _safe_stat_sig(prop_path)
        if sig is None or self._stat_cache.get(prop_path) == sig:
            return
        self._stat_cache[prop_path] = sig
        text = shared_read_text(prop_path, max_bytes=256 * 1024)
        if text is None:
            return
        titles = tuple(
            t.strip() for t in _GINGERPROP_TITLE_RE.findall(text) if t.strip()
        )
        self.categories = titles
        preview = ", ".join(titles[:5])
        self._log(
            "TELEMETRY_META",
            f".gingerprop loaded ({len(titles)} categories: {preview})",
        )

    def _scan_config_ini(self, root: Path) -> None:
        cfg_path = root / "config" / "config.ini"
        sig = _safe_stat_sig(cfg_path)
        if sig is None or self._stat_cache.get(cfg_path) == sig:
            return
        self._stat_cache[cfg_path] = sig
        text = shared_read_text(cfg_path, max_bytes=256 * 1024)
        if text is None:
            return
        parsed: dict[str, str] = {}
        for raw_line in text.splitlines():
            line = raw_line.strip()
            m_q = _KV_QUOTED_RE.match(line)
            if m_q:
                k, v = m_q.group(1), m_q.group(2)
                if k in ("party", "id", "project_name", "user_id", "role"):
                    parsed.setdefault(k, v)
            else:
                m_b = _KV_BARE_RE.match(line)
                if m_b:
                    k, v = m_b.group(1), m_b.group(2)
                    if k in ("project_id", "auto_download", "user_id"):
                        parsed.setdefault(k, v)
        self.software_config = parsed
        if parsed:
            self._log("TELEMETRY_META", f"config.ini loaded: {parsed}")

    def _scan_user_conf(self, root: Path, now: float = 0.0) -> None:
        uc_dir = root / "user_conf"
        try:
            if not uc_dir.is_dir():
                self._evict_stat_prefix(uc_dir)
                for k in [k for k in self._explicit_history_by_source if k.startswith("user_conf:")]:
                    self._explicit_history_by_source.pop(k, None)
                return
            files: list[Path] = []
            for entry in sorted(uc_dir.iterdir(), key=lambda p: p.name.casefold()):
                try:
                    if entry.is_file():
                        files.append(entry)
                    elif entry.is_dir():
                        for sub in sorted(entry.iterdir(), key=lambda p: p.name.casefold()):
                            if sub.is_file():
                                files.append(sub)
                                if len(files) >= 32:
                                    break
                except OSError:
                    continue
                if len(files) >= 32:
                    break
        except OSError:
            return

        live_files = set(files)
        self._evict_stat_prefix(uc_dir, keep=live_files)
        live_src_keys = {f"user_conf:{f.relative_to(uc_dir).as_posix()}" for f in files}
        for stale_k in [
            k
            for k in self._explicit_history_by_source
            if k.startswith("user_conf:") and k not in live_src_keys
        ]:
            self._explicit_history_by_source.pop(stale_k, None)

        updated: dict[str, str] = {}
        for entry in files:
            sig = _safe_stat_sig(entry)
            if sig is None or sig[1] > 512 * 1024 or self._stat_cache.get(entry) == sig:
                continue
            self._stat_cache[entry] = sig
            text = shared_read_text(entry, max_bytes=256 * 1024)
            if text is None:
                continue
            rel = entry.relative_to(uc_dir).as_posix()
            file_vals: dict[str, str] = {}
            for raw_line in text.splitlines():
                line = raw_line.strip()
                m_q = _KV_QUOTED_RE.match(line) or _KV_BARE_RE.match(line)
                if m_q:
                    k, v = m_q.group(1), m_q.group(2)
                    if k.casefold() in (
                        "user_id",
                        "userid",
                        "id",
                        "role",
                        "labeler_id",
                        "checker_id",
                        "judger_id",
                        "reviewer_id",
                        "party",
                        "project_id",
                        "project_name",
                    ):
                        file_vals[k] = v
                        updated[f"{rel}:{k}"] = v
            for m_uid in _LOG_USER_ID_RE.finditer(text):
                uid = (m_uid.group(1) or m_uid.group(2) or "").strip()
                if uid and uid != "0":
                    um = self._ensure_user(uid)
                    file_vals["user_id"] = uid
                    updated[f"{rel}:user_id"] = uid
                    if "checker_id" in file_vals:
                        um.checker_id = _clean_role_id(file_vals["checker_id"])
                    if "labeler_id" in file_vals:
                        um.labeler_id = _clean_role_id(file_vals["labeler_id"])
            m_role = _LOG_WS_ROLE_RE.search(text)
            if m_role:
                role_v = m_role.group(1).strip()
                file_vals["role"] = role_v
                updated[f"{rel}:role"] = role_v

            hist_counts = parse_task_history_counters(text)
            src_key = f"user_conf:{rel}"
            if hist_counts:
                self._explicit_history_by_source[src_key] = hist_counts
            else:
                self._explicit_history_by_source.pop(src_key, None)

            self._log(
                "TELEMETRY_READ",
                f"dir='user_conf' file={rel!r} bytes={sig[1]} parsed={file_vals} history={hist_counts}",
            )

        if updated:
            self.user_conf_values.update(updated)
            self._log("TELEMETRY_META", f"user_conf updated: {updated}")

    # ------------------------------------------------------------------
    # 2. Incremental Log Tailing (C:\Ginger 2026\LOG)
    # ------------------------------------------------------------------
    def _select_log_files(self, log_dir: Path) -> list[tuple[str, int, Path]]:
        """Group glog sibling files by session suffix so ``Info.<session>.log``
        is preferred over duplicate ``Warning.<session>.log`` / ``Error.<session>.log``."""
        try:
            if not log_dir.is_dir():
                return []
            raw_entries = list(log_dir.iterdir())
        except OSError:
            return []

        grouped: dict[str, tuple[int, int, Path]] = {}
        for entry in raw_entries:
            name = entry.name
            if not name.casefold().endswith(".log"):
                continue
            try:
                if not entry.is_file():
                    continue
            except OSError:
                continue

            m_glog = _GLOG_FILENAME_RE.match(name)
            if m_glog:
                lvl = m_glog.group("level").casefold()
                prio = _GLOG_LEVEL_PRIORITY.get(lvl, 9)
                session_key = "glog:" + m_glog.group("rest").casefold()
                pid = int(m_glog.group("pid"))
                cur = grouped.get(session_key)
                if cur is None or prio < cur[0]:
                    grouped[session_key] = (prio, pid, entry)
            else:
                session_key = "file:" + name.casefold()
                m_pid = _GENERIC_PID_FILENAME_RE.search(name)
                pid = int(m_pid.group("pid")) if m_pid else 0
                grouped[session_key] = (0, pid, entry)

        selected = [
            (skey, pid, path)
            for skey, (_prio, pid, path) in sorted(grouped.items(), key=lambda kv: kv[0])
        ]
        return selected

    def _scan_logs(
        self, log_dir: Path, now: float, *, priming: bool
    ) -> list[TelemetryEvent]:
        selected = self._select_log_files(log_dir)
        if not selected:
            # Handle freshly cleared / empty LOG folder gracefully
            self._streams.clear()
            self._evict_stat_prefix(log_dir)
            for k in [k for k in self._task_status_by_source if k.startswith("log:")]:
                self._task_status_by_source.pop(k, None)
            for k in [k for k in self._explicit_history_by_source if k.startswith("log:")]:
                self._explicit_history_by_source.pop(k, None)
            return []

        events: list[TelemetryEvent] = []
        live_keys: set[str] = set()
        live_paths: set[Path] = set()

        for session_key, hint_pid, path in selected:
            live_keys.add(session_key)
            live_paths.add(path)
            stream = self._streams.get(session_key)
            if stream is None:
                stream = _LogStreamState(
                    session_key=session_key, path=path, offset=0, pid=hint_pid
                )
                self._streams[session_key] = stream
                if priming:
                    self._prime_log_stream(stream)
                    continue
            elif stream.path != path:
                # An Info.<session>.log appeared after Warning/Error.<session>.log:
                # adopt Info.<session>.log cleanly. If priming, prime to EOF; otherwise
                # parse from 0 while dedup keys prevent re-counting already seen tasks.
                stream.path = path
                stream.offset = 0
                if hint_pid and not stream.pid:
                    stream.pid = hint_pid
                if priming:
                    self._prime_log_stream(stream)
                    continue

            if priming:
                self._prime_log_stream(stream)
                continue

            events.extend(self._tail_log_stream(stream, now))

        self._evict_stat_prefix(log_dir, keep=live_paths)
        for stale_key in [k for k in self._streams if k not in live_keys]:
            self._streams.pop(stale_key, None)
            self._task_status_by_source.pop(f"log:{stale_key}", None)
            self._explicit_history_by_source.pop(f"log:{stale_key}", None)

        return events

    def _prime_log_stream(self, stream: _LogStreamState) -> None:
        """Read bounded header + tail of a pre-existing log file to populate
        PID/User/Role/Task metadata, then position ``stream.offset`` at EOF."""
        head_res = shared_read_range(stream.path, offset=0, max_bytes=_PRIME_HEAD_BYTES)
        if head_res is None:
            return
        head_bytes, total_size = head_res
        snippets = [head_bytes]
        if total_size > _PRIME_HEAD_BYTES:
            tail_start = max(_PRIME_HEAD_BYTES, total_size - _PRIME_TAIL_BYTES)
            tail_res = shared_read_range(
                stream.path, offset=tail_start, max_bytes=_PRIME_TAIL_BYTES
            )
            if tail_res is not None:
                snippets.append(tail_res[0])
        for raw in snippets:
            text = raw.decode("utf-8", errors="replace")
            for line in text.splitlines():
                self._extract_log_metadata_only(stream, line)
        stream.offset = total_size
        self._log(
            "TELEMETRY_READ",
            f"dir='LOG' file={stream.path.name!r} mode='prime' bytes={total_size} "
            f"pid={stream.pid} user_id={stream.user_id!r} task={stream.current_task_name or stream.current_task_id!r}",
        )
        self._maybe_log_stream_meta(stream)

    def _tail_log_stream(
        self, stream: _LogStreamState, now: float
    ) -> list[TelemetryEvent]:
        sig = _safe_stat_sig(stream.path)
        if sig is None:
            return []
        _mtime_ns, stat_size = sig
        if stat_size == stream.offset:
            return []
        if stat_size < stream.offset:
            # File truncated / rotated
            stream.offset = 0

        res = shared_read_range(
            stream.path, offset=stream.offset, max_bytes=_MAX_LOG_READ_BYTES
        )
        if res is None:
            return []
        chunk, total_size = res
        if total_size < stream.offset:
            stream.offset = 0
            res = shared_read_range(
                stream.path, offset=0, max_bytes=_MAX_LOG_READ_BYTES
            )
            if res is None:
                return []
            chunk, _ = res
        if not chunk:
            return []

        last_nl = chunk.rfind(b"\n")
        if last_nl == -1:
            if len(chunk) < _MAX_PARTIAL_LINE_BYTES:
                # Wait for trailing newline flush so partial lines are never split
                return []
            consumed = chunk
            base_offset = stream.offset
            stream.offset += len(chunk)
        else:
            consumed = chunk[: last_nl + 1]
            base_offset = stream.offset
            stream.offset += last_nl + 1

        events: list[TelemetryEvent] = []
        running_offset = base_offset
        for raw_line in consumed.splitlines(keepends=True):
            line_offset = running_offset
            running_offset += len(raw_line)
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if not line:
                continue
            ev = self._process_log_line(stream, line, line_offset, now)
            if ev is not None:
                events.append(ev)

        self._log(
            "TELEMETRY_READ",
            f"dir='LOG' file={stream.path.name!r} mode='tail' offset={base_offset} bytes={len(consumed)} "
            f"events={len(events)} pid={stream.pid} user_id={stream.user_id!r}",
        )
        self._maybe_log_stream_meta(stream)
        return events

    def _extract_log_metadata_only(self, stream: _LogStreamState, line: str) -> bool:
        """Update PID, User ID, Role, and active Task ID/Name from ``line``.
        Returns ``True`` if any user/role metadata field matched."""
        matched_meta = False

        if "pid:" in line:
            m_pid = _LOG_MEM_PID_RE.search(line)
            if m_pid:
                stream.pid = int(m_pid.group(1))
                if stream.user_id:
                    self._bind_pid_user(stream.pid, stream.user_id)

        if "user_id" in line or "userID" in line:
            m_uid = _LOG_USER_ID_RE.search(line)
            if m_uid:
                uid = (m_uid.group(1) or m_uid.group(2) or "").strip()
                if uid and uid != "0":
                    if uid != stream.user_id:
                        matched_meta = True
                    stream.user_id = uid
                    self._ensure_user(uid)
                    if stream.pid:
                        self._bind_pid_user(stream.pid, uid)

        if '"role"' in line and '"id"' in line:
            m_id = _LOG_WS_ID_RE.search(line)
            m_role = _LOG_WS_ROLE_RE.search(line)
            if m_id and m_role:
                uid = m_id.group(1).strip()
                role = m_role.group(1).strip().casefold()
                if uid and uid != "0":
                    stream.user_id = uid
                    um = self._ensure_user(uid)
                    if role:
                        stream.role = role
                        um.role = role
                    if stream.pid:
                        self._bind_pid_user(stream.pid, uid)
                    matched_meta = True

        if "_id:" in line or "_name:" in line:
            for m_rf in _LOG_ROLE_FIELD_RE.finditer(line):
                fld = m_rf.group("field")
                val = _clean_role_id(m_rf.group("val"))
                if not val:
                    continue
                if fld == "labeler_id":
                    stream.labeler_id = val
                    matched_meta = True
                elif fld == "checker_id":
                    stream.checker_id = val
                    matched_meta = True
                elif fld == "judger_id":
                    stream.judger_id = val
                    matched_meta = True
                elif fld == "reviewer_id":
                    stream.reviewer_id = val
                    matched_meta = True
                elif fld == "labeler_name" and stream.labeler_id and ":" not in stream.labeler_id:
                    stream.labeler_id = f"{stream.labeler_id}:{val}"
                    matched_meta = True
                elif fld == "checker_name" and stream.checker_id and ":" not in stream.checker_id:
                    stream.checker_id = f"{stream.checker_id}:{val}"
                    matched_meta = True

        if "task_name:" in line:
            m_tn = _LOG_TASK_NAME_RE.search(line)
            if m_tn and m_tn.group(1).strip():
                stream.current_task_name = m_tn.group(1).strip()

        if "task_id:" in line:
            m_tid = _LOG_TASK_ID_RE.search(line)
            if m_tid and m_tid.group(1) != "0":
                tid = m_tid.group(1)
                stream.current_task_id = tid
                if stream.in_submit_post or (
                    stream.submitting_task_name and not stream.submitting_task_id
                ):
                    stream.submitting_task_id = tid

        if "Add Buffer:" in line:
            m_ab = _LOG_ADD_BUFFER_RE.search(line)
            if m_ab and m_ab.group(1).strip():
                tname = m_ab.group(1).strip()
                if tname != stream.current_task_name:
                    stream.current_task_name = tname
                    stream.current_task_id = ""
                    stream.submitting_task_id = ""
                    stream.submitting_task_name = ""
                    stream.submitted_in_attempt = False
                    if stream.user_id and stream.user_id in self.users:
                        um_cur = self.users[stream.user_id]
                        if um_cur.active_task_name != tname:
                            um_cur.active_task_id = ""

        if "log key changed:" in line:
            m_kc = _LOG_KEY_CHANGED_RE.search(line)
            if m_kc:
                new_key = m_kc.group(1).strip()
                if new_key and new_key != stream.current_task_name:
                    stream.current_task_name = new_key
                    stream.current_task_id = ""
                    stream.submitting_task_id = ""
                    stream.submitting_task_name = ""
                    stream.submitted_in_attempt = False
                    stream.submit_error_blocked = False
                    if stream.user_id and stream.user_id in self.users:
                        um_cur = self.users[stream.user_id]
                        if um_cur.active_task_name != new_key:
                            um_cur.active_task_id = ""

        if stream.user_id:
            um = self._ensure_user(stream.user_id)
            if stream.labeler_id:
                um.labeler_id = stream.labeler_id
            if stream.checker_id:
                um.checker_id = stream.checker_id
            if stream.judger_id:
                um.judger_id = stream.judger_id
            if stream.reviewer_id:
                um.reviewer_id = stream.reviewer_id
            role, disp = self._infer_role_from_ids(
                stream.user_id,
                labeler_id=stream.labeler_id or um.labeler_id,
                checker_id=stream.checker_id or um.checker_id,
                judger_id=stream.judger_id or um.judger_id,
                reviewer_id=stream.reviewer_id or um.reviewer_id,
                explicit_role=stream.role or um.role,
            )
            if role:
                stream.role = role
                um.role = role
            if disp and not um.display_name:
                um.display_name = disp
            if stream.current_task_id:
                um.active_task_id = stream.current_task_id
            if stream.current_task_name:
                um.active_task_name = stream.current_task_name

        return matched_meta

    def _maybe_log_stream_meta(self, stream: _LogStreamState) -> None:
        digest = (
            str(stream.pid),
            stream.user_id,
            stream.role,
            stream.labeler_id,
            stream.checker_id,
            stream.current_task_id,
            stream.current_task_name,
        )
        if any(digest[1:]) and digest != stream.last_meta_digest:
            stream.last_meta_digest = digest
            self._log(
                "TELEMETRY_META",
                f"file={stream.path.name!r} pid={stream.pid} user_id={stream.user_id!r} "
                f"role={stream.role!r} labeler_id={stream.labeler_id!r} "
                f"checker_id={stream.checker_id!r} task_id={stream.current_task_id!r} "
                f"task_name={stream.current_task_name!r}",
            )

    def _process_log_line(
        self,
        stream: _LogStreamState,
        line: str,
        line_offset: int,
        now: float,
    ) -> TelemetryEvent | None:
        matched_meta = self._extract_log_metadata_only(stream, line)
        if matched_meta and ('"role"' in line or "user_login" in line):
            self._log(
                "TELEMETRY_LOG",
                f"file={stream.path.name!r} offset={line_offset} pid={stream.pid} "
                f"match='user_role_meta' | {line[:220]}",
            )

        # 1. Submit lifecycle start (@!! submitTask:<name> / @!! Submit task start:<name>)
        if "@!!" in line:
            m_st = _LOG_SUBMIT_TASK_RE.search(line)
            if m_st:
                tname = m_st.group(1).strip()
                is_new_attempt = (
                    "submitTask:" in line
                    or tname != stream.submitting_task_name
                    or (now - stream.last_submit_ts) > _STREAM_SUBMIT_COOLDOWN_S
                )
                if is_new_attempt:
                    stream.submitted_in_attempt = False
                    stream.submit_error_blocked = False
                    stream.submitting_task_id = (
                        stream.current_task_id
                        if tname == stream.current_task_name
                        else ""
                    )
                stream.submitting_task_name = tname
                stream.current_task_name = tname
                self._log(
                    "TELEMETRY_LOG",
                    f"file={stream.path.name!r} offset={line_offset} pid={stream.pid} "
                    f"match='submit_start' task={tname!r} | {line[:220]}",
                )
                return None

            m_tf = _LOG_TOPO_FINISH_RE.search(line)
            if m_tf:
                stream.submitting_task_name = m_tf.group(1).strip()
                return None

        if "submit_user_task" in line and _LOG_SUBMIT_POST_ENTER_RE.search(line):
            if (now - stream.last_submit_ts) > _STREAM_SUBMIT_COOLDOWN_S:
                stream.submitted_in_attempt = False
            stream.submit_error_blocked = False
            stream.in_submit_post = True
            if not stream.submitting_task_name:
                stream.submitting_task_name = stream.current_task_name
            if not stream.submitting_task_id:
                stream.submitting_task_id = stream.current_task_id
            return None

        # 2. Linter / Topology Error checks in LOG
        if "Has error:" in line:
            m_le = _LOG_LINTER_ERR_RE.search(line)
            if m_le:
                err_cnt = int(m_le.group(1))
                if err_cnt > 0:
                    stream.submit_error_blocked = True
                    stream.submitted_in_attempt = False
                    self._log(
                        "TELEMETRY_LOG",
                        f"file={stream.path.name!r} offset={line_offset} pid={stream.pid} "
                        f"match='topology_lint_error' count={err_cnt} | {line[:220]}",
                    )
                    return TelemetryEvent(
                        kind="topology_error",
                        ts=now,
                        source="telemetry_log",
                        detail=f"linter_has_error:{err_cnt}",
                        event_key=f"{stream.path.name}:{line_offset}:topo_err",
                        pid=stream.pid,
                        user_id=stream.user_id,
                        role=stream.role,
                        task_id=stream.current_task_id,
                        task_name=stream.current_task_name,
                    )
                was_blocked = stream.submit_error_blocked
                stream.submit_error_blocked = False
                if was_blocked:
                    return TelemetryEvent(
                        kind="topology_cleared",
                        ts=now,
                        source="telemetry_log",
                        detail="linter_has_error:0",
                        event_key=f"{stream.path.name}:{line_offset}:topo_clear",
                        pid=stream.pid,
                        user_id=stream.user_id,
                        role=stream.role,
                        task_id=stream.current_task_id,
                        task_name=stream.current_task_name,
                    )
                return None

        if "Boundary Lint Info Size:" in line:
            m_bl = _LOG_BOUNDARY_LINT_RE.search(line)
            if m_bl and int(m_bl.group(1)) > 0:
                cnt = int(m_bl.group(1))
                stream.submit_error_blocked = True
                stream.submitted_in_attempt = False
                self._log(
                    "TELEMETRY_LOG",
                    f"file={stream.path.name!r} offset={line_offset} pid={stream.pid} "
                    f"match='boundary_lint_error' count={cnt} | {line[:220]}",
                )
                return TelemetryEvent(
                    kind="topology_error",
                    ts=now,
                    source="telemetry_log",
                    detail=f"boundary_lint_error:{cnt}",
                    event_key=f"{stream.path.name}:{line_offset}:boundary_err",
                    pid=stream.pid,
                    user_id=stream.user_id,
                    role=stream.role,
                    task_id=stream.current_task_id,
                    task_name=stream.current_task_name,
                )

        # 3. Topology check execution
        if ("Topology Check Time:" in line or "ContextUpdateTopologyCheck" in line) and _LOG_TOPO_CHECK_RE.search(line):
            if (now - stream.last_topo_check_ts) >= _TOPO_CHECK_COOLDOWN_S:
                stream.last_topo_check_ts = now
                self._log(
                    "TELEMETRY_LOG",
                    f"file={stream.path.name!r} offset={line_offset} pid={stream.pid} "
                    f"match='topology_check' | {line[:220]}",
                )
                return TelemetryEvent(
                    kind="topology_checked",
                    ts=now,
                    source="telemetry_log",
                    detail="log_topology_check",
                    event_key=f"{stream.path.name}:{line_offset}:topo_chk",
                    pid=stream.pid,
                    user_id=stream.user_id,
                    role=stream.role,
                    task_id=stream.current_task_id,
                    task_name=stream.current_task_name,
                )
            return None

        # 4. Authoritative Submission Completion / Failure lines
        if "submit_user_task" in line:
            m_post = _LOG_SUBMIT_POST_END_RE.search(line)
            if m_post:
                stream.in_submit_post = False
                curl_code = int(m_post.group(1))
                http_code = int(m_post.group(2))
                if curl_code == 0 and http_code == 200:
                    self._log(
                        "TELEMETRY_LOG",
                        f"file={stream.path.name!r} offset={line_offset} pid={stream.pid} "
                        f"match='submit_user_task_200' | {line[:220]}",
                    )
                    return self._try_emit_stream_submission(
                        stream,
                        now=now,
                        detail="log_submit_user_task_200",
                        event_key=f"{stream.path.name}:{line_offset}:submit_200",
                    )
                stream.submit_error_blocked = True
                stream.submitted_in_attempt = False
                self._log(
                    "TELEMETRY_LOG",
                    f"file={stream.path.name!r} offset={line_offset} pid={stream.pid} "
                    f"match='submit_user_task_failed' curl={curl_code} http={http_code} | {line[:220]}",
                )
                return None

        if "Submit Finish" in line and _LOG_SUBMIT_FINISH_RE.search(line):
            self._log(
                "TELEMETRY_LOG",
                f"file={stream.path.name!r} offset={line_offset} pid={stream.pid} "
                f"match='submit_finish' | {line[:220]}",
            )
            return self._try_emit_stream_submission(
                stream,
                now=now,
                detail="log_submit_finish",
                event_key=f"{stream.path.name}:{line_offset}:submit_finish",
            )

        if "submit code:" in line:
            m_sc = _LOG_SUBMIT_CODE_RE.search(line)
            if m_sc:
                code = int(m_sc.group(1))
                if code == 0:
                    self._log(
                        "TELEMETRY_LOG",
                        f"file={stream.path.name!r} offset={line_offset} pid={stream.pid} "
                        f"match='submit_code_0' | {line[:220]}",
                    )
                    return self._try_emit_stream_submission(
                        stream,
                        now=now,
                        detail="log_submit_code_0",
                        event_key=f"{stream.path.name}:{line_offset}:submit_code_0",
                    )
                stream.submit_error_blocked = True
                stream.submitted_in_attempt = False
                self._log(
                    "TELEMETRY_LOG",
                    f"file={stream.path.name!r} offset={line_offset} pid={stream.pid} "
                    f"match='submit_code_error' code={code} | {line[:220]}",
                )
                return None

        # 5. Task Download / Acquisition Finished
        if ("DownLoad Finished" in line or "fetchTaskFinish Finish" in line) and _LOG_DOWNLOAD_FINISHED_RE.search(line):
            stream.submitted_in_attempt = False
            stream.submit_error_blocked = False
            stream.submitting_task_id = ""
            stream.submitting_task_name = ""
            self._log(
                "TELEMETRY_LOG",
                f"file={stream.path.name!r} offset={line_offset} pid={stream.pid} "
                f"match='download_finished' task={stream.current_task_name!r} | {line[:220]}",
            )
            return TelemetryEvent(
                kind="task_loaded",
                ts=now,
                source="telemetry_log",
                detail=stream.current_task_name or stream.current_task_id or "log_download_finished",
                event_key=f"{stream.path.name}:{line_offset}:task_loaded",
                pid=stream.pid,
                user_id=stream.user_id,
                role=stream.role,
                task_id=stream.current_task_id,
                task_name=stream.current_task_name,
            )

        # 6. Task History counters or review status transitions in LOG
        low_line = line.casefold()
        if (
            "submitted" in low_line
            or "review" in low_line
            or "approved" in low_line
            or "accepted" in low_line
        ):
            log_hist = parse_task_history_counters(line)
            if log_hist:
                cur_log_hist = self._explicit_history_by_source.setdefault(
                    f"log:{stream.session_key}", {}
                )
                for hk, hv in log_hist.items():
                    cur_log_hist[hk] = max(cur_log_hist.get(hk, 0), hv)
            m_st = _LOG_TASK_STATUS_RE.search(line)
            if m_st:
                cls = classify_task_status(status=m_st.group(1))
                if cls:
                    tkey = stream.current_task_id or stream.current_task_name or f"log_line:{line_offset}"
                    tmap = self._task_status_by_source.setdefault(f"log:{stream.session_key}", {})
                    if _STATUS_RANK.get(cls, 0) >= _STATUS_RANK.get(tmap.get(tkey, ""), 0):
                        tmap[tkey] = cls

        return None

    def _try_emit_stream_submission(
        self,
        stream: _LogStreamState,
        *,
        now: float,
        detail: str,
        event_key: str,
    ) -> TelemetryEvent | None:
        if stream.submit_error_blocked:
            self._log(
                "DEDUP_SKIP",
                f"Blocked log submit completion ({detail}) on pid={stream.pid}: prior topology/submit error in cycle",
            )
            return None

        tid = stream.submitting_task_id or stream.current_task_id
        tname = stream.submitting_task_name or stream.current_task_name
        uid = stream.user_id

        if stream.submitted_in_attempt:
            self._log(
                "DEDUP_SKIP",
                f"Intra-log duplicate skipped ({detail}) on pid={stream.pid} task={tname or tid!r}: already counted in current submit attempt",
            )
            return None

        if not tid and not tname and (now - stream.last_submit_ts) < _STREAM_SUBMIT_COOLDOWN_S:
            self._log(
                "DEDUP_SKIP",
                f"Intra-log cooldown skip ({detail}) on pid={stream.pid}: {now - stream.last_submit_ts:.2f}s < {_STREAM_SUBMIT_COOLDOWN_S:.1f}s",
            )
            return None

        dup_reason = self._check_and_register_task_dedup(
            now=now,
            user_id=uid,
            pid=stream.pid,
            task_id=tid,
            task_name=tname,
            source="telemetry_log",
            detail=detail,
        )
        stream.submitted_in_attempt = True
        stream.last_submit_ts = now
        if dup_reason:
            self._log("DEDUP_SKIP", dup_reason)
            return None

        tkey = tid or tname or event_key
        tmap = self._task_status_by_source.setdefault(f"log:{stream.session_key}", {})
        if _STATUS_RANK.get("submitted", 0) > _STATUS_RANK.get(tmap.get(tkey, ""), 0):
            tmap[tkey] = "submitted"

        return TelemetryEvent(
            kind="map_submitted",
            ts=now,
            source="telemetry_log",
            detail=detail,
            event_key=event_key,
            pid=stream.pid,
            user_id=uid,
            role=stream.role,
            task_id=tid,
            task_name=tname,
        )

    # ------------------------------------------------------------------
    # 3. User State Snapshot Readers (C:\Ginger 2026\user\<uid>\*)
    # ------------------------------------------------------------------
    def _scan_users(
        self, user_root: Path, now: float, *, priming: bool
    ) -> list[TelemetryEvent]:
        try:
            if not user_root.is_dir():
                self._evict_stat_prefix(user_root)
                self._clear_missing_users(set())
                return []
            user_dirs = sorted(user_root.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            return []

        events: list[TelemetryEvent] = []
        live_uids: set[str] = set()
        for udir in user_dirs:
            try:
                if not udir.is_dir():
                    continue
            except OSError:
                continue
            uid = udir.name.strip()
            if not uid:
                continue
            live_uids.add(uid)
            um = self._ensure_user(uid)
            events.extend(self._scan_user_active_txt(udir, um, now, priming=priming))
            events.extend(self._scan_user_task_cache(udir, um, now, priming=priming))
            events.extend(self._scan_user_status_info(udir, um, now, priming=priming))
            self._scan_user_extra_files(udir, um)

        self._clear_missing_users(live_uids)
        return events

    def _clear_missing_users(self, live_uids: set[str]) -> None:
        for uid in [u for u in self._active_task_by_user if u not in live_uids]:
            self._active_task_by_user.pop(uid, None)
        for uid in [u for u in self._finished_cache_keys_by_user if u not in live_uids]:
            self._finished_cache_keys_by_user.pop(uid, None)
        for uid in [u for u in self._editing_cache_keys_by_user if u not in live_uids]:
            self._editing_cache_keys_by_user.pop(uid, None)
        for uid in [u for u in self._history_counts_by_user if u not in live_uids]:
            self._history_counts_by_user.pop(uid, None)
        for src_k in [k for k in self._task_status_by_source if k.startswith("user:")]:
            parts = src_k.split(":", 2)
            if len(parts) >= 2 and parts[1] not in live_uids:
                self._task_status_by_source.pop(src_k, None)
        for src_k in [k for k in self._explicit_history_by_source if k.startswith("user:")]:
            parts = src_k.split(":", 2)
            if len(parts) >= 2 and parts[1] not in live_uids:
                self._explicit_history_by_source.pop(src_k, None)

    def _scan_user_extra_files(self, udir: Path, um: UserMetadata) -> None:
        """Read any additional small Task History / status files inside ``user/<uid>/``."""
        known_names = {"active.txt", "task_cache.txt", "user_status_info.ini"}
        try:
            entries = sorted(udir.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            return
        live_keys: set[str] = set()
        scanned = 0
        for entry in entries:
            if scanned >= 16:
                break
            name_l = entry.name.casefold()
            if name_l in known_names or not name_l.endswith((".json", ".ini", ".txt")):
                continue
            try:
                if not entry.is_file():
                    continue
            except OSError:
                continue
            scanned += 1
            src_key = f"user:{um.user_id}:extra:{entry.name}"
            live_keys.add(src_key)
            sig = _safe_stat_sig(entry)
            if sig is None or sig[1] > 512 * 1024 or self._stat_cache.get(entry) == sig:
                continue
            self._stat_cache[entry] = sig
            text = shared_read_text(entry, max_bytes=256 * 1024)
            if text is None:
                continue
            hist = parse_task_history_counters(text)
            if hist:
                self._explicit_history_by_source[src_key] = hist
            else:
                self._explicit_history_by_source.pop(src_key, None)
            self._log(
                "TELEMETRY_READ",
                f"dir='user/{um.user_id}' file={entry.name!r} bytes={sig[1]} history={hist}",
            )

        prefix = f"user:{um.user_id}:extra:"
        for stale_k in [
            k
            for k in self._explicit_history_by_source
            if k.startswith(prefix) and k not in live_keys
        ]:
            self._explicit_history_by_source.pop(stale_k, None)

    def _scan_user_active_txt(
        self, udir: Path, um: UserMetadata, now: float, *, priming: bool
    ) -> list[TelemetryEvent]:
        act_path = udir / "active.txt"
        sig = _safe_stat_sig(act_path)
        if sig is None:
            self._stat_cache.pop(act_path, None)
            return []
        if self._stat_cache.get(act_path) == sig:
            return []
        self._stat_cache[act_path] = sig
        text = shared_read_text(act_path, max_bytes=4096)
        if text is None:
            return []

        tokens = text.strip().split()
        active_tid = ""
        if len(tokens) >= 2 and tokens[0] != "0" and tokens[1] != "0":
            active_tid = tokens[1]
        elif len(tokens) == 1 and tokens[0] not in ("0", ""):
            active_tid = tokens[0]
        self._log(
            "TELEMETRY_READ",
            f"dir='user/{um.user_id}' file='active.txt' bytes={sig[1]} active_task_id={active_tid!r}",
        )

        prev_tid = self._active_task_by_user.get(um.user_id, "")
        self._active_task_by_user[um.user_id] = active_tid
        if active_tid:
            um.active_task_id = active_tid

        if priming or not active_tid or active_tid == prev_tid:
            return []

        self._log(
            "TELEMETRY_META",
            f"active.txt transition user_id={um.user_id!r} prev_task_id={prev_tid!r} -> active_task_id={active_tid!r}",
        )
        return [
            TelemetryEvent(
                kind="task_loaded",
                ts=now,
                source="telemetry_state",
                detail=f"active_txt:{active_tid}",
                event_key=f"user:{um.user_id}:active:{active_tid}:{sig[0]}",
                pid=self.pid_for_user(um.user_id),
                user_id=um.user_id,
                role=um.role,
                task_id=active_tid,
                task_name=um.active_task_name,
            )
        ]

    def _scan_user_task_cache(
        self, udir: Path, um: UserMetadata, now: float, *, priming: bool
    ) -> list[TelemetryEvent]:
        cache_path = udir / "task_cache.txt"
        sig = _safe_stat_sig(cache_path)
        if sig is None:
            self._stat_cache.pop(cache_path, None)
            self._task_status_by_source.pop(f"user:{um.user_id}:cache", None)
            self._explicit_history_by_source.pop(f"user:{um.user_id}:cache", None)
            return []
        if self._stat_cache.get(cache_path) == sig:
            return []
        self._stat_cache[cache_path] = sig
        text = shared_read_text(cache_path, max_bytes=_MAX_STATE_READ_BYTES)
        if text is None:
            return []

        entries = parse_task_cache_text(text)
        cache_statuses: dict[str, str] = {}
        for e in entries:
            cls = classify_task_status(
                section=e.section,
                status=e.status,
                submitted=e.submitted,
                under_review=e.under_review,
                approved=e.approved,
            )
            if cls:
                ck = e.task_id or e.name
                if ck and _STATUS_RANK.get(cls, 0) >= _STATUS_RANK.get(cache_statuses.get(ck, ""), 0):
                    cache_statuses[ck] = cls
        self._task_status_by_source[f"user:{um.user_id}:cache"] = cache_statuses
        cache_exp = parse_task_history_counters(text)
        if cache_exp:
            self._explicit_history_by_source[f"user:{um.user_id}:cache"] = cache_exp
        else:
            self._explicit_history_by_source.pop(f"user:{um.user_id}:cache", None)
        self._log(
            "TELEMETRY_READ",
            f"dir='user/{um.user_id}' file='task_cache.txt' bytes={sig[1]} entries={len(entries)} "
            f"statuses={dict(Counter(cache_statuses.values()))} explicit_history={cache_exp}",
        )
        first_snapshot = um.user_id not in self._finished_cache_keys_by_user
        known_fin = self._finished_cache_keys_by_user.setdefault(um.user_id, set())
        known_edit = self._editing_cache_keys_by_user.setdefault(um.user_id, set())
        events: list[TelemetryEvent] = []

        # Bulk resync guard: a cache reload (login / list refresh) that adds
        # several FINISHED tasks at once is a baseline, not N submissions.
        new_finished = {
            f"{e.task_id}|{e.name}"
            for e in entries
            if (e.section == "FINISHED" or e.submitted)
            and f"{e.task_id}|{e.name}" not in known_fin
        }
        resync = len(new_finished) > 1 or (first_snapshot and len(new_finished) > 0 and len(entries) > 1)
        if resync and not priming:
            self._log(
                "DEDUP_SKIP",
                f"task_cache.txt resync for user_id={um.user_id!r}: {len(new_finished)} FINISHED entries baselined (not counted)",
            )
        suppress_finished = priming or resync

        for entry in entries:
            if entry.labeler_id:
                um.labeler_id = entry.labeler_id
            if entry.checker_id:
                um.checker_id = entry.checker_id
            if entry.judger_id:
                um.judger_id = entry.judger_id
            if entry.reviewer_id:
                um.reviewer_id = entry.reviewer_id
            if entry.project_id:
                um.project_id = entry.project_id
            role, disp = self._infer_role_from_ids(
                um.user_id,
                labeler_id=entry.labeler_id,
                checker_id=entry.checker_id,
                judger_id=entry.judger_id,
                reviewer_id=entry.reviewer_id,
                explicit_role=um.role,
            )
            if not role and entry.task_type:
                tt = entry.task_type.upper()
                if "CHECK" in tt:
                    role = "checker"
                elif "JUDGE" in tt:
                    role = "judger"
                elif "REVIEW" in tt:
                    role = "reviewer"
                elif "LABEL" in tt and _extract_id_prefix(entry.labeler_id) == um.user_id:
                    role = "labeler"
            if role and not um.role:
                um.role = role
            if disp and not um.display_name:
                um.display_name = disp

            tkey = f"{entry.task_id}|{entry.name}"
            is_finished = entry.section == "FINISHED" or entry.submitted
            if is_finished:
                if tkey not in known_fin:
                    known_fin.add(tkey)
                    if not suppress_finished:
                        dup = self._check_and_register_task_dedup(
                            now=now,
                            user_id=um.user_id,
                            pid=self.pid_for_user(um.user_id),
                            task_id=entry.task_id,
                            task_name=entry.name,
                            source="telemetry_state",
                            detail="task_cache_finished",
                        )
                        if dup:
                            self._log("DEDUP_SKIP", dup)
                        else:
                            events.append(
                                TelemetryEvent(
                                    kind="map_submitted",
                                    ts=now,
                                    source="telemetry_state",
                                    detail="task_cache_finished",
                                    event_key=f"user:{um.user_id}:cache_fin:{tkey}",
                                    pid=self.pid_for_user(um.user_id),
                                    user_id=um.user_id,
                                    role=um.role,
                                    task_id=entry.task_id,
                                    task_name=entry.name,
                                )
                            )
            elif entry.section in ("EDITING", "REVIEWING", "REVISION"):
                if entry.task_id:
                    um.active_task_id = entry.task_id
                if entry.name:
                    um.active_task_name = entry.name
                if tkey not in known_edit:
                    known_edit.add(tkey)
                    if not priming:
                        events.append(
                            TelemetryEvent(
                                kind="task_loaded",
                                ts=now,
                                source="telemetry_state",
                                detail=entry.name or entry.task_id or "task_cache_editing",
                                event_key=f"user:{um.user_id}:cache_edit:{tkey}",
                                pid=self.pid_for_user(um.user_id),
                                user_id=um.user_id,
                                role=um.role,
                                task_id=entry.task_id,
                                task_name=entry.name,
                            )
                        )

        return events

    def _scan_user_status_info(
        self, udir: Path, um: UserMetadata, now: float, *, priming: bool
    ) -> list[TelemetryEvent]:
        status_path = udir / "user_status_info.ini"
        sig = _safe_stat_sig(status_path)
        if sig is None:
            self._stat_cache.pop(status_path, None)
            self._task_status_by_source.pop(f"user:{um.user_id}:status", None)
            self._explicit_history_by_source.pop(f"user:{um.user_id}:status", None)
            return []
        if self._stat_cache.get(status_path) == sig:
            return []
        self._stat_cache[status_path] = sig
        text = shared_read_text(status_path, max_bytes=_MAX_STATE_READ_BYTES)
        if text is None:
            return []

        history_names, history_statuses, explicit_counts = parse_user_status_task_history_details(text)
        self._task_status_by_source[f"user:{um.user_id}:status"] = history_statuses
        if explicit_counts:
            self._explicit_history_by_source[f"user:{um.user_id}:status"] = explicit_counts
        else:
            self._explicit_history_by_source.pop(f"user:{um.user_id}:status", None)
        self._log(
            "TELEMETRY_READ",
            f"dir='user/{um.user_id}' file='user_status_info.ini' bytes={sig[1]} "
            f"history_names={len(history_names)} statuses={dict(Counter(history_statuses.values()))} "
            f"explicit_history={explicit_counts}",
        )
        new_counts = Counter(history_names)
        prev_counts = self._history_counts_by_user.get(um.user_id)
        self._history_counts_by_user[um.user_id] = new_counts

        if priming:
            return []

        prev = prev_counts if prev_counts is not None else Counter()
        total_added = sum(
            max(0, cnt - prev.get(name, 0)) for name, cnt in new_counts.items()
        )
        if total_added > 1 or (prev_counts is None and sum(new_counts.values()) > 1):
            self._log(
                "DEDUP_SKIP",
                f"user_status_info.ini resync for user_id={um.user_id!r}: {total_added} task_history entries baselined (not counted)",
            )
            return []
        events: list[TelemetryEvent] = []
        for tname, cnt in new_counts.items():
            added = cnt - prev.get(tname, 0)
            for idx in range(max(0, added)):
                dup = self._check_and_register_task_dedup(
                    now=now,
                    user_id=um.user_id,
                    pid=self.pid_for_user(um.user_id),
                    task_id="",
                    task_name=tname,
                    source="telemetry_state",
                    detail="user_status_task_history",
                )
                if dup:
                    self._log("DEDUP_SKIP", dup)
                else:
                    self._log(
                        "TELEMETRY_META",
                        f"user_status_info.ini new task_history entry user_id={um.user_id!r} task_name={tname!r}",
                    )
                    events.append(
                        TelemetryEvent(
                            kind="map_submitted",
                            ts=now,
                            source="telemetry_state",
                            detail="user_status_task_history",
                            event_key=f"user:{um.user_id}:history:{tname}:{cnt - idx}",
                            pid=self.pid_for_user(um.user_id),
                            user_id=um.user_id,
                            role=um.role,
                            task_id="",
                            task_name=tname,
                        )
                    )
        return events

    # ------------------------------------------------------------------
    # 4. Intra-Telemetry Submission Deduplication
    # ------------------------------------------------------------------
    def _prune_old_task_keys(self, now: float) -> None:
        cutoff = now - _TASK_KEY_DEDUP_WINDOW_S
        for k in [k for k, ts in self._completed_task_keys.items() if ts < cutoff]:
            self._completed_task_keys.pop(k, None)

    def _check_and_register_task_dedup(
        self,
        *,
        now: float,
        user_id: str,
        pid: int,
        task_id: str,
        task_name: str,
        source: str,
        detail: str,
    ) -> str:
        """Return a non-empty skip reason if this submission already fired via
        another ``C:\\Ginger 2026`` log or state file; otherwise register its
        keys and return ``""``."""
        self._prune_old_task_keys(now)

        candidate_keys: list[str] = []
        if task_id:
            candidate_keys.append(f"tid:{task_id}")
            if user_id:
                candidate_keys.append(f"user_tid:{user_id}:{task_id}")
        if task_name:
            candidate_keys.append(f"tname:{task_name}")
            if user_id:
                candidate_keys.append(f"user_tname:{user_id}:{task_name}")

        for ck in candidate_keys:
            prev_ts = self._completed_task_keys.get(ck)
            if prev_ts is not None and (now - prev_ts) <= _TASK_KEY_DEDUP_WINDOW_S:
                return (
                    f"Telemetry duplicate skipped ({source}:{detail}) "
                    f"key={ck!r} ({now - prev_ts:.2f}s after prior completion)"
                )

        # Also handle unnamed log completion followed immediately by named user_status_info update
        if user_id and source == "telemetry_state":
            prev_u_ts = self._last_user_submit_ts.get(user_id)
            if prev_u_ts is not None and (now - prev_u_ts) <= _STREAM_SUBMIT_COOLDOWN_S:
                # Register the newly discovered task keys so any subsequent state file also skips
                for ck in candidate_keys:
                    self._completed_task_keys[ck] = prev_u_ts
                return (
                    f"Telemetry state duplicate skipped ({detail}) for user_id={user_id!r} "
                    f"task={task_name or task_id!r} ({now - prev_u_ts:.2f}s after log completion)"
                )

        for ck in candidate_keys:
            self._completed_task_keys[ck] = now
        if user_id:
            self._last_user_submit_ts[user_id] = now
        return ""
