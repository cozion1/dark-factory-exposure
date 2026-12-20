"""Play a generated quarter of the harness simulator against a running service and audit it.
usage: run_quarter.py <base-url> <seed> small|large [stage [profile]]   (EXPOSURE_TEST_DIR = the harness
challenges/exposure/test folder; needs httpx)"""
import os, sys, time
sys.path.insert(0, os.environ["EXPOSURE_TEST_DIR"])
base, seed, size = sys.argv[1], int(sys.argv[2]), sys.argv[3]
stage = int(sys.argv[4]) if len(sys.argv) > 4 else 2
w = __import__(f"world_{stage}")
kw = w.largest() if size == "large" else {}
if len(sys.argv) > 5:
    kw["profile"] = sys.argv[5]
if size == "large" and len(sys.argv) > 5:
    kw = {**w.largest(sys.argv[5]), "profile": sys.argv[5]}
q = w.make_quarter(seed, **kw)
svc = w.Http(base, float(os.environ.get("LIMIT", "1")))
t = time.time()
played = w.World(q, svc, stage)
played.play()
w.audit(played)
print("seed", seed, "loss", played.result.loss, "calls", svc.calls, "slowest", round(svc.slowest, 3),
      "secs", round(time.time() - t, 1))
