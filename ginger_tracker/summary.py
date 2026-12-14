"""Clean plain-text shift summary formatter for one-click clipboard copy."""

from __future__ import annotations

from .ginger_telemetry import TaskHistoryMetrics
from .metrics import DailyMetrics
from .timeutil import fmt_duration, fmt_hms


def _fmt_hours_num(hours: float) -> str:
    txt = f"{hours:.2f}".rstrip("0").rstrip(".")
    return txt or "0"


def format_shift_summary(
    m: DailyMetrics, *, task_history: TaskHistoryMetrics | None = None
) -> str:
    """Return a clean, paste-ready plain-text shift summary for ``m``."""
    pace = "--" if m.maps_per_active_hour is None else f"{m.maps_per_active_hour:.2f} maps/hr"
    avg_cycle = "--" if m.avg_cycle_s is None else fmt_duration(m.avg_cycle_s)
    topo = (
        "--"
        if m.topology_rate is None
        else f"{m.topology_rate * 100:.0f}% ({m.topology_checked}/{m.hotkey_submissions})"
    )
    rework_part = (
        f"  |  Rework/Returned: {m.rework}  |  Accepted: {m.accepted_maps}"
        if m.rework
        else ""
    )
    if m.has_work_target:
        rem_part = (
            f"{fmt_hms(m.remaining_s)} remaining"
            if m.remaining_s > 0
            else "target reached"
        )
        work_part = (
            f"{fmt_hms(m.active_s)} / {fmt_hms(m.target_s)} "
            f"({m.work_progress_pct:.1f}%  |  {rem_part})"
        )
    else:
        work_part = f"{fmt_hms(m.active_s)} ({_fmt_hours_num(m.active_hours)} hrs)"

    lines = [
        f"Ginger 2025 Shift Summary ({m.day})",
        f"Active Work    : {work_part}",
        f"Maps Submitted : {m.net_maps}{rework_part}",
        f"Pace & Cycle   : {pace}  |  Avg Time/Map: {avg_cycle}",
        f"Topology Check : {topo}",
        (
            f"Other Buckets  : Idle {fmt_hms(m.idle_s)}  |  "
            f"Paused {fmt_hms(m.paused_s)}  |  "
            f"Unfocused {fmt_hms(m.unfocused_s)}"
        ),
    ]
    if task_history is not None and (
        task_history.submitted or task_history.under_review or task_history.approved
    ):
        lines.append(
            f"Task History   : Submitted {task_history.submitted}  |  "
            f"Under Review {task_history.under_review}  |  "
            f"Approved {task_history.approved}"
        )
    return "\n".join(lines)
