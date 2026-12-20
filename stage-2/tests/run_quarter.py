"""Play a generated quarter of the harness simulator against a running service and audit it.
usage: run_quarter.py <base-url> <seed> small|large [stage]   (EXPOSURE_TEST_DIR = the harness
challenges/exposure/test folder; needs httpx)"""
import os, sys, time
sys.path.insert(0, os.environ["EXPOSURE_TEST_DIR"])
base, seed, size = sys.argv[1], int(sys.argv[2]), sys.argv[3]
stage = int(sys.argv[4]) if len(sys.argv) > 4 else 2
w = __import__(f"world_{stage}")
kw = w.largest() if size == "large" else {}
q = w.make_quarter(seed, **kw)
svc = w.Http(base)
t = time.time()
played = w.World(q, svc, stage)
played.play()
w.audit(played)
print("seed", seed, "loss", played.result.loss, "calls", svc.calls, "slowest", round(svc.slowest, 3),
      "secs", round(time.time() - t, 1))
