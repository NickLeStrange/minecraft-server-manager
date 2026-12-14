# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Play time (playtime.py and the scheduler): when play time is, starting and stopping the server
on time with warnings and a countdown, kicking players, and who may start the server outside it."""
import os
import sys
import unittest
from datetime import datetime

os.environ.setdefault("MCSM_USER_SERVICE", "1")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import playtime as PT  # noqa: E402
import schedule as S  # noqa: E402
from core import State  # noqa: E402

SCHOOL = {"id": "a", "days": [0, 1, 2, 3, 4], "from": "16:00", "to": "19:00"}
WEEKEND = {"id": "b", "days": [5, 6], "from": "09:00", "to": "20:00"}


def at(day, hhmm):
    """Local time on a day of December 2026 (the 14th is a Monday)."""
    h, m = map(int, hhmm.split(":"))
    return datetime(2026, 12, day, h, m).timestamp()


def settings(*slots, **kw):
    p = dict(PT.default(), enabled=True, slots=[dict(s) for s in slots])
    p.update(kw)
    return p


class Times(unittest.TestCase):
    def test_open_and_next(self):
        p = settings(SCHOOL, WEEKEND)
        self.assertEqual(PT.state(p, at(14, "17:00")), (True, at(14, "16:00"), at(14, "19:00")))
        self.assertEqual(PT.state(p, at(14, "19:00")), (False, at(15, "16:00"), at(15, "19:00")))
        self.assertEqual(PT.state(p, at(18, "20:00"))[1], at(19, "09:00"), "Friday night: Saturday morning")
        self.assertEqual(PT.state(p, at(20, "21:00"))[1], at(21, "16:00"), "Sunday night: Monday")

    def test_past_midnight_and_joined(self):
        late = {"id": "c", "days": [4], "from": "20:00", "to": "01:00"}
        p = settings(late)
        self.assertEqual(PT.state(p, at(19, "00:30")), (True, at(18, "20:00"), at(19, "01:00")))
        to_midnight = {"id": "d", "days": [0], "from": "19:00", "to": "00:00"}
        p = settings(SCHOOL, to_midnight)
        self.assertEqual(PT.state(p, at(14, "18:00")), (True, at(14, "16:00"), at(15, "00:00")),
                         "play times that touch are one")

    def test_nothing_this_week(self):
        self.assertEqual(PT.state(settings(), at(14, "12:00")), (False, None, None))

    def test_words(self):
        self.assertEqual(PT.describe_slot(SCHOOL), "Mon–Fri 16:00–19:00")
        self.assertEqual(PT.describe_slot({"days": [0, 2], "from": "20:00", "to": "01:00"}),
                         "Mon, Wed 20:00–01:00 (next day)")
        self.assertEqual(PT.describe_slot({"days": list(range(7)), "from": "09:00", "to": "00:00"}),
                         "Every day 09:00–midnight")
        now = at(14, "12:00")
        self.assertEqual(PT.say_when(at(14, "16:00"), now), "at 16:00")
        self.assertEqual(PT.say_when(at(15, "16:00"), now), "tomorrow at 16:00")
        self.assertEqual(PT.say_when(at(19, "09:00"), now), "on Saturday at 09:00")
        self.assertEqual(PT.kick_reason(settings(SCHOOL), at(14, "20:00")),
                         "Play time is over. You can play again tomorrow at 16:00.")


class Checking(unittest.TestCase):
    def test_clean(self):
        p = PT.clean({"enabled": True, "slots": [{"days": [4, 0, 0], "from": "4:30", "to": "24:00"}],
                      "allowed": ["Mum", "mum", "Dad Two"], "warn": [1, 15, 5, 5]})
        self.assertEqual(p["slots"][0]["days"], [0, 4])
        self.assertEqual((p["slots"][0]["from"], p["slots"][0]["to"]), ("04:30", "00:00"))
        self.assertEqual(p["allowed"], ["Mum", "Dad Two"])
        self.assertEqual(p["warn"], [15, 5, 1])
        self.assertTrue(p["slots"][0]["id"])

    def test_refused(self):
        bad = [{"enabled": True, "slots": []}, {"mode": "sleep"},
               {"slots": [{"days": [], "from": "16:00", "to": "19:00"}]},
               {"slots": [{"days": [0], "from": "16:00", "to": "16:00"}]},
               {"slots": [{"days": [7], "from": "16:00", "to": "19:00"}]},
               {"slots": [{"days": [0], "from": "25:00", "to": "19:00"}]},
               {"allowed": ['bad"name']}, {"warn": [0]}, {"enabled": "yes"}, "nope"]
        for v in bad:
            with self.subTest(v=v), self.assertRaises(PT.PlayTimeError):
                PT.clean(v)

    def test_kick_commands(self):
        self.assertEqual(PT.kick_command("java", "Alex", "Play time is over."), "kick Alex Play time is over.")
        self.assertIsNone(PT.kick_command("java", "bad name", "x"))
        self.assertEqual(PT.kick_command("bedrock", 'Steve "Two"', "Bye\nnow"), 'kick "Steve Two" Bye now')


class FakeServer:
    """Just enough of a ServerController for the scheduler."""

    def __init__(self, edition="java", running=True, players=()):
        self.cfg = {"id": "s1", "name": "Test", "type": edition}
        self.state = State.RUNNING if running else State.STOPPED
        self.proc = object() if running else None
        self.players = list(players)
        self.started_at = 1.0 if running else None
        self.sent, self.lines = [], []

    def send(self, cmd, echo=True):
        self.sent.append(cmd)
        return True

    def log(self, text, tag=None):
        self.lines.append(text)

    info = log


class Ticking(unittest.TestCase):
    def setUp(self):
        self.started, self.stopped = [], []
        self.sch = S.Scheduler(S.default_templates, lambda: None, lambda c: None,
                               play_start=lambda c: self.started.append(c),
                               play_stop=lambda c, backup: self.stopped.append(backup))

    def server(self, mode="stop", **kw):
        c = FakeServer(**kw)
        S.plan(c.cfg)["playtime"].update(settings(SCHOOL, mode=mode))
        return c

    def warnings(self, c):
        return [x for x in c.sent if "Play time ends in" in x]

    def test_starts_once_when_play_time_begins(self):
        c = self.server(running=False)
        self.sch._tick_playtime(c, at(14, "15:59"))
        self.assertEqual(self.started, [])
        self.sch._tick_playtime(c, at(14, "16:00"))
        self.assertEqual(self.started, [c])
        self.sch._tick_playtime(c, at(14, "16:30"))
        self.assertEqual(len(self.started), 1, "stopped by hand: not started again until the next play time")
        self.sch._tick_playtime(c, at(15, "16:00"))
        self.assertEqual(len(self.started), 2)

    def test_warns_counts_down_and_stops(self):
        c = self.server(players=["Alex"])
        for t in ("18:00", "18:45", "18:50", "18:55", "18:59"):
            self.sch._tick_playtime(c, at(14, t))
        self.assertEqual(len(self.warnings(c)), 3, "15, 5 and 1 minutes before")
        self.assertIn('"15 minutes"', self.warnings(c)[0])
        for s in range(10, 0, -1):
            self.sch._tick_playtime(c, at(14, "19:00") - s + 0.1)
        self.assertEqual(len([x for x in c.sent if "{seconds}" not in x and "…" in x]), 10, "a 10-second countdown")
        self.assertEqual(self.stopped, [])
        self.sch._tick_playtime(c, at(14, "19:00"))
        self.assertEqual(self.stopped, [True], "stopped, and backed up")

    def test_running_outside_play_time_gets_the_warning_time(self):
        c = self.server(players=["Alex"])
        self.sch._tick_playtime(c, at(14, "21:00"))
        self.assertEqual(self.sch._st(c).play_target, at(14, "21:15"))
        self.assertEqual(len(self.warnings(c)), 1, "warned straight away")

    def test_started_by_hand_runs_to_the_next_end(self):
        c = self.server()
        self.assertTrue(self.sch.play_closed(c, at(14, "21:00")))
        self.sch.started_by_hand(c, at(14, "21:00"))
        self.sch._tick_playtime(c, at(14, "21:00"))
        self.assertEqual(self.sch._st(c).play_target, at(15, "19:00"))
        self.assertEqual(self.stopped, [])

    def test_kick_mode(self):
        c = self.server(mode="kick", players=["Alex", "Mum"])
        S.plan(c.cfg)["playtime"]["allowed"] = ["mum"]
        self.sch._tick_playtime(c, at(14, "18:59"))
        self.assertEqual([x for x in c.sent if x.startswith("kick")], [])
        self.sch._tick_playtime(c, at(14, "19:00"))
        self.assertEqual([x for x in c.sent if x.startswith("kick")],
                         ["kick Alex Play time is over. You can play again tomorrow at 16:00."])
        self.sch._tick_playtime(c, at(14, "19:00") + 1)
        self.assertEqual(len([x for x in c.sent if x.startswith("kick")]), 1, "not kicked again at once")
        self.assertEqual(self.stopped, [], "the server keeps running")

    def test_restart_at_the_end_of_play_time_is_skipped(self):
        c = self.server()
        r = S.plan(c.cfg)["restart"]
        r.update(enabled=True, mode="daily", times=["19:00"])
        self.sch._tick_playtime(c, at(14, "17:00"))
        self.sch._tick_restart(c, at(14, "17:00"))
        self.assertIsNone(self.sch._st(c).target)
        self.assertTrue(any("is skipped" in x for x in c.lines))

    def test_info(self):
        c = self.server()
        self.sch._tick_playtime(c, at(14, "18:50"))
        info = self.sch.play_info(c, at(14, "18:50"))
        self.assertTrue(info["on"] and info["open"])
        self.assertEqual(info["ends"], at(14, "19:00"))
        self.assertAlmostEqual(info["left"], 600)


class Actions(unittest.TestCase):
    """Who may start a server outside play time, and who may change play time."""

    def setUp(self):
        import actions
        self.A = actions
        host = actions.Host.__new__(actions.Host)
        host.save = lambda: None
        host.scheduler = S.Scheduler(S.default_templates, host.save, lambda c: None)
        self.host = host
        self.c = FakeServer(running=False)
        self.c.started = 0

        def start(restarting=False):
            self.c.started += 1
            return True
        self.c.start = start
        S.plan(self.c.cfg)["playtime"].update(settings({"id": "x", "days": [], "from": "16:00", "to": "19:00"}))

    def run_action(self, name, params, session):
        ctx = type("Ctx", (), {"session": session})()
        return self.A.ACTIONS[name].fn(self.host, self.c, params, ctx)

    def test_start_outside_play_time(self):
        portal = self.A.Session("kid", {"power", "view"})
        with self.assertRaises(self.A.ActionError):
            self.run_action("server.start", {}, portal)
        with self.assertRaises(self.A.ActionError, msg="a restart would start it too"):
            self.run_action("server.restart", {}, portal)
        self.assertEqual(self.c.started, 0)
        self.assertTrue(self.run_action("server.start", {}, self.A.owner_session()))
        self.assertEqual(self.c.started, 1)

    def test_own_permission(self):
        perm = self.A.ACTIONS["schedule.set"].perm
        self.assertEqual(perm({"part": "playtime"}), "playtime")
        self.assertEqual(perm({"part": "restart"}), "schedule")
        self.assertIn("playtime", self.A.PERMS)

    def test_templates_offered_once(self):
        ids = {t["id"] for t in S.default_templates()}
        self.assertLessEqual({"playtime-warning", "playtime-countdown"}, ids)


if __name__ == "__main__":
    unittest.main()
