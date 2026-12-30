"""Offline tests of the hosted-mode coordinator. No network, no token: python3 tools/test_coordinator.py"""
import json, os, shutil, subprocess, sys, tempfile, unittest
from unittest import mock

WORK = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WORK)
import coordinator as C

TEXT = "Smith, A. (2020). A title. Journal 1, 2."


class Fake:
    """A stand-in for the site and for w.py."""
    def __init__(self, workdir):
        self.d, self.open, self.calls, self.posts, self.n = workdir, [], [], 0, 0
        self.status, self.lease_status, self.me_status, self.helper_out = 201, 201, 200, None
        self.accuracy, self.review = 1.0, None

    def api(self, method, path, body=None):
        self.calls.append((method, path))
        if path == "/api/me":
            return self.me_status, {"login": "owner", "test_accuracy": self.accuracy}
        if path == "/api/me/leases":
            return self.me_status, {"open_leases": [{"lease_id": x} for x in self.open]}
        if path.startswith("/api/assignments?"):
            if self.lease_status != 201:
                return self.lease_status, {"error": "lease_cap"}
            self.n += 1
            lid = f"lease-{self.n}"
            self.open.append(lid)
            if self.review is not None and path.endswith("true"):
                return 201, {"lease_id": lid, "paper_review": {"paper_id": "p1", "full_text": self.review}}
            return 201, {"lease_id": lid, "item": {"kind": "reference", "text": TEXT}}
        if path.endswith("/release"):
            self.open.remove(path.split("/")[3])
            return 200, {}
        raise AssertionError("unexpected call " + path)

    def helper(self, args):
        if self.helper_out:
            return self.helper_out
        self.posts += 1
        with open(args[3]) as h:
            lid = json.load(h)["lease_id"]
        if self.status == 201:
            self.open.remove(lid)
        if self.status:
            with open(os.path.join(self.d, "items", lid + ".result.json"), "w") as h:
                json.dump({"status": self.status, "accepted": self.status == 201, "submission_id": "r-" + lid}, h)
        return str(self.status)


class Hosted(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.fake, self.now = Fake(self.d), 1000.0
        self.c = C.Coordinator(self.d, self.fake.api, self.fake.helper, lambda: self.now, lambda: b"spec")

    def start(self, **kw):
        args = dict(total_slots=4, occupied=0, ready=["w1", "w2", "w3"], model="m", effort="e",
                    reported_model="m", reported_effort="e")
        args.update(kw)
        return self.c.preflight(**args)

    def body(self, lease_id):
        p = os.path.join(self.d, "body.json")
        with open(p, "w") as h:
            json.dump({"lease_id": lease_id, "extraction": {"check": "reference"}}, h)
        return p

    def locked(self):
        return os.path.exists(os.path.join(self.d, "run.lock"))

    def refused(self, fn, text):
        with self.assertRaisesRegex(C.Refused, text):
            fn()

    def test_pool_follows_discovered_capacity(self):
        ready = [f"w{i}" for i in range(9)]
        self.assertEqual([len(x) for x in C.plan_pool(4, 0, ready)], [3, 0])
        self.assertEqual([len(x) for x in C.plan_pool(8, 0, ready)], [5, 2])
        self.assertEqual([len(x) for x in C.plan_pool(8, 3, ready)], [4, 0])

    def test_happy_path_one_post_and_rotation(self):
        self.start()
        workers = []
        for _ in range(3):
            a = self.c.acquire()
            workers.append(a["worker"])
            self.refused(self.c.acquire, "already outstanding")
            self.assertTrue(self.c.submit(self.body(a["lease_id"]))["sent"])
        self.assertEqual(workers, ["w1", "w2", "w3"])
        self.assertEqual(self.fake.posts, 3)
        out = self.c.drain()
        self.assertEqual((out["outstanding"], out["report"]["accepted"], len(out["report"]["receipts"])), (0, 3, 3))
        self.assertFalse(self.locked())

    def test_read_only_workspace(self):
        with mock.patch("builtins.open", side_effect=PermissionError):
            self.refused(self.start, "not writable")
        self.assertEqual(self.fake.calls, [])

    def test_unavailable_workers(self):
        self.refused(lambda: self.start(ready=[]), "no worker")
        self.refused(lambda: self.start(total_slots=4, occupied=3), "no worker")

    def test_model_mismatch(self):
        self.refused(lambda: self.start(reported_effort="low"), "configured")

    def test_foreign_lease_is_left_alone_and_start_rolls_back(self):
        self.fake.open = ["someone-else"]
        self.refused(self.start, "from elsewhere")
        self.assertFalse(self.locked())
        self.assertEqual(self.fake.open, ["someone-else"])
        self.assertFalse(any(p.endswith("/release") for _, p in self.fake.calls))

    def test_second_run_is_locked_out(self):
        self.start()
        self.refused(self.start, "run.lock")
        self.assertTrue(self.locked())

    def test_denied_acquisition_is_not_retried(self):
        self.start()
        self.fake.lease_status = 429
        self.refused(self.c.acquire, "not retrying")
        self.refused(self.c.acquire, "no further acquisition")
        self.assertEqual(sum(p.startswith("/api/assignments?") for _, p in self.fake.calls), 1)

    def test_malformed_evidence(self):
        self.start()
        lid = self.c.acquire()["lease_id"]
        good = {"lease_id": lid, "worker": "w1", "source": "item", "revision": "1", "quote": "A title", "finding": "ok"}
        for bad in (None, [], {}, dict(good, quote=""), dict(good, revision=2), dict(good, quote="not there"),
                    dict(good, lease_id="other")):
            with self.assertRaises(C.Refused):
                self.c.evidence(bad)
        key = self.c.evidence(good)["cached"]
        self.c.evidence(dict(good, finding="changed"))
        with open(os.path.join(self.d, "cache", key + ".json")) as h:
            self.assertEqual(json.load(h)["finding"], "ok")

    def test_ambiguous_submission_is_never_resent(self):
        self.start()
        lid = self.c.acquire()["lease_id"]
        self.fake.status = 0
        self.assertEqual(self.c.submit(self.body(lid))["sent"], "unknown")
        self.refused(lambda: self.c.submit(self.body(lid)), "never send it again")
        self.refused(self.c.acquire, "no further acquisition")
        self.assertEqual(self.c.drain()["outstanding"], 1)    # too soon: the call may still land
        self.assertTrue(self.locked())
        self.now += C.SETTLE_SECONDS
        self.assertEqual(self.c.drain()["outstanding"], 0)
        self.assertEqual(self.fake.posts, 1)

    def test_ambiguous_then_gone_is_reported_unconfirmed(self):
        self.start()
        lid = self.c.acquire()["lease_id"]
        self.fake.status = 503
        self.c.submit(self.body(lid))
        self.fake.open = []
        self.assertEqual(self.c.drain()["report"]["unconfirmed"], [lid])

    def test_denied_submission_is_not_resent(self):
        self.start()
        lid = self.c.acquire()["lease_id"]
        self.fake.status = 422
        self.assertFalse(self.c.submit(self.body(lid))["accepted"])
        self.refused(lambda: self.c.submit(self.body(lid)), "never send it again")
        self.assertEqual(self.c.drain()["outstanding"], 0)
        self.assertEqual(self.fake.posts, 1)

    def test_lead_is_the_fourth_contributor(self):
        out = self.start()
        self.assertEqual(out["contributors"], ["lead", "w1", "w2", "w3"])
        self.assertEqual(out["review_worker"], "w3")
        a = self.c.acquire()
        self.assertEqual(a["verify_with"], out["contributors"])
        self.assertNotEqual(a["worker"], "lead")

    def test_screening_hints_never_release(self):
        self.assertEqual(C.screen({"kind": "reference", "text": TEXT.replace("A title", "A much longer title here")}), [])
        self.assertIn("no title", C.screen({"kind": "reference", "text": "Smith, A. J. 12, 3 (2020)."})[0])
        self.assertIn("cut off", C.screen({"kind": "table", "text": "Total 4,"})[0])

    def test_cache_stage_times_utilisation_and_causes(self):
        self.start()
        lid = self.c.acquire()["lease_id"]
        self.c.stage("retrieval")
        self.now += 6
        record = {"lease_id": lid, "worker": "lead", "source": "doi:10.1/x", "revision": "1", "quote": "A title",
                  "finding": "matches", "seconds": 3}
        self.c.evidence(record)
        with self.assertRaises(C.Refused):
            self.c.evidence(dict(record, worker="stranger"))
        with self.assertRaises(C.Refused):
            self.c.evidence(dict(record, finding="x" * 2000))
        self.assertEqual(self.c.cached("doi:10.1/x", "1")[0]["finding"], "matches")
        self.assertEqual(self.c.cached("doi:10.1/x", "2"), [])
        self.c.stage("validation")
        self.now += 4
        self.refused(lambda: self.c.release("skip", "too hard"), "say why")
        self.c.release("skip", "source_throttled")
        b = self.c.acquire()["lease_id"]
        self.now += 50
        self.c.submit(self.body(b))
        r = self.c.drain()["report"]
        self.assertEqual((r["stage_median_seconds"]["retrieval"], r["stage_median_seconds"]["validation"]), (6, 4))
        self.assertEqual(r["utilisation"]["lead"], 0.05)
        self.assertEqual((r["bottlenecks"]["source_throttled"], r["bottlenecks"]["missing_title"]), (1, 0))
        self.assertEqual((r["median_reference_seconds"], r["accepted_per_minute"]), (50, 1.0))

    def test_failed_preflight_leaves_no_report(self):
        self.fake.me_status = 401
        self.refused(self.start, "authentication expired")
        self.assertFalse(self.locked())
        self.refused(self.c.report, "no run has started")

    def test_local_guard_refusal_can_be_fixed_and_sent(self):
        self.start()
        lid = self.c.acquire()["lease_id"]
        self.fake.helper_out = "NOT SENT: fix the note"
        self.assertFalse(self.c.submit(self.body(lid))["sent"])
        self.fake.helper_out = None
        self.assertTrue(self.c.submit(self.body(lid))["sent"])

    def test_expired_auth(self):
        self.start()
        self.fake.me_status = 401
        self.refused(self.c.acquire, "authentication expired")
        self.refused(self.c.acquire, "no further acquisition")

    def test_deadline_drain(self):
        self.start()
        lid = self.c.acquire()["lease_id"]
        self.now += 29 * 60
        self.refused(lambda: self.c.submit(self.body(lid)), "hard stop")
        out = self.c.drain()
        self.assertEqual((out["outstanding"], out["report"]["releases"], self.fake.open), (0, 1, []))
        self.assertEqual(self.fake.posts, 0)

    def test_no_acquisition_after_minute_24(self):
        self.start()
        self.now += 24 * 60
        self.refused(self.c.acquire, "window closed")

    def test_unusable_review_falls_back_to_layer_1(self):
        self.fake.review = "abstract only"
        self.start(review_worker="w1")
        self.assertIn("skipped", self.c.acquire())
        self.assertEqual(self.fake.open, [])
        self.assertEqual(self.c.acquire()["kind"], "reference")

    def test_low_accuracy_stops(self):
        self.fake.accuracy = 0.9
        self.refused(self.start, "test_accuracy")
        self.assertFalse(self.locked())


class SinglePost(unittest.TestCase):
    """w.py itself sends once in hosted mode, even when the server says to retry."""
    def test_one_post_on_503(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        for f in ("w.py", "speed.py"):
            shutil.copy(os.path.join(WORK, f), d)
        shutil.copytree(os.path.join(WORK, "tools"), os.path.join(d, "tools"))
        with open(os.path.join(d, "pp.py"), "w") as h:
            h.write("D=%r\ndef call(m,p,b=None):\n    open(D+'/calls','a').write(p+'\\n'); return 503,{'error':'unavailable'}\n" % d)
        os.makedirs(os.path.join(d, "items"))
        with open(os.path.join(d, "items", "x.lease.json"), "w") as h:
            json.dump({"item": {"text": TEXT, "kind": "statistic"}}, h)
        with open(os.path.join(d, "body.json"), "w") as h:
            json.dump({"lease_id": "x", "label": "not_applicable", "quote": "A title",
                       "extraction": {"check": "not_applicable"}}, h)
        env = dict(os.environ, PP_SINGLE_POST="1", HOME=d)
        subprocess.run([sys.executable, "w.py", "submit", "w1", "m", "body.json"], cwd=d, env=env, check=True,
                       capture_output=True, timeout=60)
        with open(os.path.join(d, "calls")) as h:
            self.assertEqual(h.read().split(), ["/api/submissions"])
        with open(os.path.join(d, "items", "x.result.json")) as h:
            self.assertEqual(json.load(h)["status"], 503)


if __name__ == "__main__":
    unittest.main()
