"""Legacy phase-7b helper: copy PDF/MD assets into data/library and
data/mineru for every paper (pure disk mirror, no DB row changes).

Kept for manual use only.  It now runs inside the shared bootstrap context
(OS write lock + single Database) and closes everything on exit.  For the
schema v1 -> v2 migration use `python -m lithub migrate --check|--apply`.
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")


def main() -> int:
    from lithub.config import default_root
    from lithub.core.bootstrap import bootstrap as core_bootstrap
    from lithub.managed_v2 import migrate_all, library_root, mineru_root

    ctx = core_bootstrap(default_root(), mode="write", command="migrate_v2",
                         activate=False, allow_real_data=True)
    try:
        cfg, db = ctx.cfg, ctx.db
        print(f"root: {cfg.root}")
        print(f"db: {cfg.db_path()}")
        papers = db.list_papers()
        print(f"papers: {len(papers)}")

        lib = library_root(cfg)
        mn = mineru_root(cfg)
        lib.mkdir(parents=True, exist_ok=True)
        mn.mkdir(parents=True, exist_ok=True)

        print("\n== running migrate_all ==")
        t0 = time.time()
        result = migrate_all(cfg, db)
        elapsed = time.time() - t0
        print(f"done in {elapsed:.0f}s")
        for k, v in result.items():
            if k == "no_pdf_papers":
                print(f"  {k}: {len(v)} papers")
            elif k == "errors":
                print(f"  {k}: {len(v)}")
                for e in v[:3]:
                    print(f"    {e}")
            else:
                print(f"  {k}: {v}")

        lib_files = list(lib.glob("*.pdf"))
        mn_files = list(mn.glob("*.md"))
        lib_size = sum(f.stat().st_size for f in lib_files)
        mn_size = sum(f.stat().st_size for f in mn_files)
        print(f"\ndata/library: {len(lib_files)} PDFs, {lib_size/1e6:.1f} MB")
        print(f"data/mineru: {len(mn_files)} MDs, {mn_size/1e6:.1f} MB")
        longest = max((len(f.name) for f in lib_files), default=0)
        print(f"longest PDF filename: {longest} chars")
        print("\nMIGRATION DONE")
        return 0
    finally:
        ctx.close()


if __name__ == "__main__":
    raise SystemExit(main())
