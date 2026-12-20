import sys, time
sys.path.insert(0, r"C:\df\starfield-buildathon-2026\challenges\exposure\test")
import world_1 as w
base, seed, size = sys.argv[1], int(sys.argv[2]), sys.argv[3]
kw = w.largest() if size == "large" else {}
q = w.make_quarter(seed, **kw)
svc = w.Http(base)
t = time.time()
played = w.World(q, svc, 1)
played.play()
w.audit(played)
print("seed", seed, "loss", played.result.loss, "calls", svc.calls, "slowest", round(svc.slowest,3), "secs", round(time.time()-t,1))
