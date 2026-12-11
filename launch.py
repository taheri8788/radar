# -*- coding: utf-8 -*-
import importlib.util, os, sys, traceback

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, here)
spec = importlib.util.spec_from_file_location("run_mod", os.path.join(here, "run.py"))
m = importlib.util.module_from_spec(spec)
sys.modules["run_mod"] = m
spec.loader.exec_module(m)
for name in ("ai", "more", "signals", "trade", "levels", "twin", "arz", "extra"):
    try:
        mod = __import__(name)
        mod.install(m.__dict__)
    except Exception:
        traceback.print_exc()
m.main()
