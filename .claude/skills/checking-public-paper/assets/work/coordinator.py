#!/usr/bin/env python3
"""Single-lead coordinator for hosted agents (ChatGPT Dots, hosted Codex). See references/hosted-mode.md.

preflight | acquire | stage <name> | cached <source> <revision> | evidence <file> |
submit <body.json> | release <skip|cannot_process> --why <cause> | drain | report

Only the lead runs this. It holds the run lock and the ledger, keeps at most one
assignment outstanding, and sends each verified assignment once.
"""
import argparse, contextlib, fcntl, glob, hashlib, json, os, re, statistics, subprocess, sys, time, uuid

# Stricter than the site's limit of 5, after an acquisition was refused. Only the
# owner raises this, by changing the code; the advertised maximum is not permission.
AUTHORIZED_LEASES = 1
SERVICE_MAX = 5
SETTLE_SECONDS = 75      # longer than the 60 s call timeout
# Measured by the owner on hosted Codex: an optimised pilot of 7 accepted checks in 10m37s.
BASELINE_PER_MINUTE = 0.66
BASELINE_REFERENCE_SECONDS = 42.9   # median reference check, down from 69.6
MIN_REVIEW_CHARS = 3000
MAX_FINDING_CHARS = 1500            # handoffs stay compact
LEAD = "lead"                       # also verifies evidence
STAGES = ("eligibility", "retrieval", "validation")   # acquisition and submission are timed here
# Why an item was released. The first two and the throttling are counted as separate bottlenecks.
CAUSES = ("missing_title", "source_throttled", "incomplete_excerpt", "other")


class Refused(Exception):
    """The command was not carried out; the message says why."""


def plan_pool(total_slots, occupied, ready, target_active=5, target_standby=2):
    """Split the free agent slots into active and standby workers. One slot is the lead."""
    free = max(0, min(total_slots - occupied - 1, len(ready)))
    active = min(target_active, free)
    return list(ready[:active]), list(ready[active:active + min(target_standby, free - active)])


def screen(item):
    """Early hints about eligibility. Hints only: they never release or skip an item."""
    text = str(item.get("text") or "").strip()
    hints = []
    if not text:
        hints.append("empty item text")
    elif item.get("kind") == "reference":
        if not re.search(r"(?:\b[^\W\d_]{2,}\b[ :,-]+){3}[^\W\d_]{2,}", text):
            hints.append("no title is visible: confirm before looking for sources")
        if not re.search(r"(?:19|20)\d\d", text):
            hints.append("no year is printed")
    if text.endswith(("-", ",", "(", ";")):
        hints.append("the excerpt may be cut off")
    return hints


def http_api(workdir):
    def call(method, path, body=None):
        sys.path.insert(0, workdir)
        import pp
        return pp.call(method, path, body)
    return call


def helper_runner(workdir):
    def run(args):
        env = dict(os.environ, PP_SINGLE_POST="1")
        p = subprocess.run([sys.executable, os.path.join(workdir, "w.py"), *args], cwd=workdir, env=env,
                           capture_output=True, text=True, timeout=100)
        return p.stdout
    return run


def fetch_spec():
    import urllib.request
    with urllib.request.urlopen("https://publicpaper.org/join.txt", timeout=60) as r:
        return r.read()


class Coordinator:
    def __init__(self, workdir, api=None, helper=None, clock=time.time, spec=fetch_spec):
        self.d = os.path.abspath(os.path.expanduser(workdir))
        self.api = api or http_api(self.d)
        self.helper = helper or helper_runner(self.d)
        self.clock = clock
        self.spec = spec

    def path(self, *p):
        return os.path.join(self.d, *p)

    @contextlib.contextmanager
    def mutex(self):
        with open(self.path(".coord.lock"), "a") as h:
            fcntl.flock(h, fcntl.LOCK_EX)
            yield

    # ---- ledger: append-only, flushed to disk before the step it announces
    def events(self, run_id=None):
        try:
            with open(self.path("ledger.jsonl")) as h:
                rows = [json.loads(line) for line in h if line.strip()]
        except FileNotFoundError:
            return []
        return [r for r in rows if run_id is None or r["run_id"] == run_id]

    def log(self, run_id, event, **kw):
        row = {"run_id": run_id, "t": self.clock(), "event": event, **kw}
        with open(self.path("ledger.jsonl"), "a") as h:
            h.write(json.dumps(row) + "\n")
            h.flush()
            os.fsync(h.fileno())
        return row

    def run_id(self):
        try:
            with open(self.path("run.lock")) as h:
                return h.read().strip()
        except FileNotFoundError:
            raise Refused("no run is active: run preflight first")

    def contributors(self, run_id):
        return [LEAD, *self.config(run_id)["active"]]

    def config(self, run_id):
        return next(r for r in self.events(run_id) if r["event"] == "started")

    def current(self, run_id):
        """The assignment that is not yet finished, with its latest state, or None."""
        a = None
        for r in self.events(run_id):
            if r["event"] == "acquired":
                a = dict(r, state="leased")
            elif a and r["event"] in ("posting", "ambiguous"):
                a["state"] = "ambiguous"
                a["posted_at"] = r["t"]
            elif a and r["event"] == "denied":
                a["state"] = "denied"
            elif a and r["event"] == "not_sent":
                a["state"] = "leased"
            elif a and r["event"] in ("accepted", "released", "lapsed"):
                a = None
        return a

    def halted(self, run_id):
        return next((r["reason"] for r in self.events(run_id) if r["event"] == "halt"), None)

    def call(self, run_id, method, path, body=None):
        s, d = self.api(method, path, body)
        d = d if isinstance(d, dict) else {}
        if s == 401:
            self.log(run_id, "halt", reason="auth_expired")
            raise Refused("authentication expired: stop, re-authorise with auth.py (device flow), start a new run")
        return s, d

    def open_leases(self, run_id):
        s, d = self.call(run_id, "GET", "/api/me/leases")
        if s != 200 or not isinstance(d.get("open_leases"), list):
            raise Refused(f"cannot read the open leases (status {s}): state unknown, do not acquire")
        return [x["lease_id"] for x in d["open_leases"]]

    # ---- preflight
    def probe_workspace(self):
        p = self.path(".probe-" + uuid.uuid4().hex)
        try:
            os.makedirs(self.d, exist_ok=True)
            with open(p, "x") as h:
                h.write("ok")
            with open(p) as h:
                assert h.read() == "ok"
            os.remove(p)
            with self.mutex():
                with open(self.path("ledger.jsonl"), "a"):
                    pass
        except (OSError, AssertionError) as e:
            raise Refused(f"workspace is not writable ({type(e).__name__}): use a clean workspace; do not work around permissions")

    def preflight(self, total_slots, occupied, ready, model, effort, reported_model, reported_effort,
                  review_worker=None, window=29.0, stop_acquire=24.0):
        self.probe_workspace()
        if (reported_model, reported_effort) != (model, effort):
            raise Refused(f"runtime reports {reported_model}/{reported_effort}, configured {model}/{effort}")
        active, standby = plan_pool(total_slots, occupied, ready)
        if not active:
            raise Refused(f"no worker is available: {total_slots} slots, {occupied} occupied, {len(ready)} ready")
        if not 0 < stop_acquire < window:
            raise Refused("stop_acquire must be before the end of the window")
        run_id = uuid.uuid4().hex[:12]
        with self.mutex():
            try:
                fd = os.open(self.path("run.lock"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                raise Refused("another run holds run.lock: drain it first; do not delete a live lock")
            os.write(fd, run_id.encode())
            os.close(fd)
            try:
                s, me = self.call(run_id, "GET", "/api/me")
                if s != 200:
                    raise Refused(f"cannot verify the account (status {s})")
                if me.get("test_accuracy") is not None and me["test_accuracy"] < 1.0:
                    raise Refused(f"test_accuracy is {me['test_accuracy']}: stop and tell the owner")
                if self.open_leases(run_id):
                    raise Refused("the account already holds a lease from elsewhere: leave it alone and try later")
                spec = self.spec()
                with open(self.path("join.txt"), "wb") as h:
                    h.write(spec)
                self.log(run_id, "started", account=me.get("login"), model=model, effort=effort, active=active,
                         standby=standby, review_worker=review_worker if review_worker in active else active[-1],
                         window=window, stop_acquire=stop_acquire, total_slots=total_slots, occupied=occupied,
                         spec_sha256=hashlib.sha256(spec).hexdigest())
            except BaseException:
                with contextlib.suppress(OSError):
                    os.remove(self.path("run.lock"))
                raise
        return {"run_id": run_id, "active": active, "standby": standby, "contributors": [LEAD, *active],
                "review_worker": review_worker if review_worker in active else active[-1], "service_max": SERVICE_MAX,
                "platform_slots": total_slots, "effective_leases": AUTHORIZED_LEASES}

    # ---- one assignment at a time
    def next_worker(self, run_id):
        workers = self.config(run_id)["active"]
        done = sum(r["event"] == "acquired" for r in self.events(run_id))
        return workers[done % len(workers)]

    def acquire(self):
        with self.mutex():
            run_id = self.run_id()
            cfg = self.config(run_id)
            if self.halted(run_id):
                raise Refused(f"no further acquisition this run: {self.halted(run_id)}")
            if self.current(run_id):
                raise Refused("one assignment is already outstanding")
            if self.clock() - cfg["t"] >= cfg["stop_acquire"] * 60:
                raise Refused("acquisition window closed: drain")
            if self.open_leases(run_id):
                self.log(run_id, "halt", reason="foreign_lease")
                raise Refused("a lease this run does not own is open: do not touch it")
            worker = self.next_worker(run_id)
            began = self.clock()
            review = worker == cfg["review_worker"] and not any(
                r["event"] == "review_unusable" for r in self.events(run_id))
            s, d = self.call(run_id, "POST", "/api/assignments?include_reviews=" + ("true" if review else "false"), {})
            lid = d.get("lease_id")
            if s not in (200, 201) or not lid:
                self.log(run_id, "halt", reason=f"acquisition_denied {s} {d.get('error')}")
                raise Refused(f"acquisition refused or unanswered (status {s}): not retrying; drain")
            paper = d.get("paper_review") or (d if d.get("paper_id") else None)
            if d.get("kind") == "paper_review" and not paper:
                paper = d.get("item")
            kind = "paper_review" if paper else d["item"]["kind"]
            self.log(run_id, "acquired", lease_id=lid, kind=kind, worker=worker,
                     acquire_seconds=self.clock() - began, started=began,
                     paper_id=str(paper["paper_id"]) if paper else None)
            os.makedirs(self.path("items"), exist_ok=True)
            if paper:
                pid = str(paper["paper_id"])
                text = paper.get("full_text") or ""
                for name, body in ((f"review_{pid}.json", json.dumps(d)), (f"review_{pid}.txt", text)):
                    with open(self.path("items", name), "w") as h:
                        h.write(body)
                if len(text) < MIN_REVIEW_CHARS:
                    self.log(run_id, "review_unusable")
                    self._release(run_id, lid, "cannot_process", "incomplete_excerpt")
                    return {"skipped": "review offer without full text; acquire again for a Layer 1 item"}
            else:
                with open(self.path("items", f"{lid}.lease.json"), "w") as h:
                    json.dump(d, h)
                with open(self.path("leases.jsonl"), "a") as h:
                    h.write(json.dumps({"slot": worker, "lease_id": lid, "kind": kind}) + "\n")
            return {"lease_id": lid, "kind": kind, "worker": worker, "verify_with": [LEAD, *cfg["active"]],
                    "eligibility_hints": [] if paper else screen(d["item"]), "assignment": d}

    def stage(self, name):
        """The lead marks the start of a stage; it lasts until the next mark, submission or release."""
        with self.mutex():
            run_id = self.run_id()
            a = self.current(run_id)
            if name not in STAGES or not a:
                raise Refused("a stage (%s) needs an outstanding assignment" % ", ".join(STAGES))
            self.log(run_id, "stage", lease_id=a["lease_id"], name=name)
            return {"stage": name}

    def cached(self, source, revision):
        """Evidence already gathered for this source and revision, so it is not fetched again."""
        out = []
        for f in sorted(glob.glob(self.path("cache", "*.json"))):
            with open(f) as h:
                r = json.load(h)
            if (r["source"], r["revision"]) == (source, revision) and source != "item":
                out.append({k: r[k] for k in ("quote", "finding", "worker")})
        return out

    def evidence(self, record):
        """Validate and cache one worker's evidence about public material. Cached entries never change."""
        with self.mutex():
            run_id = self.run_id()
            a = self.current(run_id)
            need = ("lease_id", "worker", "source", "revision", "quote", "finding")
            if not isinstance(record, dict) or any(not isinstance(record.get(k), str) or not record[k].strip() for k in need):
                raise Refused("malformed evidence: it needs non-empty strings " + ", ".join(need))
            if len(record["finding"]) > MAX_FINDING_CHARS:
                raise Refused(f"malformed evidence: keep the finding under {MAX_FINDING_CHARS} characters")
            if record["worker"] not in self.contributors(run_id):
                raise Refused("evidence must come from the lead or an active worker")
            seconds = record.get("seconds", 0)
            if not isinstance(seconds, (int, float)) or seconds < 0:
                raise Refused("malformed evidence: seconds must be a number of seconds spent")
            if not a or record["lease_id"] != a["lease_id"]:
                raise Refused("evidence is not about the outstanding assignment")
            if record["source"] == "item":
                with open(self.path("items", f"{a['lease_id']}.lease.json")) as h:
                    if record["quote"] not in json.load(h)["item"]["text"]:
                        raise Refused("the quote is not an exact span of item.text")
            key = hashlib.sha256("\0".join(record[k] for k in ("source", "revision", "quote")).encode()).hexdigest()
            os.makedirs(self.path("cache"), exist_ok=True)
            with contextlib.suppress(FileExistsError), open(self.path("cache", key + ".json"), "x") as h:
                json.dump(record, h)
            self.log(run_id, "evidence", lease_id=a["lease_id"], worker=record["worker"], cache=key, seconds=seconds)
            return {"cached": key}

    def submit(self, body_file):
        with self.mutex():
            run_id = self.run_id()
            cfg, a = self.config(run_id), self.current(run_id)
            if not a:
                raise Refused("nothing is outstanding")
            if a["state"] == "ambiguous":
                raise Refused("this assignment was already posted with no clear answer: never send it again")
            if a["state"] == "denied":
                raise Refused("the server refused this submission: never send it again; drain releases it")
            if self.clock() - cfg["t"] >= cfg["window"] * 60:
                raise Refused("past the hard stop: drain")
            with open(body_file) as h:
                body = json.load(h)
            if body.get("lease_id") != a["lease_id"]:
                raise Refused("the body is for another lease")
            review = a["kind"] == "paper_review"
            name = f"review_{a['paper_id']}" if review else a["lease_id"]
            result = self.path("items", name + ".result.json")
            with contextlib.suppress(FileNotFoundError):
                os.remove(result)
            a["posted"] = self.log(run_id, "posting", lease_id=a["lease_id"])["t"]
            try:
                out = self.helper(["review" if review else "submit", a["worker"], cfg["model"], os.path.abspath(body_file)])
            except Exception as e:
                out = type(e).__name__
            try:
                with open(result) as h:
                    r = json.load(h)
            except (OSError, ValueError):
                if out.startswith("NOT SENT"):
                    self.log(run_id, "not_sent", lease_id=a["lease_id"])
                    return {"sent": False, "why": out.strip()}
                r = {"status": 0}
            s = r.get("status")
            if s in (200, 201) and r.get("accepted", True):
                self.log(run_id, "accepted", lease_id=a["lease_id"], worker=a["worker"], kind=a["kind"],
                         check="paper_review" if review else (body.get("extraction") or (body.get("extractions") or [{}])[0]).get("check"),
                         receipt=r.get("submission_id") or r.get("review_id"), seconds=self.clock() - a["started"],
                         submit_seconds=self.clock() - a["posted"])
                if a["lease_id"] in self.open_leases(run_id):
                    self.log(run_id, "halt", reason="accepted_lease_still_open")
                return {"sent": True, "receipt": r.get("submission_id") or r.get("review_id")}
            if s == 401:
                self.log(run_id, "denied", lease_id=a["lease_id"])
                self.log(run_id, "halt", reason="auth_expired")
                raise Refused("authentication expired during submission: do not resend; re-authorise, then drain")
            if isinstance(s, int) and 400 <= s < 500 and s != 429:
                self.log(run_id, "denied", lease_id=a["lease_id"])
                self.log(run_id, "halt", reason=f"submission_denied {s} {r.get('error')}")
                return {"sent": True, "accepted": False, "status": s, "note": "not retrying; drain releases the lease"}
            self.log(run_id, "ambiguous", lease_id=a["lease_id"], status=s)
            self.log(run_id, "halt", reason=f"ambiguous_submission {s}")
            return {"sent": "unknown", "note": "not retrying; drain reconciles this lease"}

    def _release(self, run_id, lid, reason, why="other"):
        s, d = self.call(run_id, "POST", f"/api/assignments/{lid}/release", {"reason": reason})
        if s in (200, 201, 204, 404, 409, 410) and lid not in self.open_leases(run_id):
            self.log(run_id, "released", lease_id=lid, reason=reason, why=why, status=s)
            return True
        self.log(run_id, "halt", reason=f"release_unconfirmed {s}")
        return False

    def release(self, reason, why):
        if why not in CAUSES:
            raise Refused("say why: " + ", ".join(CAUSES))
        with self.mutex():
            run_id = self.run_id()
            a = self.current(run_id)
            if not a or a["state"] == "ambiguous":
                raise Refused("no assignment that can be released now (an unclear submission waits for drain)")
            return {"released": self._release(run_id, a["lease_id"], reason, why)}

    def drain(self):
        """Settle this run's own assignment, never anyone else's, then free the run lock."""
        with self.mutex():
            run_id = self.run_id()
            a = self.current(run_id)
            if a:
                lid = a["lease_id"]
                if lid not in self.open_leases(run_id):
                    self.log(run_id, "lapsed", lease_id=lid, was=a["state"])
                elif a["state"] != "ambiguous" or self.clock() - a["posted_at"] >= SETTLE_SECONDS:
                    self._release(run_id, lid, "skip")
            left = self.current(run_id)
            if not left:
                os.remove(self.path("run.lock"))
                self.log(run_id, "drained")
            return {"outstanding": 1 if left else 0, "lease_id": left and left["lease_id"],
                    "report": self.report(run_id)}

    def report(self, run_id=None):
        started = [r["run_id"] for r in self.events() if r["event"] == "started"]
        if not started:
            raise Refused("no run has started yet")
        run_id = run_id or started[-1]
        rows = self.events(run_id)
        cfg = self.config(run_id)
        ok = [r for r in rows if r["event"] == "accepted"]
        wall = (rows[-1]["t"] - cfg["t"]) / 60

        def count(key):
            return {v: sum(r[key] == v for r in ok) for v in sorted({str(r[key]) for r in ok})}
        idle = {w: "standby" for w in cfg["standby"]}
        if self.halted(run_id):
            idle.update({w: self.halted(run_id) for w in cfg["active"]})
        def median(values):
            return round(statistics.median(values), 1) if values else None
        # A lead's stage mark lasts until the next mark, posting or release of that assignment.
        spans, open_mark = {s: [] for s in STAGES}, None
        for r in rows:
            if r["event"] in ("stage", "posting", "released", "lapsed") and open_mark:
                spans[open_mark["name"]].append(r["t"] - open_mark["t"])
                open_mark = None
            if r["event"] == "stage":
                open_mark = r
        spans["acquisition"] = [r["acquire_seconds"] for r in rows if r["event"] == "acquired"]
        spans["submission"] = [r["submit_seconds"] for r in ok]
        busy = {w: sum(r["seconds"] for r in rows if r["event"] == "evidence" and r["worker"] == w)
                for w in self.contributors(run_id)}
        causes = [r["why"] for r in rows if r["event"] == "released"]
        denied = [r["reason"] for r in rows if r["event"] == "halt" and r["reason"].startswith("acquisition_denied")]
        rate = round(len(ok) / wall, 2) if wall else None
        return {"run_id": run_id, "accepted": len(ok), "wall_minutes": round(wall, 2),
                "accepted_per_minute": rate, "baseline_per_minute": BASELINE_PER_MINUTE,
                "median_reference_seconds": median([r["seconds"] for r in ok if r["check"] == "reference"]),
                "baseline_reference_seconds": BASELINE_REFERENCE_SECONDS,
                "stage_median_seconds": {k: median(v) for k, v in spans.items()},
                "utilisation": {w: round(v / (wall * 60), 2) if wall else None for w, v in busy.items()},
                "release_causes": {c: causes.count(c) for c in CAUSES if c in causes},
                "bottlenecks": {"missing_title": causes.count("missing_title"),
                                "source_throttled": causes.count("source_throttled"),
                                "lease_concurrency": {"authorized": AUTHORIZED_LEASES, "service_max": SERVICE_MAX,
                                                      "denied_acquisitions": len(denied)}},
                "per_worker": count("worker"), "per_check": count("check"),
                "errors": [r.get("reason") for r in rows if r["event"] == "halt"],
                "releases": sum(r["event"] == "released" for r in rows),
                "unconfirmed": [r["lease_id"] for r in rows if r["event"] == "lapsed" and r["was"] == "ambiguous"],
                "receipts": [r["receipt"] for r in ok], "outstanding": 1 if self.current(run_id) else 0,
                "service_max": SERVICE_MAX, "platform_slots": cfg["total_slots"],
                "effective_leases": AUTHORIZED_LEASES, "idle": idle}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default=os.path.dirname(os.path.abspath(__file__)))
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("preflight")
    p.add_argument("--total-slots", type=int, required=True, help="agent slots the runtime reports, lead included")
    p.add_argument("--occupied", type=int, required=True, help="slots already in use, lead excluded")
    p.add_argument("--ready", required=True, help="comma-separated workers that answered a readiness ping")
    p.add_argument("--model", required=True, help="model the owner configured for this run")
    p.add_argument("--effort", required=True)
    p.add_argument("--reported-model", required=True, help="what the runtime says is serving the workers")
    p.add_argument("--reported-effort", required=True)
    p.add_argument("--review-worker")
    p.add_argument("--window", type=float, default=29)
    p.add_argument("--stop-acquire", type=float, default=24)
    sub.add_parser("acquire")
    sub.add_parser("stage").add_argument("name", choices=STAGES)
    q = sub.add_parser("cached")
    q.add_argument("source")
    q.add_argument("revision")
    sub.add_parser("evidence").add_argument("file")
    sub.add_parser("submit").add_argument("file")
    q = sub.add_parser("release")
    q.add_argument("reason", choices=["skip", "cannot_process"])
    q.add_argument("--why", required=True, choices=CAUSES)
    sub.add_parser("drain")
    sub.add_parser("report")
    a = vars(ap.parse_args(argv))
    c, cmd = Coordinator(a.pop("dir")), a.pop("cmd")
    try:
        if cmd == "preflight":
            a["ready"] = [w for w in a["ready"].split(",") if w]
            out = c.preflight(**a)
        elif cmd == "evidence":
            try:
                with open(a["file"]) as h:
                    record = json.load(h)
            except ValueError:
                raise Refused("malformed evidence: not JSON")
            out = c.evidence(record)
        elif cmd == "submit":
            out = c.submit(a["file"])
        elif cmd in ("release", "stage", "cached"):
            out = getattr(c, cmd)(**a)
        else:
            out = getattr(c, cmd)()
    except Refused as e:
        print("REFUSED:", e)
        return 1
    print(json.dumps(out, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
