"""Maintenance service facade for CLI / AppContext consumers.

Thin wrappers around lithub.maintenance with the data root/config filled in.
Every function preserves the real-library guard: ``allow_real_data=False``
(default) refuses to touch the real data/library5r.db.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .. import maintenance as maintenance_mod


class MaintenanceService:
    def __init__(self, root: Path | str, cfg=None):
        self.root = Path(root)
        self.cfg = cfg

    def db_path(self, override: Path | str | None = None) -> Path:
        if override is not None:
            return Path(override)
        if self.cfg is not None:
            return self.cfg.db_path()
        return self.root / "data" / "library.db"

    def backup(self, *, backup_dir: Path | str | None = None,
               label: str = "manual", include_assets: bool = True,
               allow_real_data: bool = False, validate_only: bool = False,
               db_path: Path | str | None = None) -> dict[str, Any]:
        target = self.db_path(db_path)
        if validate_only:
            # dry-run: no directory created, no backup written
            from ..migrations.v1_to_v2 import _inside_existing_backup_dir, _is_real_library
            if _is_real_library(target) and not allow_real_data:
                return {"ok": False, "status": "refused", "dry_run": True,
                        "errors": [{"code": "REAL_LIBRARY_REFUSED",
                                    "message": f"refusing to back up the real library database {target} without allow_real_data True"}]}
            if not target.is_file():
                return {"ok": False, "status": "failed", "dry_run": True,
                        "errors": [{"code": "DB_NOT_FOUND",
                                    "message": f"database not found: {target}"}]}
            parent = (Path(backup_dir) if backup_dir is not None
                      else self.root / "data" / "backups")
            if _inside_existing_backup_dir(parent):
                return {"ok": False, "status": "refused", "dry_run": True,
                        "errors": [{"code": "BACKUP_DIR_READ_ONLY",
                                    "message": "refusing to write inside an existing backup directory"}]}
            return {"ok": True, "status": "dry_run", "dry_run": True,
                    "db_path": str(target), "backup_dir": str(parent),
                    "errors": [], "warnings": []}
        return maintenance_mod.create_backup(
            target, root=self.root, backup_dir=backup_dir, label=label,
            include_assets=include_assets, allow_real_data=allow_real_data,
            cfg=self.cfg)

    def verify_backup(self, backup_dir: Path | str, *, mode: str = "full",
                      check_assets: bool = True,
                      allow_real_data: bool = False) -> dict[str, Any]:
        return maintenance_mod.verify_backup(
            backup_dir, root=self.root, mode=mode, check_assets=check_assets,
            allow_real_data=allow_real_data, cfg=self.cfg)

    def verify_library(self, *, mode: str = "full",
                       include_unreferenced: bool = False,
                       allow_real_data: bool = False,
                       db_path: Path | str | None = None,
                       lease=None) -> dict[str, Any]:
        if lease is not None:
            # optional read-only precheck through the held lease is not
            # needed: verify_library opens its own sidecar-safe read copy.
            pass
        return maintenance_mod.verify_library(
            self.db_path(db_path), root=self.root, cfg=self.cfg, mode=mode,
            include_unreferenced=include_unreferenced,
            allow_real_data=allow_real_data)

    def restore(self, backup_dir: Path | str, *, target_db: Path | str | None = None,
                mode: str = "db+assets", dry_run: bool = False,
                allow_real_data: bool = False,
                backup_parent: Path | str | None = None) -> dict[str, Any]:
        return maintenance_mod.restore_backup(
            backup_dir, target_db=target_db or self.db_path(), root=self.root,
            mode=mode, dry_run=dry_run, allow_real_data=allow_real_data,
            backup_parent=backup_parent, cfg=self.cfg)

    def repair(self, *, apply: bool = False, actions: list[str] | None = None,
               backup_dir: Path | str | None = None,
               allow_real_data: bool = False,
               db_path: Path | str | None = None, lease=None) -> dict[str, Any]:
        return maintenance_mod.repair_library(
            self.db_path(db_path), root=self.root, actions=actions,
            apply=apply, allow_real_data=allow_real_data,
            backup_dir=backup_dir, cfg=self.cfg, lease=lease)
