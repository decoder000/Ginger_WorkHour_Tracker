"""Tests for the read-only C:\\Ginger 2026 telemetry reader, the hardened
"Submitting" state machine, and shared telemetry <-> UI deduplication.

All Ginger telemetry trees are mocked inside temporary directories, so these
tests never touch a real C:\\Ginger 2026 installation.
"""

import shutil
import tempfile
import unittest
from pathlib import Path

from ginger_tracker.app import TAB_PREFERENCES, TAB_SESSION, TrackerApp
from ginger_tracker.config import DEFAULT_GINGER_DIR, Settings
from ginger_tracker.detection import (
    VK_RETURN,
    VK_SPACE,
    ActionKind,
    DetectionDebugLogger,
    SubmissionDeduplicator,
    SubmissionRecord,
    ThreeLayerDetectionPipeline,
)
from ginger_tracker.ginger_telemetry import (
    GingerTelemetryReader,
    TaskHistoryMetrics,
    classify_task_status,
    parse_task_cache_text,
    parse_task_history_counters,
    parse_user_status_task_history,
)
from ginger_tracker.input_rules import EventKind
from ginger_tracker.ocr_reader import TransitionOcrReader
from ginger_tracker.uia_reader import UIA_TEXT, UiaNode, UiaWindowReader
from ginger_tracker.win32_enum import Win32MultiWindowEnumerator
from ginger_tracker.win32_input import RawChildControl, RawWindowRecord
from ginger_tracker.worker import apply_detection_actions

from .helpers import DAY, TrackerEnv
from .test_three_layer_detection import (
    GINGER_EXE,
    MockOcrBackend,
    MockUiaBackend,
    MockWin32Backend,
)

PID = 4242
UID = "10015711"
SESSION = "20261209-130025.{}.{{10505832-cc5b-4d4e-b495-c8ac473636bf}}"


def glog(msg: str, src: str = "GGTaskCreator.cpp:4026", pid: int = PID) -> str:
    return f"E1209 13:05:12.345678 {pid} {src}] {msg}\n"


def submission_lines(task: str, task_id: str, pid: int = PID) -> list[str]:
    """Realistic ginger-2025.exe submit sequence (trimmed live trace)."""
    return [
        glog(f"@!! submitTask:{task}", "GGTaskCoordinator.cpp:1251", pid),
        glog(f"@!! topo check finish:{task}", "GGTaskCoordinator.cpp:1260", pid),
        glog("Has error:0", "linter_check.cpp:953", pid),
        glog(f"@!! Submit task start:{task}", "GGTaskCreator.cpp:3772", pid),
        glog("enter post():server_url: https://api.example/submit_user_task", "aws_curl.cpp:90", pid),
        glog(f'params: user_id: "{UID}"', "aws_curl.cpp:95", pid),
        glog(f"task_id: {task_id}", "aws_curl.cpp:96", pid),
        glog(
            "curl[7] end post() server_url: https://api.example/submit_user_task; curl_code: 0; http_code: 200",
            "aws_curl.cpp:140",
            pid,
        ),
        glog("Submit Finish", "GGTaskCreator.cpp:4026", pid),
        glog("submit code: 0", "GGTaskCreator.cpp:4169", pid),
        glog("submitTaskFinish: 111", "GGTaskCreator.cpp:4175", pid),
    ]


class GingerTree:
    """Mock C:\\Ginger 2026 directory tree inside a temp dir."""

    def __init__(self, pid: int = PID) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="ginger2026_"))
        (self.root / "LOG").mkdir()
        (self.root / "user_conf").mkdir()
        (self.root / "config").mkdir()
        self.user_dir = self.root / "user" / UID
        self.user_dir.mkdir(parents=True)
        (self.root / ".gingerprop").write_text(
            "<ginger><property><categories>"
            "<category><title>Building</title></category>"
            "<category><title>Water</title></category>"
            "</categories></property></ginger>",
            encoding="utf-8",
        )
        (self.root / "config" / "config.ini").write_text(
            'party: "phi"\nproject_info {\n  current_project {\n    project_name: "LC"\n    project_id: 10558\n  }\n}\n',
            encoding="utf-8",
        )
        self.pid = pid
        stamp = SESSION.format(pid)
        self.info_log = self.root / "LOG" / f"Info.{stamp}.log"
        self.warn_log = self.root / "LOG" / f"Warning.{stamp}.log"
        header = [
            glog(f"@@@Mem:49.9023; pid:{pid}", "main.cpp:10", pid),
            glog(f'params: user_id: "{UID}"', "aws_curl.cpp:95", pid),
            glog(
                f'QJsonObject({{"id":"{UID}","message":"I\'m connected","role":"checker"}})',
                "ws.cpp:55",
                pid,
            ),
            glog('labeler_id: "10015711"', "task.cpp:12", pid),
            glog('labeler_name: "ARC_Ridowan Ahmed"', "task.cpp:13", pid),
            glog("######Add Buffer:landcover-1", "GGTaskView.cpp:80", pid),
        ]
        self.write_log("".join(header))
        self.write_status([])
        (self.user_dir / "active.txt").write_text("1 111\n", encoding="utf-8")

    def write_log(self, text: str, *, siblings: bool = True) -> None:
        with self.info_log.open("a", encoding="utf-8", newline="") as fh:
            fh.write(text)
        if siblings:
            # glog duplicates E-level lines into Warning.*.log; must not triple count
            with self.warn_log.open("a", encoding="utf-8", newline="") as fh:
                fh.write(text)

    def write_status(self, names: list[str]) -> None:
        parts = []
        if names:
            parts.append("task_history {\n")
            parts.extend(f'  task_names: "{n}"\n' for n in names)
            parts.append("}\n")
        parts.append("cmt_template_info {\n  name: \"tpl\"\n}\n")
        (self.user_dir / "user_status_info.ini").write_text("".join(parts), encoding="utf-8")

    def write_task_cache(self, editing: list[tuple[str, str]], finished: list[tuple[str, str]]) -> None:
        def block(section: str, items: list[tuple[str, str]]) -> str:
            out = [f"{section} {{\n"]
            for name, tid in items:
                out.append(
                    "  concrete_task {\n"
                    f'    name: "{name}"\n'
                    f"    id: {tid}\n"
                    "    type: LABEL_TASK\n"
                    f'    labeler_id: "{UID}:ARC_Ridowan Ahmed"\n'
                    '    checker_id: "0:0"\n'
                    "    local_params {\n"
                    f"      submitted: {'true' if section == 'FINISHED' else 'false'}\n"
                    "    }\n"
                    "  }\n"
                )
            out.append("}\n")
            return "".join(out)

        text = block("EDITING", editing) + block("FINISHED", finished)
        (self.user_dir / "task_cache.txt").write_text(text, encoding="utf-8")

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


def _kinds(events, kind: str) -> list:
    return [e for e in events if e.kind == kind]


# ----------------------------------------------------------------------
# (a) C:\Ginger 2026\LOG tailing and state file parsing
# ----------------------------------------------------------------------
class GingerTelemetryReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tree = GingerTree()
        self.reader = GingerTelemetryReader(self.tree.root)
        self.now = 1000.0
        self.assertEqual(self.reader.poll(self.now), [])  # lazy priming poll
        self.assertTrue(self.reader.primed)

    def tearDown(self) -> None:
        self.tree.cleanup()

    def test_priming_reads_metadata_but_not_history(self) -> None:
        uid, role, _tid, tname = self.reader.metadata_for_pid(PID)
        self.assertEqual(uid, UID)
        self.assertEqual(role, "checker")
        self.assertEqual(tname, "landcover-1")
        self.assertEqual(self.reader.pid_for_user(UID), PID)
        self.assertEqual(self.reader.categories, ("Building", "Water"))
        self.assertEqual(self.reader.software_config.get("project_id"), "10558")
        self.assertEqual(self.reader.users[UID].display_name, "ARC_Ridowan Ahmed")

    def test_log_submission_counts_once_across_polls_and_glog_siblings(self) -> None:
        self.tree.write_log("".join(submission_lines("landcover-1", "111")))
        events = self.reader.poll(self.now + 1)
        subs = _kinds(events, "map_submitted")
        self.assertEqual(len(subs), 1)
        ev = subs[0]
        self.assertEqual((ev.pid, ev.user_id, ev.role), (PID, UID, "checker"))
        self.assertEqual((ev.task_id, ev.task_name), ("111", "landcover-1"))
        self.assertEqual(ev.source, "telemetry_log")
        # Repeated polls with no new bytes never re-emit
        for i in range(3):
            self.assertEqual(_kinds(self.reader.poll(self.now + 2 + i), "map_submitted"), [])

    def test_partial_line_waits_for_newline_then_counts_next_task(self) -> None:
        self.tree.write_log("".join(submission_lines("landcover-1", "111")))
        self.assertEqual(len(_kinds(self.reader.poll(self.now + 1), "map_submitted")), 1)

        self.tree.write_log(
            glog("log key changed:landcover-1; new key:landcover-2", "GGTaskRemoteAliveOpHelper.cpp:151")
            + glog("@!! submitTask:landcover-2", "GGTaskCoordinator.cpp:1251")
            + glog("task_id: 222", "aws_curl.cpp:96")
            + "E1209 13:09:00.000000 4242 GGTaskCreator.cpp:4169] submit code: 0",
            siblings=False,
        )
        self.assertEqual(_kinds(self.reader.poll(self.now + 30), "map_submitted"), [])
        self.tree.write_log("\n", siblings=False)
        subs = _kinds(self.reader.poll(self.now + 31), "map_submitted")
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0].task_name, "landcover-2")

    def test_state_files_count_once_and_dedup_against_each_other(self) -> None:
        self.tree.write_status(["landcover-1"])
        events = self.reader.poll(self.now + 1)
        subs = _kinds(events, "map_submitted")
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0].source, "telemetry_state")
        self.assertEqual(subs[0].task_name, "landcover-1")
        self.assertEqual(self.reader.poll(self.now + 2), [])

        # task_cache.txt moving the same task to FINISHED is the same submission
        self.tree.write_task_cache([("landcover-2", "222")], [("landcover-1", "111")])
        events = self.reader.poll(self.now + 3)
        self.assertEqual(_kinds(events, "map_submitted"), [])
        loaded = _kinds(events, "task_loaded")
        self.assertTrue(any(e.task_name == "landcover-2" for e in loaded))

    def test_log_then_state_history_is_a_single_submission(self) -> None:
        self.tree.write_log("".join(submission_lines("landcover-1", "111")))
        self.tree.write_status(["landcover-1"])
        subs = _kinds(self.reader.poll(self.now + 1), "map_submitted")
        self.assertEqual(len(subs), 1)

    def test_active_txt_transition_emits_task_loaded(self) -> None:
        (self.tree.user_dir / "active.txt").write_text("1 333444\n", encoding="utf-8")
        loaded = _kinds(self.reader.poll(self.now + 1), "task_loaded")
        self.assertEqual([e.task_id for e in loaded], ["333444"])

    def test_bulk_history_resync_is_not_counted(self) -> None:
        self.tree.write_status(["a", "b", "c"])
        self.assertEqual(_kinds(self.reader.poll(self.now + 1), "map_submitted"), [])

    def test_submit_failures_and_lint_errors_block_completion(self) -> None:
        self.tree.write_log(
            glog("@!! submitTask:landcover-1", "GGTaskCoordinator.cpp:1251")
            + glog(
                "curl[7] end post() server_url: https://api.example/submit_user_task; curl_code: 0; http_code: 500",
                "aws_curl.cpp:140",
            )
            + glog("Submit Finish")
            + glog("submit code: -1", "GGTaskCreator.cpp:4169")
        )
        self.assertEqual(_kinds(self.reader.poll(self.now + 1), "map_submitted"), [])

        self.tree.write_log(
            glog("@!! submitTask:landcover-1", "GGTaskCoordinator.cpp:1251")
            + glog("Has error:2", "linter_check.cpp:953")
            + glog("Submit Finish")
        )
        events = self.reader.poll(self.now + 10)
        self.assertEqual(_kinds(events, "map_submitted"), [])
        self.assertEqual(len(_kinds(events, "topology_error")), 1)

    def test_new_log_file_after_start_is_tailed_from_zero(self) -> None:
        other = self.tree.root / "LOG" / f"Info.{SESSION.format(5151)}.log"
        other.write_text(
            glog("@@@Mem:10.0; pid:5151", "main.cpp:10", 5151)
            + "".join(submission_lines("landcover-9", "999", pid=5151)),
            encoding="utf-8",
        )
        subs = _kinds(self.reader.poll(self.now + 1), "map_submitted")
        self.assertEqual([(e.pid, e.task_name) for e in subs], [(5151, "landcover-9")])


class GingerTelemetryFallbackTests(unittest.TestCase):
    def test_missing_or_disabled_directory_is_silent(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="nogin_"))
        try:
            for root in (tmp / "Ginger 2026", None):
                reader = GingerTelemetryReader(root)
                self.assertEqual(reader.poll(1.0), [])
                self.assertEqual(reader.poll(2.0), [])
                self.assertEqual(reader.metadata_for_pid(PID), ("", "", "", ""))
                reader.reset()
                reader.log_metadata_summary()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_parsers_tolerate_empty_and_real_shapes(self) -> None:
        self.assertEqual(parse_task_cache_text(""), [])
        self.assertEqual(parse_user_status_task_history(""), [])
        self.assertEqual(
            parse_user_status_task_history('task_history {\n  task_names: "x.0.0"\n}\ncmt_template_info {\n}\n'),
            ["x.0.0"],
        )


# ----------------------------------------------------------------------
# Pipeline fixtures
# ----------------------------------------------------------------------
class _PipelineCase(unittest.TestCase):
    with_telemetry = False

    def setUp(self) -> None:
        self.env = TrackerEnv()
        self.t = self.env.tracker
        self.clock = self.env.clock
        self.win32 = MockWin32Backend()
        self.uia = MockUiaBackend()
        self.ocr = MockOcrBackend()
        self.dbg = DetectionDebugLogger(log_path=self.env.paths.detection_debug_log, enabled=True)
        self.tree = GingerTree() if self.with_telemetry else None
        telemetry = GingerTelemetryReader(self.tree.root) if self.tree is not None else None
        self.pipeline = ThreeLayerDetectionPipeline(
            win32_enum=Win32MultiWindowEnumerator(backend=self.win32),
            uia_reader=UiaWindowReader(backend=self.uia),
            ocr_reader=TransitionOcrReader(backend=self.ocr, min_interval_s=0.0),
            debug_logger=self.dbg,
            telemetry=telemetry,
            telemetry_poll_s=0.0,
        )
        self.t.start(focused=True, window_key="hwnd:a01", window_label="W1")
        # Bare static title + no UIA task cues: has_active_task starts False
        self.win32.set_window(RawWindowRecord(0xA01, PID, "Ginger 2025", GINGER_EXE, rect=(0, 0, 1000, 700)))
        self.win32.fg_hwnd = 0xA01

    def tearDown(self) -> None:
        self.pipeline.close()
        self.env.cleanup()
        if self.tree is not None:
            self.tree.cleanup()

    def step(self, advance: float = 0.2) -> list:
        self.clock.advance(advance)
        _desk, actions = self.pipeline.step(now=self.clock())
        apply_detection_actions(self.t, actions)
        return actions

    def maps(self) -> int:
        return self.t.day_metrics(DAY).net_maps

    def show_submitting_popup(self, hwnd: int = 0xA91, owner: int = 0xA01, pid: int = PID) -> None:
        self.win32.set_window(
            RawWindowRecord(
                hwnd=hwnd,
                pid=pid,
                title="Submitting",
                exe_path=GINGER_EXE,
                owner_hwnd=owner,
                class_name="QProgressDialog",
                rect=(400, 300, 700, 400),
                is_popup=True,
                is_dialog_frame=True,
                child_controls=(RawChildControl(hwnd + 1, "Static", "Submitting...", (420, 320, 680, 380)),),
            )
        )

    def debug_text(self) -> str:
        p = self.env.paths.detection_debug_log
        return p.read_text(encoding="utf-8") if p.exists() else ""


# ----------------------------------------------------------------------
# (b) "Submitting" detection with has_active_task starting False
# ----------------------------------------------------------------------
class SubmittingDetectionTests(_PipelineCase):
    def test_win32_submitting_popup_counts_once_per_cycle_without_ctrl_a(self) -> None:
        self.step()
        st = self.pipeline.state_for(0xA01)
        self.assertFalse(st.has_active_task)

        self.show_submitting_popup()
        actions = self.step()
        self.assertEqual([a.kind for a in actions].count(ActionKind.MAP_SUBMITTED), 1)
        self.assertEqual(self.maps(), 1)
        # Dialog visible across many poll ticks -> still exactly 1
        for _ in range(6):
            self.step(0.1)
        self.assertEqual(self.maps(), 1)

        # Dialog clears -> lock released; next real cycle counts again
        self.win32.remove_window(0xA91)
        self.step()
        self.assertFalse(st.submitting_active)
        self.assertEqual(self.maps(), 1)
        self.clock.advance(60.0)
        self.show_submitting_popup()
        self.step()
        self.step()
        self.assertEqual(self.maps(), 2)

        log = self.debug_text()
        self.assertIn("[SUBMITTING_HIT]", log)
        self.assertIn("win32_popup", log)
        self.assertIn("[MAP_INCREMENT]", log)

    def test_uia_submitting_text_counts_even_without_active_task(self) -> None:
        self.step()
        self.uia.nodes_by_hwnd[0xA01] = [UiaNode(UIA_TEXT, name="Submitting task to server...")]
        self.step()
        self.step()
        self.assertEqual(self.maps(), 1)
        self.uia.nodes_by_hwnd[0xA01] = []
        self.step()
        self.assertEqual(self.maps(), 1)

    def test_ocr_submitting_after_ctrl_a_and_space_with_no_task_detected(self) -> None:
        self.uia.fail_hwnds.add(0xA01)
        self.step()
        st = self.pipeline.state_for(0xA01)
        self.assertFalse(st.has_active_task)
        self.assertEqual(len(self.ocr.calls), 0)  # zero OCR in steady state

        self.assertTrue(self.pipeline.on_ctrl_a(0xA01, self.clock()))
        self.ocr.text_by_hwnd[0xA01] = "Do you want to submit this map?\nYes   No"
        self.step()
        self.assertTrue(st.confirmation_visible)
        self.assertEqual(self.maps(), 0)

        self.pipeline.on_confirm_input(0xA01, self.clock(), vk=VK_SPACE, kind=EventKind.KEY_DOWN)
        self.ocr.text_by_hwnd[0xA01] = "Submitting..."
        self.step()
        self.assertEqual(self.maps(), 1)
        self.step()
        self.ocr.text_by_hwnd[0xA01] = "No task loaded"
        self.step()
        self.step()
        self.assertEqual(self.maps(), 1)

    def test_ocr_submitting_after_mouse_click_confirm(self) -> None:
        self.uia.fail_hwnds.add(0xA01)
        self.step()
        self.pipeline.on_ctrl_a(0xA01, self.clock())
        self.ocr.text_by_hwnd[0xA01] = "Are you sure you want to submit?\nYes   No"
        self.step()
        self.pipeline.on_confirm_input(
            0xA01, self.clock(), kind=EventKind.BUTTON_UP, button="left", pt=(480, 380)
        )
        self.ocr.text_by_hwnd[0xA01] = "Submitting..."
        self.step()
        self.step()
        self.assertEqual(self.maps(), 1)

    def test_ctrl_a_and_enter_on_empty_workspace_never_counts(self) -> None:
        self.uia.nodes_by_hwnd[0xA01] = [UiaNode(UIA_TEXT, name="No task loaded")]
        self.step()
        self.pipeline.on_ctrl_a(0xA01, self.clock())
        self.pipeline.on_confirm_input(0xA01, self.clock(), vk=VK_SPACE, kind=EventKind.KEY_DOWN)
        for _ in range(5):
            self.step()
        self.assertEqual(self.maps(), 0)

    def test_blank_custom_popup_gets_targeted_ocr_without_hotkey(self) -> None:
        self.uia.fail_hwnds.add(0xA01)
        self.step()
        self.win32.set_window(
            RawWindowRecord(0xA95, PID, "", GINGER_EXE, owner_hwnd=0xA01, class_name="QWidget",
                            rect=(400, 300, 700, 400), is_popup=True, is_dialog_frame=True)
        )
        self.uia.fail_hwnds.add(0xA95)
        self.ocr.text_by_hwnd[0xA95] = "Submitting..."
        self.step()
        self.step()
        self.assertEqual(self.maps(), 1)
        self.assertGreaterEqual(len(self.ocr.calls), 1)


# ----------------------------------------------------------------------
# (c) Shared deduplication between C:\Ginger 2026 telemetry and UI
# ----------------------------------------------------------------------
class SharedDedupTests(_PipelineCase):
    with_telemetry = True

    def test_ui_first_then_log_completion_counts_once(self) -> None:
        self.step()  # primes telemetry
        self.show_submitting_popup()
        self.step()
        self.assertEqual(self.maps(), 1)

        self.tree.write_log("".join(submission_lines("landcover-1", "111")))
        self.step(4.0)
        self.win32.remove_window(0xA91)
        self.step()
        self.tree.write_status(["landcover-1"])
        self.step(1.0)
        self.assertEqual(self.maps(), 1)

        log = self.debug_text()
        for tag in ("[TELEMETRY_LOG]", "[TELEMETRY_META]", "[SUBMITTING_HIT]", "[DEDUP_SKIP]", "[MAP_INCREMENT]"):
            self.assertIn(tag, log)
        self.assertIn("role='checker'", log)

    def test_log_first_then_ui_submitting_counts_once(self) -> None:
        self.step()
        self.tree.write_log("".join(submission_lines("landcover-1", "111")))
        actions = self.step()
        self.assertEqual([a.source for a in actions if a.kind is ActionKind.MAP_SUBMITTED], ["telemetry"])
        self.assertEqual(self.maps(), 1)

        self.show_submitting_popup()
        self.step(2.0)
        self.step()
        self.win32.remove_window(0xA91)
        self.step()
        self.assertEqual(self.maps(), 1)

    def test_two_separate_submissions_both_count(self) -> None:
        self.step()
        self.show_submitting_popup()
        self.step()
        self.tree.write_log("".join(submission_lines("landcover-1", "111")))
        self.step(3.0)
        self.win32.remove_window(0xA91)
        self.step()
        self.assertEqual(self.maps(), 1)

        # Next map (new task loaded), well inside the 30 s dedup window by time,
        # but a different task id -> must count.
        self.tree.write_log(glog("log key changed:landcover-1; new key:landcover-2", "GGTaskRemoteAliveOpHelper.cpp:151"))
        self.step(5.0)
        self.show_submitting_popup()
        self.step()
        self.tree.write_log("".join(submission_lines("landcover-2", "222")))
        self.step(3.0)
        self.assertEqual(self.maps(), 2)

    def test_telemetry_without_matching_window_still_counts(self) -> None:
        self.win32.remove_window(0xA01)
        self.step()
        self.tree.write_log("".join(submission_lines("landcover-1", "111")))
        self.step()
        self.assertEqual(self.maps(), 1)


class DeduplicatorUnitTests(unittest.TestCase):
    def test_cross_source_pairing_and_task_mismatch(self) -> None:
        d = SubmissionDeduplicator(window_s=30.0)
        self.assertIsNone(d.check_and_register(SubmissionRecord(0.0, "hwnd:1", 7, "", "", "ui")))
        self.assertIsNotNone(d.check_and_register(SubmissionRecord(4.0, "hwnd:1", 7, "111", "t1", "telemetry")))
        # Consumed: a later telemetry event for another task counts
        self.assertIsNone(d.check_and_register(SubmissionRecord(5.0, "hwnd:1", 7, "222", "t2", "telemetry")))
        self.assertIsNone(d.check_and_register(SubmissionRecord(6.0, "hwnd:1", 7, "333", "t3", "ui")))
        # Outside the window nothing pairs
        self.assertIsNone(d.check_and_register(SubmissionRecord(100.0, "hwnd:1", 7, "", "", "ui")))


# ----------------------------------------------------------------------
# (d) Topology errors block increments; missing C:\Ginger 2026 is harmless
# ----------------------------------------------------------------------
class TopologyAndFallbackTests(_PipelineCase):
    with_telemetry = True

    def test_topology_error_dialog_blocks_count(self) -> None:
        self.step()
        self.pipeline.on_ctrl_a(0xA01, self.clock())
        self.win32.set_window(
            RawWindowRecord(
                0xA71, PID, "Topology Error", GINGER_EXE, owner_hwnd=0xA01, class_name="#32770",
                is_popup=True, is_dialog_frame=True,
                child_controls=(RawChildControl(0xA72, "Static", "Polygon overlap detected - submitting blocked", (0, 0, 10, 10)),),
            )
        )
        actions = self.step()
        self.assertTrue(any(a.kind is ActionKind.TOPOLOGY_ERROR for a in actions))
        self.step()
        self.assertEqual(self.maps(), 0)

    def test_log_lint_error_blocks_ui_submitting(self) -> None:
        self.step()
        self.tree.write_log(
            glog("@!! submitTask:landcover-1", "GGTaskCoordinator.cpp:1251")
            + glog("Has error:1", "linter_check.cpp:953")
        )
        self.step()
        self.show_submitting_popup()
        self.step(0.5)
        self.assertEqual(self.maps(), 0)
        self.assertIn("telemetry topology/lint error", self.debug_text())

    def test_pipeline_with_missing_ginger_dir_runs_cleanly(self) -> None:
        missing = Path(tempfile.gettempdir()) / "definitely_missing_ginger_2026_dir"
        self.pipeline.telemetry = GingerTelemetryReader(missing, debug_logger=self.dbg)
        for _ in range(3):
            self.step()
        self.show_submitting_popup()
        self.step()
        self.assertEqual(self.maps(), 1)

    def test_log_lint_error_clears_on_zero_errors_and_allows_resubmit(self) -> None:
        self.step()
        self.tree.write_log(
            glog("@!! submitTask:landcover-1", "GGTaskCoordinator.cpp:1251")
            + glog("Has error:2", "linter_check.cpp:953")
        )
        self.step()
        self.show_submitting_popup()
        self.step(0.4)
        self.assertEqual(self.maps(), 0)
        self.win32.remove_window(0xA91)
        self.step(0.2)

        # User fixes topology error -> linter logs Has error:0 -> next submit succeeds!
        self.tree.write_log(glog("Has error:0", "linter_check.cpp:953"))
        self.step(0.2)
        self.show_submitting_popup()
        self.step(0.2)
        self.assertEqual(self.maps(), 1)
        self.assertIn("[TOPOLOGY_CLEARED]", self.debug_text())


# ----------------------------------------------------------------------
# (e) user_conf / user / LOG scanning, empty/cleared folders & Task History
# ----------------------------------------------------------------------
class FolderScanningAndTaskHistoryTests(unittest.TestCase):
    def test_empty_and_freshly_cleared_folders_handled_gracefully(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="ginger_empty_"))
        log_file = root / "_debug.log"
        dbg = DetectionDebugLogger(log_path=log_file, enabled=True)
        try:
            (root / "user_conf").mkdir()
            (root / "user").mkdir()
            (root / "LOG").mkdir()
            reader = GingerTelemetryReader(root, debug_logger=dbg)
            self.assertEqual(reader.poll(100.0), [])
            self.assertEqual(reader.task_history, TaskHistoryMetrics(0, 0, 0, "", 0.0))

            # Populate user_conf, user, and LOG after starting empty
            (root / "user_conf" / "profile.json").write_text(
                '{"user_id": "2001", "checker_id": "2001:CheckerA", "submitted": 6, "under_review": 2, "approved": 4}',
                encoding="utf-8",
            )
            udir = root / "user" / "2001"
            udir.mkdir(parents=True)
            (udir / "task_cache.txt").write_text(
                'FINISHED {\n  concrete_task {\n    id: 101\n    name: "tile-1"\n    submitted: true\n  }\n}\n'
                'REVIEWING {\n  concrete_task {\n    id: 102\n    name: "tile-2"\n    status: "UNDER_REVIEW"\n  }\n}\n'
                'APPROVED {\n  concrete_task {\n    id: 103\n    name: "tile-3"\n    approved: true\n  }\n}\n',
                encoding="utf-8",
            )
            log_path = root / "LOG" / f"Info.{SESSION.format(6001)}.log"
            log_path.write_text(
                glog("@@@Mem:20.0; pid:6001", "main.cpp:10", 6001)
                + "".join(submission_lines("tile-4", "104", pid=6001)),
                encoding="utf-8",
            )
            events = reader.poll(101.0)
            self.assertEqual(len(_kinds(events, "map_submitted")), 1)
            self.assertEqual(reader.task_history.submitted, 6)
            self.assertEqual(reader.task_history.under_review, 2)
            self.assertEqual(reader.task_history.approved, 4)

            dbg_text = log_file.read_text(encoding="utf-8")
            self.assertIn("[TELEMETRY_READ]", dbg_text)
            self.assertIn("dir='user_conf'", dbg_text)
            self.assertIn("dir='user/2001'", dbg_text)
            self.assertIn("dir='LOG'", dbg_text)
            self.assertIn("[TELEMETRY_HISTORY]", dbg_text)

            # Clear all three folders completely while running -> degrades cleanly to (0, 0, 0)
            for sub in ("user_conf", "user", "LOG"):
                shutil.rmtree(root / sub)
                (root / sub).mkdir()
            self.assertEqual(reader.poll(102.0), [])
            self.assertEqual(
                (reader.task_history.submitted, reader.task_history.under_review, reader.task_history.approved),
                (0, 0, 0),
            )

            # New submission written after clearing folders still counts cleanly
            new_log = root / "LOG" / f"Info.{SESSION.format(6002)}.log"
            new_log.write_text(
                glog("@@@Mem:22.0; pid:6002", "main.cpp:10", 6002)
                + "".join(submission_lines("tile-5", "105", pid=6002)),
                encoding="utf-8",
            )
            events2 = reader.poll(103.0)
            self.assertEqual([e.task_name for e in _kinds(events2, "map_submitted")], ["tile-5"])
            self.assertEqual(reader.task_history.submitted, 1)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_task_history_parsers_and_sqlite_ui_persistence(self) -> None:
        self.assertEqual(classify_task_status(section="APPROVED"), "approved")
        self.assertEqual(classify_task_status(status="Under Review"), "under_review")
        self.assertEqual(classify_task_status(submitted=True), "submitted")
        self.assertEqual(
            parse_task_history_counters(
                'Submitted: 9\nUnder Review: 3\nApproved: 6\n'
            ),
            {"submitted": 9, "under_review": 3, "approved": 6},
        )

        env = TrackerEnv()
        try:
            env.tracker.start(focused=False)
            self.assertEqual(Settings().ginger_dir, DEFAULT_GINGER_DIR)
            env.tracker.update_task_history(
                TaskHistoryMetrics(submitted=7, under_review=2, approved=5, source="user", updated_at=100.0),
                day=DAY,
            )
            loaded = env.storage.load_task_history(DAY)
            self.assertEqual((loaded.submitted, loaded.under_review, loaded.approved), (7, 2, 5))

            app = TrackerApp(env.tracker, env.paths, use_hooks=False)
            try:
                app._toggle_details(animate=False)
                self.assertEqual(app.active_tab, TAB_SESSION)
                app.refresh(schedule=False)
                self.assertEqual(app.d_vars["hist_submitted"].get(), "7")
                self.assertEqual(app.d_vars["hist_under_review"].get(), "2")
                self.assertEqual(app.d_vars["hist_approved"].get(), "5")

                # Preferences saves custom Ginger Folder cleanly
                app._switch_tab(TAB_PREFERENCES, animate=False)
                app.ginger_dir_var.set(r"D:\Custom Ginger 2026")
                app._save_preferences()
                self.assertEqual(env.storage.load_settings().ginger_dir, r"D:\Custom Ginger 2026")
            finally:
                app.on_close()
        finally:
            env.cleanup()


class CtrlTToCtrlASubmissionTests(_PipelineCase):
    def test_ctrl_t_then_ctrl_a_confirm_counts_once_on_bare_title_window(self) -> None:
        self.step()
        st = self.pipeline.state_for(0xA01)
        self.assertFalse(st.has_active_task)

        # Ctrl+T (clean topology check) -> Ctrl+A -> Confirmation dialog -> Enter
        apply_detection_actions(self.t, self.pipeline.on_ctrl_t(0xA01, self.clock()))
        self.assertTrue(self.pipeline.on_ctrl_a(0xA01, self.clock()))
        self.win32.set_window(
            RawWindowRecord(
                0xA98, PID, "Confirm Submission", GINGER_EXE, owner_hwnd=0xA01,
                class_name="#32770", is_popup=True, is_dialog_frame=True,
                child_controls=(RawChildControl(0xA99, "Button", "Yes", (450, 350, 520, 380)),),
            )
        )
        self.step(0.2)
        self.assertTrue(st.confirmation_visible)
        self.assertEqual(self.maps(), 0)

        # User confirms with Enter; dialog closes and "Submitting" flashes too fast to catch
        self.pipeline.on_confirm_input(0xA01, self.clock(), vk=VK_RETURN, kind=EventKind.KEY_DOWN)
        self.win32.remove_window(0xA98)
        self.step(0.2)
        self.step(0.8)  # past CONFIRM_DISMISS_GRACE_S
        self.assertEqual(self.maps(), 1)
        # Subsequent polls do not double-count
        self.step(0.5)
        self.step(0.5)
        self.assertEqual(self.maps(), 1)

    def test_ctrl_t_then_ctrl_a_blocked_by_topology_error_then_succeeds(self) -> None:
        self.step()
        apply_detection_actions(self.t, self.pipeline.on_ctrl_t(0xA01, self.clock()))
        self.pipeline.on_ctrl_a(0xA01, self.clock())
        self.win32.set_window(
            RawWindowRecord(
                0xA75, PID, "Topology Error", GINGER_EXE, owner_hwnd=0xA01,
                class_name="#32770", is_popup=True, is_dialog_frame=True,
                child_controls=(RawChildControl(0xA76, "Static", "Unclosed polygon found", (0, 0, 10, 10)),),
            )
        )
        self.step(0.2)
        self.assertEqual(self.maps(), 0)

        # Dismiss topology error, re-run Ctrl+T -> Ctrl+A -> Submitting -> +1 once
        self.win32.remove_window(0xA75)
        self.step(0.2)
        apply_detection_actions(self.t, self.pipeline.on_ctrl_t(0xA01, self.clock()))
        self.pipeline.on_ctrl_a(0xA01, self.clock())
        self.show_submitting_popup()
        self.step(0.2)
        self.step(0.2)
        self.assertEqual(self.maps(), 1)


class BackgroundPendingSubmissionQueueTests(_PipelineCase):
    with_telemetry = True

    def test_ctrl_a_then_switch_window_finishes_verifying_and_applies_4s_cooldown(self) -> None:
        self.step()
        # Trigger Ctrl+A while Ginger 2025 is in the foreground
        self.assertTrue(self.pipeline.on_ctrl_a(0xA01, self.clock()))
        self.assertIn(0xA01, self.pipeline.pending_submissions)
        entry = self.pipeline.pending_submissions[0xA01]
        self.assertFalse(entry.counted)

        # Immediately switch to a different foreground window (e.g. Chrome)
        self.win32.set_window(
            RawWindowRecord(0x9999, 9999, "Chrome", r"C:\Program Files\Chrome\chrome.exe", rect=(0, 0, 1200, 800))
        )
        self.win32.fg_hwnd = 0x9999

        # Ginger finishes submitting in the background while Chrome is foreground
        self.show_submitting_popup()
        self.step(0.5)
        self.assertEqual(self.maps(), 1)
        # Immediately removed from pending_submissions once verified
        self.assertNotIn(0xA01, self.pipeline.pending_submissions)

        # Switch back to Ginger within the 4-second cooldown -> must never double-count
        self.win32.remove_window(0xA91)
        self.step(0.5)
        self.win32.fg_hwnd = 0xA01
        self.show_submitting_popup()
        self.step(1.0)  # only 1.5s since increment -> blocked by 4s HWND cooldown
        self.assertEqual(self.maps(), 1)

        # After the 4-second cooldown expires, a genuine new submission counts
        self.win32.remove_window(0xA91)
        self.step(0.5)
        self.step(3.0)  # now > 4.0s past the first increment
        self.show_submitting_popup()
        self.step(0.2)
        self.assertEqual(self.maps(), 2)

    def test_submit_click_then_switch_window_verifies_via_background_log(self) -> None:
        self.step()
        # Confirmation dialog visible while Ginger is foreground
        self.win32.set_window(
            RawWindowRecord(
                0xA98, PID, "Confirm Submission", GINGER_EXE, owner_hwnd=0xA01,
                class_name="#32770", is_popup=True, is_dialog_frame=True,
                child_controls=(RawChildControl(0xA99, "Button", "Submit", (450, 350, 520, 380)),),
            )
        )
        self.step(0.2)
        # Direct Submit button click while Ginger is foreground (without Ctrl+A)
        self.pipeline.on_confirm_input(
            0xA01, self.clock(), kind=EventKind.BUTTON_UP, button="left", pt=(480, 365)
        )
        self.assertIn(0xA01, self.pipeline.pending_submissions)
        self.assertFalse(self.pipeline.pending_submissions[0xA01].counted)

        # Immediately switch away to another window
        self.win32.remove_window(0xA98)
        self.win32.set_window(
            RawWindowRecord(0x8888, 8888, "Notes", r"C:\Windows\notepad.exe", rect=(0, 0, 800, 600))
        )
        self.win32.fg_hwnd = 0x8888

        # Verification succeeds via Ginger LOG while unfocused
        self.tree.write_log("".join(submission_lines("landcover-bg", "555")))
        self.step(0.5)
        self.assertEqual(self.maps(), 1)
        self.assertNotIn(0xA01, self.pipeline.pending_submissions)

        # Switch back to Ginger 1s later with UI flicker -> cooldown prevents double-count
        self.win32.fg_hwnd = 0xA01
        self.show_submitting_popup()
        self.step(1.0)
        self.assertEqual(self.maps(), 1)

    def test_background_topology_error_still_blocks_pending_submission(self) -> None:
        self.step()
        self.pipeline.on_ctrl_a(0xA01, self.clock())
        self.assertIn(0xA01, self.pipeline.pending_submissions)

        # Switch away to another window
        self.win32.fg_hwnd = 0x9999
        # Topology error appears on the background Ginger HWND
        self.win32.set_window(
            RawWindowRecord(
                0xA75, PID, "Topology Error", GINGER_EXE, owner_hwnd=0xA01,
                class_name="#32770", is_popup=True, is_dialog_frame=True,
                child_controls=(RawChildControl(0xA76, "Static", "Unclosed polygon found", (0, 0, 10, 10)),),
            )
        )
        actions = self.step(0.3)
        self.assertIn(ActionKind.TOPOLOGY_ERROR, [a.kind for a in actions])
        self.assertEqual(self.maps(), 0)
        self.assertNotIn(0xA01, self.pipeline.pending_submissions)

    def test_unverified_pending_submission_expires_after_20_seconds_without_increment(self) -> None:
        self.step()
        self.pipeline.on_ctrl_a(0xA01, self.clock())
        self.assertIn(0xA01, self.pipeline.pending_submissions)

        # Switch away; no submission verification ever arrives
        self.win32.fg_hwnd = 0x9999
        self.step(19.5)
        self.assertIn(0xA01, self.pipeline.pending_submissions)
        self.assertEqual(self.maps(), 0)

        # Past 20 seconds -> expired without incrementing
        self.step(1.0)
        self.assertNotIn(0xA01, self.pipeline.pending_submissions)
        self.assertFalse(self.pipeline.state_for(0xA01).pending_submit_check)
        self.assertEqual(self.maps(), 0)

    def test_unlisted_background_hwnd_still_checked_by_saved_hwnd(self) -> None:
        self.step()
        self.pipeline.on_ctrl_a(0xA01, self.clock())
        self.assertIn(0xA01, self.pipeline.pending_submissions)

        # Switch away and mark Ginger window non-visible so list_visible_windows omits it,
        # while read_window(0xA01) still returns the updated title/state.
        self.win32.fg_hwnd = 0x9999
        self.win32.set_window(
            RawWindowRecord(
                0xA01, PID, "Ginger 2025 - Submitting...", GINGER_EXE,
                rect=(0, 0, 1280, 720), visible=False,
            )
        )
        self.step(0.5)
        self.assertEqual(self.maps(), 1)
        self.assertNotIn(0xA01, self.pipeline.pending_submissions)


if __name__ == "__main__":
    unittest.main()
