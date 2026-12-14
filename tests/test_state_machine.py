import unittest
from datetime import datetime

from ginger_tracker.state_machine import Bucket, TimerState, TimerStateMachine

T0 = datetime(2026, 12, 7, 9, 0, 0).timestamp()


def sm_started(focused=True, timeout=180.0):
    sm = TimerStateMachine(idle_timeout_s=timeout)
    sm.start(T0, focused)
    return sm


class StateTransitionTests(unittest.TestCase):
    def test_start_focused_is_idle_and_unfocused_otherwise(self):
        self.assertIs(sm_started(True).state, TimerState.IDLE)
        self.assertIs(sm_started(False).state, TimerState.UNFOCUSED)

    def test_first_action_starts_active_strictly_at_interaction_time(self):
        sm = sm_started()  # timeout=180.0
        # Sitting focused for 10 s before first interaction never credits Active time
        self.assertTrue(sm.activity(T0 + 10))
        self.assertIs(sm.state, TimerState.ACTIVE)
        self.assertAlmostEqual(sm.totals[Bucket.IDLE], 0)
        self.assertAlmostEqual(sm.totals[Bucket.ACTIVE], 0)
        self.assertAlmostEqual(sm.totals[Bucket.UNFOCUSED], 10)
        # Subsequent work after interaction DOES credit Active time
        self.assertTrue(sm.activity(T0 + 25))
        self.assertAlmostEqual(sm.totals[Bucket.ACTIVE], 15)

        sm_late = sm_started(timeout=180.0)
        self.assertTrue(sm_late.activity(T0 + 200))
        self.assertIs(sm_late.state, TimerState.ACTIVE)
        self.assertAlmostEqual(sm_late.totals[Bucket.IDLE], 200)
        self.assertAlmostEqual(sm_late.totals[Bucket.ACTIVE], 0)

    def test_gaps_below_timeout_are_active(self):
        sm = sm_started()
        sm.activity(T0)
        sm.activity(T0 + 60)
        sm.activity(T0 + 170)
        sm.stop(T0 + 200)  # 30 s after last action, still within timeout
        self.assertAlmostEqual(sm.totals[Bucket.ACTIVE], 200)
        self.assertAlmostEqual(sm.totals[Bucket.IDLE], 0)

    def test_idle_timeout_credits_gap_retroactively_as_idle(self):
        sm = sm_started()
        sm.activity(T0)
        sm.activity(T0 + 30)
        sm.tick(T0 + 30 + 179)
        self.assertIs(sm.state, TimerState.ACTIVE)
        sm.tick(T0 + 30 + 180)
        self.assertIs(sm.state, TimerState.IDLE)
        self.assertAlmostEqual(sm.totals[Bucket.ACTIVE], 30)
        self.assertAlmostEqual(sm.totals[Bucket.IDLE], 180)
        sm.tick(T0 + 300)
        self.assertAlmostEqual(sm.totals[Bucket.IDLE], 270)

    def test_late_activity_after_timeout_without_tick(self):
        sm = TimerStateMachine(idle_timeout_s=180, max_tick_gap_s=10_000)
        sm.start(T0, True)
        sm.activity(T0)
        sm.activity(T0 + 500)  # no tick in between
        self.assertIs(sm.state, TimerState.ACTIVE)
        self.assertAlmostEqual(sm.totals[Bucket.ACTIVE], 0)
        self.assertAlmostEqual(sm.totals[Bucket.IDLE], 500)

    def test_configurable_timeout(self):
        sm = sm_started(timeout=60)
        sm.activity(T0)
        sm.tick(T0 + 60)
        self.assertIs(sm.state, TimerState.IDLE)

    def test_focus_loss_and_regain(self):
        sm = sm_started()
        sm.activity(T0)
        sm.set_focus(False, T0 + 20)
        self.assertIs(sm.state, TimerState.UNFOCUSED)
        self.assertAlmostEqual(sm.totals[Bucket.ACTIVE], 20)
        self.assertFalse(sm.activity(T0 + 30))  # input while unfocused never counts
        sm.set_focus(True, T0 + 80)
        self.assertIs(sm.state, TimerState.IDLE)
        self.assertAlmostEqual(sm.totals[Bucket.UNFOCUSED], 60)
        sm.activity(T0 + 90)  # 10 s waiting after refocus is NOT credited as Active
        sm.stop(T0 + 100)     # 10 s of genuine work after interaction IS Active
        self.assertAlmostEqual(sm.totals[Bucket.IDLE], 0)
        self.assertAlmostEqual(sm.totals[Bucket.ACTIVE], 30)
        self.assertAlmostEqual(sm.totals[Bucket.UNFOCUSED], 70)

    def test_sub_threshold_focus_without_action_never_pollutes_idle(self):
        sm = sm_started(True, timeout=180.0)
        sm.tick(T0 + 39)
        # Live provisional totals at 39 s (< 180 s) must show 0 Active and 0 Idle
        live = sm.live_totals(T0 + 39)
        self.assertAlmostEqual(live[Bucket.ACTIVE], 0.0)
        self.assertAlmostEqual(live[Bucket.IDLE], 0.0)
        sm.set_focus(False, T0 + 39)
        self.assertAlmostEqual(sm.totals[Bucket.ACTIVE], 0.0)
        self.assertAlmostEqual(sm.totals[Bucket.IDLE], 0.0)
        self.assertAlmostEqual(sm.totals[Bucket.UNFOCUSED], 39.0)

    def test_manual_pause_overrides_everything(self):
        sm = sm_started()
        sm.activity(T0)
        sm.pause(T0 + 50)
        self.assertIs(sm.state, TimerState.PAUSED)
        self.assertFalse(sm.activity(T0 + 60))
        sm.set_focus(False, T0 + 70)  # focus change while paused stays paused
        self.assertIs(sm.state, TimerState.PAUSED)
        sm.resume(T0 + 150)
        self.assertIs(sm.state, TimerState.UNFOCUSED)
        sm.stop(T0 + 160)
        self.assertAlmostEqual(sm.totals[Bucket.ACTIVE], 50)
        self.assertAlmostEqual(sm.totals[Bucket.PAUSED], 100)
        self.assertAlmostEqual(sm.totals[Bucket.UNFOCUSED], 10)

    def test_buckets_sum_to_wall_time(self):
        sm = sm_started()
        t = T0
        for step in (5, 100, 200, 3, 250, 50):
            t += step
            sm.activity(t)
            sm.tick(t + 1)
        sm.set_focus(False, t + 10)
        sm.pause(t + 20)
        sm.resume(t + 40)
        sm.stop(t + 45)
        self.assertAlmostEqual(sum(sm.totals.values()), (t + 45) - T0)

    def test_stopped_credits_nothing(self):
        sm = TimerStateMachine()
        self.assertFalse(sm.activity(T0))
        sm.tick(T0 + 100)
        self.assertEqual(sum(sm.totals.values()), 0)

    def test_sleep_gap_not_credited(self):
        sm = TimerStateMachine(idle_timeout_s=180, max_tick_gap_s=300)
        sm.start(T0, False)
        sm.tick(T0 + 10)
        sm.tick(T0 + 10 + 3600)  # laptop slept for an hour
        self.assertAlmostEqual(sm.totals[Bucket.UNFOCUSED], 10)

    def test_backwards_clock_credits_nothing_negative(self):
        sm = sm_started(False)
        sm.tick(T0 + 100)
        sm.tick(T0 + 50)
        sm.tick(T0 + 60)
        self.assertAlmostEqual(sm.totals[Bucket.UNFOCUSED], 110)

    def test_midnight_split(self):
        start = datetime(2026, 12, 7, 23, 59, 0).timestamp()
        sm = TimerStateMachine()
        sm.start(start, False)
        sm.tick(start + 120)
        days = {}
        for c in sm.drain_credits():
            days[c.day] = days.get(c.day, 0) + c.seconds
        self.assertAlmostEqual(days["2026-12-07"], 60)
        self.assertAlmostEqual(days["2026-12-08"], 60)

    def test_provisional_matches_settled(self):
        sm = sm_started()
        sm.activity(T0)
        sm.activity(T0 + 40)
        live = sm.live_totals(T0 + 100)
        self.assertAlmostEqual(live[Bucket.ACTIVE], 100)
        live = sm.live_totals(T0 + 40 + 200)  # past the timeout
        self.assertAlmostEqual(live[Bucket.ACTIVE], 40)
        self.assertAlmostEqual(live[Bucket.IDLE], 200)
        sm.stop(T0 + 240)
        self.assertEqual(sm.totals, live)

    def test_drain_and_requeue(self):
        sm = sm_started(False)
        sm.tick(T0 + 10)
        credits = sm.drain_credits()
        self.assertEqual(sm.drain_credits(), [])
        sm.requeue(credits)
        self.assertEqual(sum(c.seconds for c in sm.drain_credits()), 10)

    def test_snapshot_roundtrip_and_recovery(self):
        sm = sm_started()
        sm.activity(T0 + 5)
        sm.activity(T0 + 20)
        sm.drain_credits()
        snap = sm.snapshot()
        rec = TimerStateMachine.from_snapshot(snap)
        self.assertIs(rec.state, TimerState.ACTIVE)
        rec.stop(T0 + 50)  # last heartbeat 30 s after last action
        self.assertAlmostEqual(sum(c.seconds for c in rec.drain_credits()
                                   if c.bucket is Bucket.ACTIVE), 30)


if __name__ == "__main__":
    unittest.main()
