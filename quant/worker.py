"""Run one bounded Python worker and measure its own resident high-water mark."""
import json
import os
import resource
import runpy
import sys
import threading

def main():
    budget = int(sys.argv[1]) * 1024**3
    module = sys.argv[2]
    if module not in ("quant","quant.jobs"):
        raise ValueError("unsupported worker")
    sys.argv = [module,*sys.argv[3:]]
    done = threading.Event()
    def sample():
        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return usage if sys.platform=="darwin" else usage*1024
    def guard():
        while not done.wait(0.2):
            if sample()>budget:
                os.write(2,b"Worker exceeded its resident memory budget\n")
                os._exit(75)
    threading.Thread(target=guard,daemon=True).start()
    try:
        runpy.run_module(module,run_name="__main__",alter_sys=True)
    finally:
        done.set()
        peak = sample()
        print(json.dumps({"peak_rss_bytes":peak,"budget_bytes":budget}),flush=True)
        if peak>budget:
            raise SystemExit(75)

if __name__=="__main__":
    main()
