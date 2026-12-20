#!/usr/bin/env python3
"""Tests for pve-lan-watchdog, structured like the program itself: the local
half is driven as a state machine with a fake clock, and the reporter half is
tested as the pure function it is — (docs, members, cursor) in, notifications
out. No clock or filesystem stubbing is needed for the reporter tests, which
is the point of the design."""

import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import time

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "files", "pve-lan-watchdog")
TMP = tempfile.mkdtemp()
STATE_DIR = os.path.join(TMP, "wd-state")
PEER_DIR = os.path.join(TMP, "wd-peers")
MEMBERS_FILE = os.path.join(TMP, "wd-members")

results = []


def check(name, got, want):
    ok = got == want
    print("%s %s" % ("PASS" if ok else "FAIL", name))
    if not ok:
        print("      got:  %r" % (got,))
        print("      want: %r" % (want,))
    return ok


class FakeClock:
    def __init__(self):
        self.t = 1_000_000.0
        self.slept = 0.0

    def time(self):
        return self.t

    def sleep(self, n):
        self.t += n
        self.slept += n


def load(env):
    base = {
        "MODE": "drain",
        "NODE": "pve1",
        "LAN_INTERFACE": "nic0",
        "PROBE_INTERFACE": "vmbr0",
        "PROBE_TARGETS": "192.168.1.1 192.168.1.16",
        "PROBE_INTERVAL": "5",
        "FAIL_THRESHOLD": "6",
        "RECOVER_THRESHOLD": "3",
        "BOUNCE_ATTEMPTS": "2",
        "BOUNCE_SETTLE": "15",
        "DRAIN_STABLE_SECONDS": "600",
        "FLAP_MAX_TRIPS": "2",
        "FLAP_WINDOW_SECONDS": "21600",
        "NAG_SECONDS": "300",
        "PEER_FRESH_SECONDS": "180",
        "STATE_DIR": STATE_DIR,
        "PEER_DIR": PEER_DIR,
        "MEMBERS_FILE": MEMBERS_FILE,
    }
    base.update(env)
    os.environ.clear()
    os.environ.update(base)
    spec = importlib.util.spec_from_loader("wd", importlib.machinery.SourceFileLoader("wd", SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ===========================================================================
# Local half: the escalation state machine, driven with a fake clock. The
# published document is captured, not written to /etc/pve; notifications do
# not exist in this half, so none are stubbed.
# ===========================================================================


class Harness:
    def __init__(self, env=None, link_script=None, peers=1, bounce_fixes=False, initial_state=None):
        os.system(f"rm -rf {STATE_DIR} {PEER_DIR} {MEMBERS_FILE}")
        self.mod = load(env or {})
        self.clock = FakeClock()
        self.mod.time = self.clock
        self.link_script = list(link_script or [])
        self.peers = peers
        self.bounce_fixes = bounce_fixes
        self.link_up = True
        self.events = []
        self.docs = []  # every published document, in order
        self.maint = None
        self.iters = 0

        m = self.mod
        if initial_state:
            m.save_state(initial_state)
        m.probe = self.probe
        m.bounce = self.bounce
        m.set_maintenance = self.set_maintenance
        m.publish = self.publish
        m.read_peer_docs = lambda: ({}, set())
        m.healthy_peers = lambda docs=None: self.peers
        m.cluster_nodes = lambda: {"pve1": True, "pve2": True}
        m.reporter_tick = lambda state: None
        m.log = self.log

    def log(self, level, msg):
        self.events.append((level, msg))

    def publish(self, state, lan_healthy, event=None):
        # Mirror the real seq/event bookkeeping without touching /etc/pve.
        if event is not None:
            state["seq"] = state.get("seq", 0) + 1
            state.setdefault("events", []).append(
                {
                    "seq": state["seq"],
                    "ts": int(self.clock.t),
                    "name": event[0],
                    "detail": event[1],
                }
            )
            state["events"] = state["events"][-self.mod.DOC_EVENTS_KEPT :]
        self.docs.append({"lan": "healthy" if lan_healthy else "down", "event": event and event[0]})
        return True

    def probe(self):
        # Each scripted event fires once, so a bounce that repairs the link is
        # not immediately undone by replaying the same "link died" entry.
        while self.link_script and self.clock.t - 1_000_000.0 >= self.link_script[0][0]:
            self.link_up = self.link_script.pop(0)[1]
        return self.link_up

    def bounce(self):
        self.events.append(("act", "bounce"))
        if self.bounce_fixes:
            self.link_up = True
        return True

    def set_maintenance(self, enabled):
        self.maint = enabled
        self.events.append(("act", "maintenance %s" % ("enable" if enabled else "disable")))
        return True

    def run(self, seconds, max_iters=100_000):
        deadline = self.clock.t + seconds

        class Halt(Exception):
            pass

        real_sleep = self.clock.sleep

        def sleep(n):
            real_sleep(n)
            self.iters += 1
            if self.clock.t >= deadline or self.iters >= max_iters:
                raise Halt()

        self.mod.time = type(
            "T", (), {"time": staticmethod(self.clock.time), "sleep": staticmethod(sleep)}
        )
        try:
            self.mod.main()
        except Halt:
            pass
        return self

    def acts(self):
        return [m for level, m in self.events if level == "act"]

    def emitted(self):
        return [d["event"] for d in self.docs if d["event"]]

    def phase(self):
        return self.mod.load_state()["phase"]


# 1. Healthy LAN: no actions, no events, keepalive publishes only.
h = Harness(link_script=[(0, True)]).run(300)
results.append(check("1 healthy is inert", h.acts(), []))
results.append(check("1 no events emitted", h.emitted(), []))

# 2. Link dies, first bounce fixes it: lan_down then recovered, no drain.
h = Harness(link_script=[(10, False)], bounce_fixes=True).run(600)
results.append(check("2 bounce fixes it", h.acts(), ["bounce"]))
results.append(check("2 events tell the story", h.emitted(), ["lan_down", "recovered"]))
results.append(check("2 ends healthy", h.phase(), "healthy"))

# 3. Bounces fail, peers healthy: drains, and the events say so in order.
h = Harness(link_script=[(10, False)]).run(1200)
results.append(
    check("3 drains after failed bounces", h.acts(), ["bounce", "bounce", "maintenance enable"])
)
results.append(check("3 events tell the story", h.emitted(), ["lan_down", "drained"]))
results.append(check("3 ends drained", h.phase(), "drained"))

# 4. LAN-wide (no healthy peers): refuses to drain, emits the refusal.
h = Harness(link_script=[(10, False)], peers=0).run(1200)
results.append(check("4 neither bounces nor drains without peers", h.acts(), []))
results.append(check("4 refusal emitted", "refused_lan_wide" in h.emitted(), True))
results.append(check("4 still degraded", h.phase(), "degraded"))

# 4b. A switch reboot or whole-rack boot: every NIC is left alone, one event each way.
h = Harness(link_script=[(0, False), (240, True)], peers=0).run(600)
results.append(check("4b LAN-wide outage touches nothing", h.acts(), []))
results.append(check("4b events tell the story", h.emitted(), ["lan_down", "recovered"]))

# 4c. The LAN comes back for the peers but not here: the bounces were kept for this.
h = Harness(link_script=[(0, False)], bounce_fixes=True)
h.mod.healthy_peers = lambda docs=None: int(h.clock.t >= 1_000_240)
h.run(600)
results.append(check("4c bounces once the peers are back", h.acts(), ["bounce"]))
results.append(check("4c ends healthy", h.phase(), "healthy"))

# 4c2. Switch ports come up seconds apart: this NIC returning 5-10 s after
#      the peers' is still not bounced, wherever the probes fall.
late = []
for back in range(200, 230, 5):
    for lag in (5, 10):
        h = Harness(link_script=[(0, False), (back + lag, True)])
        h.mod.healthy_peers = lambda docs=None, h=h, back=back: int(h.clock.t >= 1_000_000 + back)
        h.run(600)
        late += [(back, lag)] if h.acts() else []
results.append(check("4c2 a NIC back seconds after its peers is not bounced", late, []))

# 4d. Cut off from the peers too: their documents prove nothing, so it still bounces.
h = Harness(link_script=[(0, False)], peers=0)
h.mod.publish = lambda state, healthy, event=None: False
h.run(600)
results.append(check("4d inquorate still bounces", h.acts(), ["bounce", "bounce"]))

# 4e. A peer that left the cluster cannot update its last "healthy" document,
#     so only peers corosync shows online count.
mod = load({"NODE": "pve1"})
with open(MEMBERS_FILE, "w") as fh:
    json.dump({"nodelist": {"pve1": {"online": 1}, "pve2": {"online": 1}, "pve5": {"online": 0}}}, fh)
doc = {"lan": "healthy", "ts": int(time.time())}
results.append(check("4e offline peer not counted", mod.healthy_peers({"pve5": doc}), 0))
results.append(check("4e online peer counted", mod.healthy_peers({"pve2": doc}), 1))

# 4f. pmxcfs stopped: no membership to judge by, so it still bounces.
h = Harness(link_script=[(0, False)], peers=0)
h.mod.cluster_nodes = lambda: {}
h.run(600)
results.append(check("4f no cluster filesystem still bounces", h.acts(), ["bounce", "bounce"]))

# 5. Monitor mode: would_drain emitted, nothing done.
h = Harness(env={"MODE": "monitor"}, link_script=[(10, False)]).run(1200)
results.append(check("5 monitor never drains", h.acts(), ["bounce", "bounce"]))
results.append(check("5 would_drain emitted", "would_drain" in h.emitted(), True))

# 6. Flap guard: two prior trips refuse the third, and say so.
h = Harness(
    link_script=[(10, False)],
    initial_state={
        "phase": "healthy",
        "owns_maintenance": False,
        "trips": [999_000, 999_500],
        "seq": 0,
    },
).run(1200)
results.append(check("6 flap guard holds", h.acts(), ["bounce", "bounce"]))
results.append(check("6 refusal emitted", "refused_flapping" in h.emitted(), True))

# 7. Drain, then recovery after the stable window, with the full event story.
h = Harness(link_script=[(10, False), (700, True)]).run(2400)
results.append(
    check(
        "7 full cycle acts",
        h.acts(),
        ["bounce", "bounce", "maintenance enable", "maintenance disable"],
    )
)
results.append(
    check("7 events tell the story", h.emitted(), ["lan_down", "drained", "back_in_service"])
)
results.append(check("7 ends healthy", h.phase(), "healthy"))

# 8. Inquorate (publish fails): stands by, never drains.
h = Harness(link_script=[(10, False)])
h.mod.publish = lambda state, healthy, event=None: False
h.run(1200)
results.append(check("8 inquorate does not drain", h.acts(), ["bounce", "bounce"]))

# 9. Restart while drained: state survives, clears only after the window.
h = Harness(
    link_script=[(0, True)],
    initial_state={"phase": "drained", "owns_maintenance": True, "trips": [], "seq": 5},
).run(200)
results.append(check("9 resumes drained, holds", h.acts(), []))
h = Harness(
    link_script=[(0, True)],
    initial_state={"phase": "drained", "owns_maintenance": True, "trips": [], "seq": 5},
).run(900)
results.append(check("9 clears after stable window", h.acts(), ["maintenance disable"]))

# ===========================================================================
# Reporter half: pure-function tests, no clock or filesystem stubbing.
# ===========================================================================

mod = load({"NODE": "pve1"})
NOW = 2_000_000


def doc(node, lan="healthy", ts=NOW, seq=0, events=(), v=1):
    return {
        "v": v,
        "node": node,
        "ts": ts,
        "seq": seq,
        "lan": lan,
        "phase": "healthy",
        "mode": "drain",
        "events": list(events),
    }


def ev(seq, name, detail=None):
    return {"seq": seq, "ts": NOW - 5, "name": name, "detail": detail or {}}


# 10. Election: lowest-sorted fresh healthy node; down and stale excluded.
docs = {"pve1": doc("pve1"), "pve2": doc("pve2"), "pve3": doc("pve3", lan="down")}
results.append(check("10 lowest healthy wins", mod.elect_reporter(docs, now=NOW), "pve1"))
docs["pve1"]["lan"] = "down"
results.append(check("10 down node disqualified", mod.elect_reporter(docs, now=NOW), "pve2"))
docs["pve2"]["ts"] = NOW - 10_000
results.append(check("10 stale node disqualified", mod.elect_reporter(docs, now=NOW), None))

# 11. A new event is announced once, with rich wording, then never again.
members = {"pve1": True, "pve2": True, "pve3": True}
docs = {
    "pve1": doc("pve1"),
    "pve2": doc("pve2"),
    "pve3": doc(
        "pve3",
        lan="down",
        seq=1,
        events=[ev(1, "lan_down", {"fails": 6, "targets": ["192.168.1.1"]})],
    ),
}
out, cursor = mod.report(docs, members, {}, now=NOW)
results.append(check("11 one notification", len(out), 1))
sev, title, node, text = out[0]
results.append(check("11 severity", sev, "warning"))
results.append(check("11 node attributed", node, "pve3"))
results.append(check("11 rich text", "failed 6 consecutive probes of 192.168.1.1" in text, True))
out2, _ = mod.report(docs, members, cursor, now=NOW)
results.append(check("11 not announced twice", out2, []))

# 12. A burst of events between reads is announced completely, in order. This
#     is why the document carries a ring rather than only the latest event.
docs["pve3"] = doc(
    "pve3",
    seq=3,
    events=[
        ev(1, "lan_down", {"fails": 6, "targets": ["192.168.1.1"]}),
        ev(2, "recovered", {"bounces": 1}),
        ev(3, "lan_down", {"fails": 6, "targets": ["192.168.1.1"]}),
    ],
)
out, cursor = mod.report(docs, members, {}, now=NOW)
results.append(
    check(
        "12 whole burst announced",
        [t for _, t, _, _ in out],
        ["LAN down", "LAN recovered", "LAN down"],
    )
)
results.append(check("12 recovery is notice severity", out[1][0], "notice"))

# 13. Events that aged out of the ring are called out as a gap, not skipped.
docs["pve3"] = doc("pve3", seq=40, events=[ev(40, "recovered", {"bounces": 1})])
out, cursor = mod.report(docs, members, {"pve3": {"seq": 3, "stale_ts": -1}}, now=NOW)
results.append(check("13 gap reported", [t for _, t, _, _ in out][0], "events missed"))
results.append(check("13 then the surviving event", [t for _, t, _, _ in out][1], "LAN recovered"))
results.append(check("13 gap counted", "36 event(s)" in out[0][3], True))

# 14. Online node with a stale document: watchdog-silent alert, once per stall.
docs = {"pve1": doc("pve1"), "pve2": doc("pve2", ts=NOW - 10_000), "pve3": doc("pve3")}
out, cursor = mod.report(docs, members, {}, now=NOW)
results.append(check("14 silent watchdog flagged", [t for _, t, _, _ in out], ["watchdog silent"]))
out2, cursor = mod.report(docs, members, cursor, now=NOW + 60)
results.append(check("14 flagged once, not every tick", out2, []))
docs["pve2"]["ts"] = NOW + 100  # publishes again...
out3, cursor = mod.report(docs, members, cursor, now=NOW + 120)
results.append(check("14 recovery clears the latch", out3, []))
docs["pve1"]["ts"] = NOW + 20_000  # keep the others fresh so only pve2 is stale
docs["pve3"]["ts"] = NOW + 20_000
out4, cursor = mod.report(docs, members, cursor, now=NOW + 20_000)  # ...then stalls again
results.append(
    check("14 a second stall re-alerts", [t for _, t, _, _ in out4], ["watchdog silent"])
)
results.append(check("14 and it is pve2", out4[0][2], "pve2"))

# 15. A node with NO document at all is caught via the membership list, which
#     a directory listing could never do.
docs = {"pve1": doc("pve1")}
out, cursor = mod.report(docs, {"pve1": True, "pve9": True}, {}, now=NOW)
results.append(check("15 never-published flagged", [t for _, t, _, _ in out], ["watchdog silent"]))
results.append(check("15 says never", "never published" in out[0][3], True))

# 16. An offline node is HA's problem, and PVE sends its own fencing
#     notification: quiet here.
docs = {"pve1": doc("pve1")}
out, cursor = mod.report(docs, {"pve1": True, "pve4": False}, {}, now=NOW)
results.append(check("16 offline node is quiet", out, []))

# 17. v0 documents (pre-upgrade nodes) participate in election and health but
#     carry no events; they must neither crash nor spam the reporter.
v0 = {"v": 0, "node": "pve5", "ts": NOW, "seq": 0, "lan": "healthy"}
docs = {"pve1": doc("pve1"), "pve5": v0}
out, cursor = mod.report(docs, {"pve1": True, "pve5": True}, {}, now=NOW)
results.append(check("17 v0 doc is quiet", out, []))
results.append(check("17 v0 eligible for election", mod.elect_reporter(docs, now=NOW), "pve1"))

# 18. Unknown event from a newer node is reported raw, not dropped.
docs = {"pve1": doc("pve1"), "pve3": doc("pve3", seq=1, events=[ev(1, "something_new", {"x": 1})])}
out, cursor = mod.report(docs, {"pve1": True, "pve3": True}, {}, now=NOW)
results.append(check("18 unknown event surfaces", len(out), 1))
results.append(check("18 raw detail included", "something_new" in out[0][3], True))

# 19. read_peer_docs parses v1 JSON and falls back to the v0 line format.
os.makedirs(PEER_DIR, exist_ok=True)
with open(os.path.join(PEER_DIR, "pve7"), "w") as fh:
    json.dump(doc("pve7", seq=2, events=[ev(2, "recovered", {"bounces": 0})]), fh)
with open(os.path.join(PEER_DIR, "pve8"), "w") as fh:
    fh.write("1999999 down\n")
parsed, _ = mod.read_peer_docs()
results.append(check("19 v1 parsed", parsed["pve7"]["seq"], 2))
results.append(check("19 v0 parsed", (parsed["pve8"]["v"], parsed["pve8"]["lan"]), (0, "down")))
os.system(f"rm -rf {PEER_DIR}")

# ===========================================================================
# rearm: the one operator entry point.
# ===========================================================================

# 20. Clears the flap counter, keeps drain bookkeeping, restarts the service,
#     and the next real fault is allowed to drain again.
os.system(f"rm -rf {STATE_DIR}")
mod = load({"NODE": "pve1"})
mod.save_state({"phase": "drained", "owns_maintenance": True, "trips": [1, 2], "seq": 9})
calls = []
mod.run = lambda argv, timeout=30: (calls.append(argv), (0, ""))[1]
rc = mod.rearm()
after = mod.load_state()
results.append(check("20 rearm exits clean", rc, 0))
results.append(
    check("20 restarts the service", calls, [["systemctl", "restart", "pve-lan-watchdog"]])
)
results.append(check("20 trips cleared", after["trips"], []))
results.append(
    check(
        "20 drain bookkeeping kept", (after["phase"], after["owns_maintenance"]), ("drained", True)
    )
)
h = Harness(link_script=[(10, False)]).run(1200)
results.append(
    check(
        "20 re-armed guard allows the next drain",
        h.acts(),
        ["bounce", "bounce", "maintenance enable"],
    )
)

# 21. A failed state write fails loudly and does not restart: the daemon would
#     come back still flap-guarded while the operator saw exit 0.
os.system(f"rm -rf {STATE_DIR}")
mod = load({"NODE": "pve1"})
mod.save_state({"phase": "degraded", "owns_maintenance": False, "trips": [1, 2], "seq": 0})
calls = []
mod.run = lambda argv, timeout=30: (calls.append(argv), (0, ""))[1]
mod.save_state = lambda state: False
results.append(check("21 rearm fails loudly", mod.rearm(), 1))
results.append(check("21 no restart on failed write", calls, []))
os.system(f"rm -rf {STATE_DIR} {PEER_DIR} {MEMBERS_FILE}")

# 22. A newly elected reporter has an empty cursor. It must not re-announce a
#     peer's whole ring: those events were delivered by the reporter it is
#     replacing, and the wording carries no hint that they are history.
mod = load({"NODE": "pve2"})
members = {"pve1": True, "pve2": True, "pve3": True}
old = NOW - 40_000  # yesterday's already-reported incident, still in the ring
docs = {
    "pve1": doc(
        "pve1",
        lan="down",
        seq=1,
        events=[ev(1, "lan_down", {"fails": 6, "targets": ["192.168.1.1"]})],
    ),
    "pve2": doc("pve2"),
    "pve3": doc(
        "pve3",
        seq=3,
        events=[
            dict(ev(1, "lan_down", {"fails": 6, "targets": ["192.0.2.1"]}), ts=old),
            dict(ev(2, "would_drain", {"healthy_peers": 4}), ts=old + 9),
            dict(ev(3, "recovered", {"bounces": 0}), ts=old + 61),
        ],
    ),
}
out, _ = mod.report(docs, members, {}, now=NOW)
results.append(
    check(
        "22 cold cursor announces only what is new",
        [(n, t) for _, t, n, _ in out],
        [("pve1", "LAN down")],
    )
)

# 23. A node still on the v0 format cannot report, so it must not win the
#     election and silence the fleet.
v0 = {"v": 0, "node": "pve1", "ts": NOW, "seq": 0, "lan": "healthy"}
results.append(
    check(
        "23 v0 node cannot be elected",
        mod.elect_reporter({"pve1": v0, "pve2": doc("pve2")}, now=NOW),
        "pve2",
    )
)
results.append(
    check("23 all-v0 cluster elects nobody", mod.elect_reporter({"pve1": v0}, now=NOW), None)
)

# 24. One malformed peer document must not stop the acting half. /etc/pve is
#     replicated, so a doc that kills report() kills it on every node at once.
os.makedirs(PEER_DIR, exist_ok=True)
json.dump(
    {"v": 1, "node": "pve1", "ts": NOW, "seq": 0, "lan": "healthy", "events": []},
    open(os.path.join(PEER_DIR, "pve1"), "w"),
)
json.dump(
    {
        "v": 2,
        "node": "pve3",
        "ts": NOW,
        "seq": 1,
        "lan": "down",
        "events": [ev(1, "lan_down", {"fails": "6/6", "targets": ["192.168.1.1"]})],
    },
    open(os.path.join(PEER_DIR, "pve3"), "w"),
)
json.dump(
    {"nodelist": {"pve1": {"online": 1}, "pve3": {"online": 1}}}, open(MEMBERS_FILE, "w")
)
m = load({"NODE": "pve1", "NOTIFY_ENABLED": "no"})
m.time = type(
    "T",
    (),
    {
        "time": staticmethod(lambda: float(NOW)),
        "sleep": staticmethod(lambda n: (_ for _ in ()).throw(SystemExit(0))),
    },
)
m.probe = lambda: True
m.publish = lambda state, healthy, event=None: True
raised = None
try:
    m.main()
except SystemExit:
    pass
except Exception as err:
    raised = "%s: %s" % (type(err).__name__, err)
results.append(check("24 a bad peer doc does not stop the acting half", raised, None))
os.system(f"rm -rf {STATE_DIR} {PEER_DIR} {MEMBERS_FILE}")

# 25. A drain whose local state write fails still drains (the action was
#     correct) but the event says so, and the rendered message tells a human
#     exactly how to recover a stranded node. state.json is /var/lib, the
#     document is /etc/pve: different filesystems, so the channel works.
h = Harness(link_script=[(10, False)])
h.mod.save_state = lambda state: False
h.run(1200)
results.append(check("25 still drains", h.acts(), ["bounce", "bounce", "maintenance enable"]))
results.append(check("25 drained event emitted", "drained" in h.emitted(), True))

mod = load({"NODE": "pve1"})
sev, title, text = mod._RENDERERS["drained"](
    "pve3", {"bounces": 2, "stable_seconds": 600, "persisted": False}
)
results.append(check("25 unpersisted drain warns", "node-maintenance disable pve3" in text, True))
sev, title, text = mod._RENDERERS["drained"](
    "pve3", {"bounces": 2, "stable_seconds": 600, "persisted": True}
)
results.append(check("25 persisted drain does not warn", "WARNING" in text, False))
os.system(f"rm -rf {STATE_DIR} {PEER_DIR} {MEMBERS_FILE}")

# 26. A cursor frozen at an earlier reign is exactly as far behind as no
#     cursor at all: without an unconditional floor, the next election replays
#     every event the fleet recorded since. Three nodes, full rings, 11h old,
#     cursor left at seq 2 from a brief earlier reign: nothing is news.
mod = load({"NODE": "pve2"})
members = {"pve1": True, "pve2": True, "pve3": True}
old_rings = {}
for n in members:
    old_rings[n] = doc(
        n,
        seq=18,
        events=[
            dict(
                ev(i, "lan_down" if i % 2 else "recovered", {"fails": 6, "bounces": 1}),
                ts=NOW - 40_000,
            )
            for i in range(3, 19)
        ],
    )
stale_cursor = {n: {"seq": 2, "stale_ts": -1} for n in members}
out, _ = mod.report(old_rings, members, stale_cursor, now=NOW)
results.append(check("26 stale cursor does not replay history", out, []))

# 26b. The clamp must not eat the real signal: a live flap producing more
#      transitions than the ring holds still raises `events missed`, measured
#      from the cursor, and the fresh events are all announced.
burst = doc(
    "pve3",
    seq=40,
    events=[dict(ev(i, "recovered", {"bounces": 0}), ts=NOW - 10) for i in range(25, 41)],
)
out, _ = mod.report(
    {"pve1": doc("pve1"), "pve3": burst},
    {"pve1": True, "pve3": True},
    {"pve3": {"seq": 20, "stale_ts": -1}},
    now=NOW,
)
results.append(check("26b real gap still reported", out[0][1], "events missed"))
results.append(
    check("26b burst announced in full", len([t for _, t, _, _ in out if t == "LAN recovered"]), 16)
)

# 27. A peer's malformed event detail must not cost another node its
#     messages: pve1's two real events are announced, pve3's unrenderable one
#     is reported raw, and nothing is silently marked as announced.
docs = {
    "pve1": doc(
        "pve1",
        lan="down",
        seq=2,
        events=[
            ev(1, "lan_down", {"fails": 6, "targets": ["192.168.1.1"]}),
            ev(2, "drained", {"bounces": 2, "stable_seconds": 600}),
        ],
    ),
    "pve3": doc("pve3", seq=1, events=[ev(1, "lan_down", {"fails": "6/6", "targets": ["x"]})]),
}
out, _ = mod.report(docs, {"pve1": True, "pve3": True}, {}, now=NOW)
results.append(
    check(
        "27 a peer's bad event does not cost pve1 its messages",
        [(n, t) for _, t, n, _ in out],
        [("pve1", "LAN down"), ("pve1", "drained"), ("pve3", "lan_down")],
    )
)

# 28. A node whose /var/lib was lost restarts its counter at zero. max() can
#     only push a cursor forward, so every event of its new life sorts below
#     the high-water mark of its old one and is dropped — silently, forever,
#     with a fresh healthy document that `watchdog silent` will never flag.
mod = load({"NODE": "pve2"})
members = {"pve1": True, "pve2": True, "pve3": True}
rebuilt = {
    "pve1": doc("pve1", seq=100),
    "pve2": doc("pve2", seq=100),
    "pve3": doc(
        "pve3",
        lan="down",
        seq=2,
        events=[
            ev(1, "lan_down", {"fails": 6, "targets": ["192.168.1.1"]}),
            ev(2, "drained", {"bounces": 2, "stable_seconds": 600}),
        ],
    ),
}
warm = {n: {"seq": 100, "stale_ts": -1} for n in members}
out, warm = mod.report(rebuilt, members, warm, now=NOW)
results.append(
    check(
        "28 a restarted counter is reported and resynced",
        [t for _, t, n, _ in out if n == "pve3"],
        ["watchdog state lost", "LAN down", "drained"],
    )
)
out, _ = mod.report(rebuilt, members, warm, now=NOW)
results.append(check("28 resync happens once", out, []))

# 29. A peer document whose scalars a newer node changed the type of must not
#     reach the arithmetic. healthy_peers() gates the drain and is called from
#     the local half, outside every guard report() carries.
os.system(f"rm -rf {PEER_DIR} && mkdir -p {PEER_DIR}")
mod = load({"NODE": "pve2", "PEER_DIR": PEER_DIR})
for name, stamp in (("pve1", NOW), ("pve3", str(NOW)), ("pve4", "2026-08-02T05:00:00Z")):
    with open(os.path.join(PEER_DIR, name), "w") as fh:
        json.dump(dict(doc(name, seq=1), ts=stamp), fh)
loaded, _unreadable = mod.read_peer_docs()
try:
    peers, crash = mod.healthy_peers(loaded), None
except Exception as err:
    peers, crash = None, type(err).__name__
results.append(check("29 the drain gate survives a bad peer doc", crash, None))
try:
    elected, crash = mod.elect_reporter(loaded, now=NOW), None
except Exception as err:
    elected, crash = None, type(err).__name__
results.append(check("29 the election survives a bad peer doc", crash, None))
results.append(
    check("29 a numeric string is coerced, not dropped", sorted(loaded), ["pve1", "pve3"])
)
out, _ = mod.report(loaded, {"pve1": True, "pve3": True, "pve4": True}, {}, now=NOW)
results.append(
    check(
        "29 a dropped doc surfaces as watchdog silent",
        [(t, n) for _, t, n, _ in out],
        [("watchdog silent", "pve4")],
    )
)
os.system(f"rm -rf {PEER_DIR}")

# 30. A partial gap: seq 21-24 aged out of the ring for good, while 25-30 are
#     merely old. Suppressing on "any of the range survives" hides the real
#     loss behind the old news sitting next to it.
mod = load({"NODE": "pve2"})
partial = [dict(ev(s, "lan_down", {"fails": 6}), ts=NOW - 400) for s in range(25, 31)]
partial += [dict(ev(s, "recovered", {"bounces": 1}), ts=NOW - 10) for s in range(31, 41)]
out, _ = mod.report(
    {"pve1": doc("pve1", seq=1), "pve3": doc("pve3", seq=40, events=partial)},
    {"pve1": True, "pve3": True},
    {"pve3": {"seq": 20, "stale_ts": -1}},
    now=NOW,
)
results.append(check("30 a partial gap is still reported", out[0][1], "events missed"))

# 30b. The other direction, unchanged: a stale cursor clamping over history
#      the ring still holds in full must stay quiet.
whole = [dict(ev(s, "lan_down", {"fails": 6}), ts=NOW - 400) for s in range(21, 41)]
out, _ = mod.report(
    {"pve1": doc("pve1", seq=1), "pve3": doc("pve3", seq=40, events=whole)},
    {"pve1": True, "pve3": True},
    {"pve3": {"seq": 20, "stale_ts": -1}},
    now=NOW,
)
results.append(check("30b retained history stays quiet", out, []))

# 31. Failover from a reporter that died without publishing 'down': it holds
#     its eligibility for the full freshness window, so the successor's first
#     tick lands just past it. With one constant for both windows the opening
#     event of the incident is clamped away by tick latency alone.
mod = load({"NODE": "pve2"})
dead_at = NOW - 185  # pve1 killed 185s ago, having just published
failover = {
    "pve1": doc("pve1", ts=dead_at, seq=5),
    "pve2": doc("pve2", seq=3),
    "pve3": doc(
        "pve3",
        lan="down",
        ts=NOW - 40,
        seq=12,
        events=[
            dict(ev(11, "lan_down", {"fails": 6, "targets": ["192.168.1.1"]}), ts=dead_at + 1),
            dict(ev(12, "drained", {"bounces": 2, "stable_seconds": 600}), ts=NOW - 40),
        ],
    ),
}
results.append(check("31 pve2 has taken over", mod.elect_reporter(failover, now=NOW), "pve2"))
out, _ = mod.report(failover, {"pve1": True, "pve2": True, "pve3": True}, {}, now=NOW)
results.append(
    check(
        "31 the opening event survives the handover",
        [t for _, t, n, _ in out if n == "pve3"],
        ["LAN down", "drained"],
    )
)

# 32. The ring's own scalars cross the same trust boundary as the top-level
#     ones. Unguarded, one string ts inside an event put that node's whole
#     processing into the per-node except — permanently silenced, cursor
#     frozen, document fresh and healthy so `watchdog silent` never fires.
os.system(f"rm -rf {PEER_DIR} && mkdir -p {PEER_DIR}")
mod = load({"NODE": "pve2", "PEER_DIR": PEER_DIR})
good = doc(
    "pve3",
    lan="down",
    seq=12,
    events=[
        dict(ev(11, "lan_down", {"fails": 6, "targets": ["192.168.1.1"]}), ts=str(NOW - 20)),
        ev(12, "drained", {"bounces": 2, "stable_seconds": 600}),
    ],
)
with open(os.path.join(PEER_DIR, "pve1"), "w") as fh:
    json.dump(doc("pve1"), fh)
with open(os.path.join(PEER_DIR, "pve3"), "w") as fh:
    json.dump(good, fh)
loaded, _unreadable = mod.read_peer_docs()
out, _ = mod.report(loaded, {"pve1": True, "pve3": True}, {}, now=NOW)
results.append(
    check(
        "32 a string ts inside the ring is coerced, not silencing",
        [t for _, t, n, _ in out if n == "pve3"],
        ["LAN down", "drained"],
    )
)
bad = dict(good)
bad["events"] = [dict(ev(11, "lan_down", {"fails": 6}), ts={"nested": True})]
with open(os.path.join(PEER_DIR, "pve3"), "w") as fh:
    json.dump(bad, fh)
loaded, _unreadable = mod.read_peer_docs()
results.append(check("32 unreadable ring scalar drops the doc", sorted(loaded), ["pve1"]))
out, _ = mod.report(loaded, {"pve1": True, "pve3": True}, {}, now=NOW)
results.append(
    check(
        "32 and the drop is announced",
        [(t, n) for _, t, n, _ in out],
        [("watchdog silent", "pve3")],
    )
)
os.system(f"rm -rf {PEER_DIR}")

# 33. `watchdog state lost` must not outrank the quiet gates: an offline node
#     is fencing's story. The message waits until the node is back and it is
#     actionable.
mod = load({"NODE": "pve2"})
reset = doc("pve3", seq=2, events=[ev(2, "recovered", {"bounces": 0})])
warm = {"pve3": {"seq": 42, "stale_ts": -1}}
out, warm = mod.report(
    {"pve1": doc("pve1"), "pve3": reset}, {"pve1": True, "pve3": False}, warm, now=NOW
)
results.append(check("33 offline node stays quiet despite reset counter", out, []))
results.append(check("33 cursor untouched while offline", warm["pve3"]["seq"], 42))
out, warm = mod.report(
    {"pve1": doc("pve1"), "pve3": reset}, {"pve1": True, "pve3": True}, warm, now=NOW
)
results.append(
    check(
        "33 reported once it returns",
        [t for _, t, n, _ in out if n == "pve3"],
        ["watchdog state lost", "LAN recovered"],
    )
)

# 34. A wrong container type for `events` is as unreadable as a wrong scalar:
#     kept-but-mute would be silent and permanent, so it drops the doc and the
#     drop is announced. A ring merely containing junk entries is kept.
os.system(f"rm -rf {PEER_DIR} && mkdir -p {PEER_DIR}")
mod = load({"NODE": "pve2", "PEER_DIR": PEER_DIR})
with open(os.path.join(PEER_DIR, "pve1"), "w") as fh:
    json.dump(doc("pve1"), fh)
with open(os.path.join(PEER_DIR, "pve3"), "w") as fh:
    json.dump(dict(doc("pve3", seq=1), events={"not": "a list"}), fh)
loaded, _unreadable = mod.read_peer_docs()
results.append(check("34 non-list events drops the doc", sorted(loaded), ["pve1"]))
out, _ = mod.report(loaded, {"pve1": True, "pve3": True}, {}, now=NOW)
results.append(
    check(
        "34 and the drop is announced",
        [(t, n) for _, t, n, _ in out],
        [("watchdog silent", "pve3")],
    )
)
with open(os.path.join(PEER_DIR, "pve3"), "w") as fh:
    json.dump(
        dict(doc("pve3", seq=1, events=[None, "junk", ev(1, "recovered", {"bounces": 0})])), fh
    )
loaded, _unreadable = mod.read_peer_docs()
results.append(
    check("34 junk entries inside a real list are kept", sorted(loaded), ["pve1", "pve3"])
)
out, _ = mod.report(loaded, {"pve1": True, "pve3": True}, {}, now=NOW)
results.append(
    check(
        "34 and the real event still reports",
        [t for _, t, n, _ in out if n == "pve3"],
        ["LAN recovered"],
    )
)
os.system(f"rm -rf {PEER_DIR}")

# 35. A dropped document is announced as what it IS: a version mismatch, not a
#     dead watchdog. The old text sent the operator hunting for a stalled
#     pmxcfs that did not exist while a real drain went unannounced.
os.system(f"rm -rf {PEER_DIR} && mkdir -p {PEER_DIR}")
mod = load({"NODE": "pve2", "PEER_DIR": PEER_DIR})
with open(os.path.join(PEER_DIR, "pve1"), "w") as fh:
    json.dump(doc("pve1"), fh)
with open(os.path.join(PEER_DIR, "pve3"), "w") as fh:
    json.dump(dict(doc("pve3", seq=2), events={"2": "a map, from some future node"}), fh)
docs_u, unreadable = mod.read_peer_docs()
results.append(check("35 unreadable set carries the node", sorted(unreadable), ["pve3"]))
out, cur = mod.report(docs_u, {"pve1": True, "pve3": True}, {}, now=NOW, unreadable=unreadable)
results.append(
    check(
        "35 announced as unreadable, not silent",
        [(t, n) for _, t, n, _ in out],
        [("watchdog unreadable", "pve3")],
    )
)
results.append(
    check("35 text does not claim never published", "never published" in out[0][3], False)
)
out2, _ = mod.report(docs_u, {"pve1": True, "pve3": True}, cur, now=NOW + 60, unreadable=unreadable)
results.append(check("35 announced once, latched", out2, []))
os.system(f"rm -rf {PEER_DIR}")

# 36. `name` is the one peer-supplied value used as a dict key. An unhashable
#     name must land in _raw like every other uncomposable event, not in the
#     per-node except where it silences the events around it.
mod = load({"NODE": "pve2"})
weird = doc(
    "pve3",
    seq=3,
    events=[
        ev(1, "lan_down", {"fails": 6, "targets": ["192.168.1.1"]}),
        dict(ev(2, "x"), name=["not", "hashable"]),
        ev(3, "drained", {"bounces": 2, "stable_seconds": 600}),
    ],
)
out, _ = mod.report({"pve1": doc("pve1"), "pve3": weird}, {"pve1": True, "pve3": True}, {}, now=NOW)
titles = [t for _, t, n, _ in out if n == "pve3"]
results.append(
    check(
        "36 unhashable name reported raw, neighbours intact",
        titles,
        ["LAN down", "['not', 'hashable']", "drained"],
    )
)
results.append(
    check("36 raw title is a plain string", all(isinstance(t, str) for t in titles), True)
)

# 37. The stall latch is keyed on the document timestamp, and BOTH incidents
#     that reach it carry doc_ts == 0: there is no document to take a stamp
#     from. So whichever fires first must not suppress the other — neither
#     path reaches the re-arm, which only runs for a fresh readable document.
os.system(f"rm -rf {PEER_DIR} && mkdir -p {PEER_DIR}")
mod = load({"NODE": "pve2", "PEER_DIR": PEER_DIR})
MEMBERS = {"pve1": True, "pve2": True, "pve3": True}
for name in ("pve1", "pve2"):
    with open(os.path.join(PEER_DIR, name), "w") as fh:
        json.dump(doc(name), fh)
loaded, unreadable = mod.read_peer_docs()
out, cur = mod.report(loaded, MEMBERS, {}, now=NOW, unreadable=unreadable)
results.append(
    check(
        "37 never-published announced first",
        [(t, n) for _, t, n, _ in out],
        [("watchdog silent", "pve3")],
    )
)
with open(os.path.join(PEER_DIR, "pve3"), "w") as fh:
    json.dump(dict(doc("pve3", seq=4), events={"4": "a map, from some future node"}), fh)
loaded, unreadable = mod.read_peer_docs()
out, cur = mod.report(loaded, MEMBERS, cur, now=NOW + 60, unreadable=unreadable)
results.append(
    check(
        "37 the unreadable document is announced too",
        [(t, n) for _, t, n, _ in out],
        [("watchdog unreadable", "pve3")],
    )
)
out, cur = mod.report(loaded, MEMBERS, cur, now=NOW + 120, unreadable=unreadable)
results.append(check("37 and then latched, not every tick", out, []))

# 38. The same collision the other way: a node whose document was dropped,
#     then removed entirely. The retained message must not go on claiming a
#     version mismatch once the watchdog is simply gone.
os.system(f"rm -rf {PEER_DIR} && mkdir -p {PEER_DIR}")
mod = load({"NODE": "pve2", "PEER_DIR": PEER_DIR})
for name in ("pve1", "pve2"):
    with open(os.path.join(PEER_DIR, name), "w") as fh:
        json.dump(doc(name), fh)
with open(os.path.join(PEER_DIR, "pve3"), "w") as fh:
    json.dump(dict(doc("pve3", seq=4), events={"4": "a map"}), fh)
loaded, unreadable = mod.read_peer_docs()
out, cur = mod.report(loaded, MEMBERS, {}, now=NOW, unreadable=unreadable)
results.append(
    check(
        "38 unreadable announced first",
        [(t, n) for _, t, n, _ in out],
        [("watchdog unreadable", "pve3")],
    )
)
os.remove(os.path.join(PEER_DIR, "pve3"))
loaded, unreadable = mod.read_peer_docs()
out, cur = mod.report(loaded, MEMBERS, cur, now=NOW + 60, unreadable=unreadable)
results.append(
    check(
        "38 the document going away is announced",
        [(t, n) for _, t, n, _ in out],
        [("watchdog silent", "pve3")],
    )
)
results.append(
    check("38 and it says never published", "never published" in (out[0][3] if out else ""), True)
)
os.system(f"rm -rf {PEER_DIR}")

# 39. An unreadable file (open() itself fails, not the parse) joins the same
#     `unreadable` set as a bad parse, since the node IS publishing something.
os.system(f"rm -rf {PEER_DIR} && mkdir -p {PEER_DIR}/pve3")  # a dir, not a file
mod = load({"NODE": "pve2", "PEER_DIR": PEER_DIR})
with open(os.path.join(PEER_DIR, "pve1"), "w") as fh:
    json.dump(doc("pve1"), fh)
loaded, unreadable = mod.read_peer_docs()
results.append(check("39 an unopenable entry joins unreadable", sorted(unreadable), ["pve3"]))
out, _ = mod.report(loaded, {"pve1": True, "pve3": True}, {}, now=NOW, unreadable=unreadable)
results.append(
    check(
        "39 announced as unreadable, not never-published",
        [(t, n) for _, t, n, _ in out],
        [("watchdog unreadable", "pve3")],
    )
)
os.system(f"rm -rf {PEER_DIR}")

# 40. The stall latch only works if the re-arm is durable. reporter_tick
#     saves `if due`, and a re-arm is by design not due, so the one function
#     the rest of this file's tests stub out is where it can be lost. The
#     unit restarts on every deploy of this role, and both no-document
#     incidents key on the same (0, kind), so a lost re-arm silences the
#     next one for its whole duration.
os.system(f"rm -rf {STATE_DIR} {PEER_DIR} {MEMBERS_FILE} && mkdir -p {PEER_DIR}")
with open(MEMBERS_FILE, "w") as fh:
    json.dump({"nodelist": {n: {"online": 1} for n in ("pve1", "pve2", "pve3")}}, fh)
mod = load({"NODE": "pve1", "NOTIFY_ENABLED": "no"})
sent = []
mod.notify = lambda sev, title, node, text: sent.append((title, node))


def live(node, seq=0):
    with open(os.path.join(PEER_DIR, node), "w") as fh:
        json.dump(
            {
                "v": 2,
                "node": node,
                "ts": int(time.time()),
                "seq": seq,
                "lan": "healthy",
                "phase": "healthy",
                "mode": "drain",
                "events": [],
            },
            fh,
        )


live("pve1")
live("pve2")
state = mod.load_state()
mod.reporter_tick(state)
results.append(
    check("40 the never-published node is announced", sent, [("watchdog silent", "pve3")])
)

sent[:] = []
live("pve3")  # recovery: the cursor re-arms, and nothing is due
mod.reporter_tick(state)
results.append(check("40 recovery is quiet", sent, []))
results.append(check("40 the cursor re-armed", state["announced"]["pve3"]["stale_ts"], -1))
results.append(
    check(
        "40 and the re-arm reached the state file",
        json.load(open(os.path.join(STATE_DIR, "state.json")))["announced"]["pve3"]["stale_ts"],
        -1,
    )
)

state = mod.load_state()  # the deploy handler restarts the unit
results.append(
    check("40 the restarted reporter is re-armed too", state["announced"]["pve3"]["stale_ts"], -1)
)

sent[:] = []
os.remove(os.path.join(PEER_DIR, "pve3"))  # a second, independent no-document incident
live("pve1")
live("pve2")
mod.reporter_tick(state)
results.append(
    check("40 the second stall is announced, not latched out", sent, [("watchdog silent", "pve3")])
)
os.system(f"rm -rf {TMP}")

passed = sum(results)
print("\n%d/%d passed" % (passed, len(results)))
sys.exit(0 if all(results) else 1)
