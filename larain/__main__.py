"""Entry points.

  python -m larain                      run the dashboard (with background collector)
  python -m larain --no-collector       run the dashboard without collecting
  python -m larain collect --once       one collector cycle (used by the Windows scheduled task)
"""
import argparse
import os
import webbrowser

from . import config


def main():
    ap = argparse.ArgumentParser(description="LA County storm event dashboard")
    sub = ap.add_subparsers(dest="cmd")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--no-collector", action="store_true")
    c = sub.add_parser("collect", help="run the collector without the web app")
    c.add_argument("--once", action="store_true", help="run a single cycle and exit")
    c.add_argument("--budget", type=float, default=600, help="seconds of detailed pulls per cycle")
    s = sub.add_parser("sweep", help="GitHub version: polite collection into the repo archive (data/)")
    s.add_argument("--force", action="store_true", help="pull every gauge regardless of cadence")
    b = sub.add_parser("build", help="GitHub version: build the static site + data files")
    b.add_argument("--out", default="_site")
    b.add_argument("--web", default="web")
    sub.add_parser("seed", help="one-off: export the local SQLite archive into the repo archive")
    sub.add_parser("afd-backfill", help="one-off: save NWS discussions for every archived storm (Iowa State archive)")
    a = ap.parse_args()
    for d in (config.CACHE, config.SNAPSHOTS):
        d.mkdir(parents=True, exist_ok=True)

    if a.cmd == "sweep":
        from . import sweep
        r = sweep.run(force=a.force)
        print(r)
        sweep.write_github_output(new_rows=r["new_rows"], mode=r["mode"], publish=str(r["publish"]).lower())
        return
    if a.cmd == "build":
        from . import static_build
        print(static_build.build(a.out, a.web))
        return
    if a.cmd == "afd-backfill":
        from . import afd, static_build
        print(afd.backfill(static_build.archive_storms()))
        return
    if a.cmd == "seed":
        from . import seed
        print(seed.run())
        return

    if a.cmd == "collect":
        from .collector import Collector, seed_from_json_cache
        from . import store
        col = Collector(owner="scheduled-task" if a.once else None)
        seed_from_json_cache()
        if a.once:
            st = col.cycle(a.budget)
            store.release_lease(col.owner)
            print({k: st[k] for k in ("status", "due_last_cycle", "pulled_last_cycle", "errors_last_cycle")})
        else:
            col.run_forever()
        return

    import uvicorn
    if a.no_collector:
        os.environ["LARAIN_NO_COLLECTOR"] = "1"
    if not a.no_browser:
        webbrowser.open(f"http://127.0.0.1:{a.port}/")
    uvicorn.run("larain.app:app", host="127.0.0.1", port=a.port, log_level="info")


if __name__ == "__main__":
    main()
