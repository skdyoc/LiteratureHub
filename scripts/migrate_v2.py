"""Phase-7b: run full migration on shared workspace (library5.db, 146 papers)."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

from lithub.config import Config
from lithub.db import Database
from lithub.managed_v2 import migrate_all, library_root, mineru_root

cfg = Config.load()
print(f"root: {cfg.root}")
print(f"db: {cfg.db_path()}")

db = Database(cfg.db_path())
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

# disk stats
lib_files = list(lib.glob("*.pdf"))
mn_files = list(mn.glob("*.md"))
lib_size = sum(f.stat().st_size for f in lib_files)
mn_size = sum(f.stat().st_size for f in mn_files)
print(f"\ndata/library: {len(lib_files)} PDFs, {lib_size/1e6:.1f} MB")
print(f"data/mineru: {len(mn_files)} MDs, {mn_size/1e6:.1f} MB")

# longest filename check
longest = max((len(f.name) for f in lib_files), default=0)
print(f"longest PDF filename: {longest} chars")

# sample filenames
print("\nsample PDF filenames (first 5):")
for f in sorted(lib_files)[:5]:
    print(f"  {f.name[:80]}")

db._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
db.close()
print("\nMIGRATION DONE")
