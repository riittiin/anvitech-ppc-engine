"""Plan-identity probe for "Customer wants it later": with no start_from anywhere,
is the schedule byte-identical on the base commit and on the feature branch?

Copies a store into a scratch dir (the source is never written), drives the REAL API
(TestClient on api.main) at a fixed IST clock (29-11-2026 07:00), and prints one hash
per stage of the schedule /run built (batch, step, machine, operator, every per-shift
operator segment, start, end, qty, SO refs per entry). Run from the repo root of the
commit under test. Stages: (1) clean first /run; (2) after 3 punches (first routing
step of 3 orders, through POST /actuals on the planned machine and operator), then
/run; (3) after 3 more punches, /run; (4) POST /optimize/done (repair, computes the
frozen set from the punches), /run. Plan cache cleared before every /run.

Usage: python -B plan_hash.py <store_dir>
"""
import hashlib, json, os, shutil, sys, tempfile
from datetime import datetime

SRC = sys.argv[1]
work = tempfile.mkdtemp(prefix="later-hash-")
shutil.copytree(SRC, os.path.join(work, "s"))
for k in ("MONGODB_URI", "UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN",
          "GITHUB_DISPATCH_TOKEN", "OPTIMIZE_WORKER_SECRET"):
    os.environ.pop(k, None)
ADMIN = ("verify-admin", "verify-admin-pw-" + os.urandom(4).hex())
os.environ.update(DEFAULT_SCHEDULER="new", AUTO_OPTIMIZE="0", STORE_DIR=os.path.join(work, "s"),
                  ADMIN_USERNAME=ADMIN[0], ADMIN_PASSWORD=ADMIN[1])
sys.path.insert(0, os.getcwd())
from fastapi.testclient import TestClient  # noqa: E402
from api import main as m  # noqa: E402

m._ist_now = lambda: datetime(2026, 11, 29, 7, 0)
c = TestClient(m.app)
assert c.post("/login", data={"username": ADMIN[0], "password": ADMIN[1]},
              follow_redirects=False).status_code == 303


def run():
    m._PLAN_CACHE["key"] = None
    m._PLAN_CACHE["result"] = None
    r = c.post("/run", json={})
    assert r.status_code == 200, r.text[:300]
    sched = m._PLAN_CACHE["artifacts"]["plan_run"].schedule
    rows = sorted(json.dumps([e.batch_id, e.process_seq, e.machine, e.operator,
                              [[s.isoformat(), t.isoformat(), o] for s, t, o in (e.op_segments or [])],
                              e.start.isoformat(), e.end.isoformat(), float(e.qty),
                              sorted(e.so_refs)], default=str) for e in sched)
    return hashlib.sha256("\n".join(rows).encode()).hexdigest()[:16], len(sched), sched


def punch_round(sched, skip, n=3):
    first = {}
    for e in sched:
        if e.machine in ("OS / Outsourced", "Off-machine") or not e.operator:
            continue
        for so in e.so_refs:
            k = (so, e.item_code)
            if k in skip:
                continue
            if k not in first or e.process_seq < first[k].process_seq:
                first[k] = e
    done = []
    for k in sorted(first):
        e = first[k]
        if e.process_seq != min(p.seq for p in m._current_masters().routings[e.item_code].processes):
            continue
        r = c.post("/actuals", json={
            "so_no": k[0], "item_code": k[1], "entry_date": "2026-11-29", "shift": "1st shift",
            "process": e.process_name, "operator": e.operator, "qty_produced": 1,
            "machine": e.machine, "shift_minutes": 630})
        assert r.status_code == 200, (k, r.text[:300])
        done.append(k)
        if len(done) == n:
            break
    return done


out = []
h, n, s = run(); out.append(("clean /run", h, n))
p1 = punch_round(s, set())
h, n, s = run(); out.append(("after 3 punches", h, n))
p2 = punch_round(s, set(p1))
h, n, s = run(); out.append(("after 6 punches", h, n))
r = c.post("/optimize/done"); assert r.status_code == 200, r.text[:300]
import engine.book_store as bs
fz = len(bs.load_frozen_ops() or [])
h, n, s = run(); out.append(("after Done (frozen=%d)" % fz, h, n))
print(json.dumps({"stages": out, "punched": len(p1 + p2)}))
shutil.rmtree(work, ignore_errors=True)
