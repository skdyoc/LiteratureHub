"""Merge snapshot format v1, strict validation and legacy migrators (2.0-a.2).

The stored snapshot is canonical JSON (``ensure_ascii=False, sort_keys=True,
separators=(',', ':')``) and its SHA-256 is stored in ``merge_log`` next to
``snapshot_version`` / ``merge_algo_version`` / ``schema_version``.

Every layer uses a closed schema: unknown fields, missing fields, wrong types,
unknown enum values, duplicate ids/fields and semantic mismatches are
rejected.  Validation runs BEFORE any undo write; any error is a
``MergeSnapshotError`` (a ``ValueError`` -> HTTP 409).

Legacy snapshots (rows written before 2.0-a.2) are dispatched through pure
read-only migrators first:

* ``legacy-dict-v2a1`` (the 2.0-a.1 in-progress format) is converted into the
  current format and then validated/hash-checked like current snapshots;
* the old v1 dictionary (no ``snapshot_format``) lacks per-field old
  values/provenance and asset/link identities, so it is refused with an
  explicit explanation instead of pretending a precise restore is possible.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

MERGE_SNAPSHOT_FORMAT = "lithub.merge_snapshot"
MERGE_SNAPSHOT_VERSION = 1
MERGE_ALGO_VERSION = 1
SCHEMA_VERSION = 2

PAPER_COLUMNS = (
    "id", "import_root", "folder", "title", "year", "journal", "volume",
    "issue", "pages", "doi", "doi_normalized", "abstract", "keywords",
    "notes", "pdf_status", "md_status", "kind", "created_at", "updated_at",
)
FILL_FIELDS = ("title", "year", "journal", "volume", "issue", "pages", "doi",
               "abstract", "authors")
ASSET_KINDS = ("pdf", "md", "image", "layout", "source_name", "other")
LINK_ROLES = ("primary", "supplement", "chapter", "previous", "other")
LINK_STATUSES = ("indexed", "duplicate", "ignored", "superseded")
ASSET_STATUSES = ("available", "missing", "error")
PAPER_STATUSES = ("missing", "available")
SKIP_KINDS = ("needs_payment", "needs_login", "no_access", "other")
PROVENANCE_FIELDS = (
    "title", "year", "journal", "volume", "issue", "pages", "doi",
    "abstract", "keywords", "authors", "notes", "kind",
)


class MergeSnapshotError(ValueError):
    """Snapshot/conflict error; routes map ValueError -> HTTP 409."""


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _fail(path: str, msg: str) -> None:
    raise MergeSnapshotError(f"{path}: {msg}")


def _exact_keys(obj: Any, required: tuple[str, ...], path: str,
                *, optional: tuple[str, ...] = ()) -> dict:
    if not isinstance(obj, dict):
        _fail(path, f"expected object, got {type(obj).__name__}")
    allowed = set(required) | set(optional)
    unknown = sorted(set(obj) - allowed)
    if unknown:
        _fail(path, "unknown field(s): " + ", ".join(unknown))
    missing = [k for k in required if k not in obj]
    if missing:
        _fail(path, "missing field(s): " + ", ".join(missing))
    return obj


def _require_str(v: Any, path: str, *, allow_none: bool = False) -> None:
    if allow_none and v is None:
        return
    if not isinstance(v, str):
        _fail(path, f"expected string, got {type(v).__name__}")


def _require_int(v: Any, path: str, *, allow_none: bool = False,
                 min_value: int | None = None) -> None:
    if allow_none and v is None:
        return
    if not _is_int(v):
        _fail(path, f"expected integer, got {type(v).__name__}")
    if min_value is not None and v < min_value:
        _fail(path, f"expected integer >= {min_value}")


def _require_bool(v: Any, path: str, *, allow_none: bool = False) -> None:
    if allow_none and v is None:
        return
    if not isinstance(v, bool):
        _fail(path, f"expected boolean, got {type(v).__name__}")


def _require_enum(v: Any, values: tuple[str, ...], path: str) -> None:
    if v not in values:
        _fail(path, f"invalid value {v!r}; allowed: {', '.join(values)}")


def _json_value_string(value: Any) -> str:
    if isinstance(value, list):
        return json.dumps([str(x) for x in value], ensure_ascii=False)
    return str(value)


def canonical_snapshot_text(obj: Any) -> str:
    try:
        return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as e:
        raise MergeSnapshotError(f"snapshot is not canonical JSON: {e}") from e


def snapshot_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ------------------------------------------------------------- validation

def validate_paper_row(row: Any, path: str) -> None:
    _exact_keys(row, PAPER_COLUMNS, path)
    _require_int(row["id"], f"{path}.id", min_value=1)
    for key in ("import_root", "folder", "created_at", "updated_at"):
        if not isinstance(row[key], str):
            _fail(f"{path}.{key}", "expected string")
    for key in ("title", "journal", "volume", "issue", "pages", "doi",
                "doi_normalized", "abstract"):
        _require_str(row[key], f"{path}.{key}", allow_none=True)
    _require_int(row["year"], f"{path}.year", allow_none=True)
    for key in ("keywords", "notes", "pdf_status", "md_status", "kind"):
        if not isinstance(row[key], str):
            _fail(f"{path}.{key}", "expected string")
    _require_enum(row["pdf_status"], PAPER_STATUSES, f"{path}.pdf_status")
    _require_enum(row["md_status"], PAPER_STATUSES, f"{path}.md_status")


def validate_provenance_entry(entry: Any, path: str) -> None:
    _exact_keys(entry, ("field", "value", "source", "confidence",
                        "updated_at"), path)
    if entry["field"] not in PROVENANCE_FIELDS:
        _fail(f"{path}.field", f"unknown provenance field {entry['field']!r}")
    _require_str(entry["value"], f"{path}.value", allow_none=True)
    if not isinstance(entry["source"], str) or not entry["source"]:
        _fail(f"{path}.source", "expected non-empty string")
    if not _is_num(entry["confidence"]):
        _fail(f"{path}.confidence", "expected number")
    if not 0.0 <= float(entry["confidence"]) <= 1.0:
        _fail(f"{path}.confidence", "must be between 0 and 1")
    _require_str(entry["updated_at"], f"{path}.updated_at")


def _validate_tag_records(items: Any, path: str) -> list[str]:
    if not isinstance(items, list):
        _fail(path, "expected list")
    names: list[str] = []
    for i, item in enumerate(items):
        p = f"{path}[{i}]"
        _exact_keys(item, ("name", "source", "source_ref"), p)
        if not isinstance(item["name"], str) or not item["name"]:
            _fail(f"{p}.name", "expected non-empty string")
        if not isinstance(item["source"], str) or not item["source"]:
            _fail(f"{p}.source", "expected non-empty string")
        _require_str(item["source_ref"], f"{p}.source_ref", allow_none=True)
        names.append(item["name"])
    if len(names) != len(set(names)):
        _fail(path, "duplicate tag names")
    if names != sorted(names):
        _fail(path, "tag records must be sorted by name")
    return names


def validate_link(link: Any, path: str, *, drop_id: int) -> None:
    keys = ("link_id", "legacy_file_id", "paper_id", "asset_id", "role",
            "search_enabled", "status", "rel_path", "created_at",
            "asset_kind", "asset_sha256", "asset_size", "asset_status",
            "asset_storage_rel", "asset_origin_path", "asset_exists",
            "moved", "moved_role", "moved_rel_path")
    _exact_keys(link, keys, path)
    _require_int(link["link_id"], f"{path}.link_id", min_value=1)
    _require_int(link["legacy_file_id"], f"{path}.legacy_file_id",
                 allow_none=True, min_value=1)
    _require_int(link["paper_id"], f"{path}.paper_id", min_value=1)
    if link["paper_id"] != drop_id:
        _fail(f"{path}.paper_id", "must equal the dropped paper id")
    if not isinstance(link["asset_id"], str) or not link["asset_id"]:
        _fail(f"{path}.asset_id", "expected non-empty string")
    _require_enum(link["role"], LINK_ROLES, f"{path}.role")
    _require_int(link["search_enabled"], f"{path}.search_enabled",
                 min_value=0)
    if link["search_enabled"] not in (0, 1):
        _fail(f"{path}.search_enabled", "must be 0 or 1")
    _require_enum(link["status"], LINK_STATUSES, f"{path}.status")
    _require_str(link["rel_path"], f"{path}.rel_path")
    _require_str(link["created_at"], f"{path}.created_at")
    _require_enum(link["asset_kind"], ASSET_KINDS, f"{path}.asset_kind")
    _require_str(link["asset_sha256"], f"{path}.asset_sha256")
    _require_int(link["asset_size"], f"{path}.asset_size", min_value=0)
    _require_enum(link["asset_status"], ASSET_STATUSES,
                  f"{path}.asset_status")
    _require_str(link["asset_storage_rel"], f"{path}.asset_storage_rel",
                 allow_none=True)
    _require_str(link["asset_origin_path"], f"{path}.asset_origin_path")
    _require_bool(link["asset_exists"], f"{path}.asset_exists",
                  allow_none=True)
    _require_bool(link["moved"], f"{path}.moved")
    _require_str(link["moved_role"], f"{path}.moved_role", allow_none=True)
    _require_str(link["moved_rel_path"], f"{path}.moved_rel_path",
                 allow_none=True)
    if link["moved"]:
        if link["moved_role"] is None or link["moved_rel_path"] is None:
            _fail(path, "moved link needs moved_role and moved_rel_path")
        if link["moved_role"] not in LINK_ROLES:
            _fail(f"{path}.moved_role", "invalid role")
        if link["status"] == "superseded" or link["role"] == "previous":
            _fail(path, "superseded/previous link cannot be moved")
    else:
        if link["moved_role"] is not None or link["moved_rel_path"] is not None:
            _fail(path, "unmoved link must not carry moved_role/moved_rel_path")


def validate_skip(skip: Any, path: str) -> None:
    if skip is None:
        return
    _exact_keys(skip, ("kind", "reason", "source", "created_at",
                       "updated_at"), path)
    _require_enum(skip["kind"], SKIP_KINDS, f"{path}.kind")
    _require_str(skip["reason"], f"{path}.reason")
    _require_str(skip["source"], f"{path}.source")
    _require_str(skip["created_at"], f"{path}.created_at")
    _require_str(skip["updated_at"], f"{path}.updated_at")


def validate_fill_record(rec: Any, path: str) -> None:
    keys = ("field", "old_value", "old_doi_normalized", "old_provenance",
            "written_value", "written_provenance_value",
            "written_provenance_source", "written_provenance_confidence")
    _exact_keys(rec, keys, path)
    field = rec["field"]
    if field not in FILL_FIELDS:
        _fail(f"{path}.field", f"field {field!r} cannot be merge-filled")
    if field == "authors":
        if not isinstance(rec["old_value"], list) or \
                not all(isinstance(x, str) and x for x in rec["old_value"]):
            _fail(f"{path}.old_value",
                  "authors old_value must be list of non-empty strings")
        if not isinstance(rec["written_value"], list) or \
                not rec["written_value"] or \
                not all(isinstance(x, str) and x for x in rec["written_value"]):
            _fail(f"{path}.written_value",
                  "authors written_value must be a non-empty list of "
                  "non-empty strings")
        _require_str(rec["old_doi_normalized"],
                     f"{path}.old_doi_normalized", allow_none=True)
    elif field == "year":
        _require_int(rec["old_value"], f"{path}.old_value", allow_none=True)
        _require_int(rec["written_value"], f"{path}.written_value")
        _require_str(rec["old_doi_normalized"],
                     f"{path}.old_doi_normalized", allow_none=True)
    else:
        _require_str(rec["old_value"], f"{path}.old_value", allow_none=True)
        # every other fillable column is TEXT in schema v2; ints/bools/floats
        # are rejected (only field='year' may write an integer value).
        _require_str(rec["written_value"], f"{path}.written_value")
        _require_str(rec["old_doi_normalized"],
                     f"{path}.old_doi_normalized", allow_none=True)
    old_prov = rec["old_provenance"]
    if old_prov is not None:
        validate_provenance_entry(old_prov, f"{path}.old_provenance")
        if old_prov["field"] != field:
            _fail(f"{path}.old_provenance.field",
                  "must equal the filled field")
    if not isinstance(rec["written_provenance_value"], str) or \
            not rec["written_provenance_value"]:
        _fail(f"{path}.written_provenance_value",
              "must be a non-empty string (cannot skip value checks)")
    expected = _json_value_string(rec["written_value"])
    if rec["written_provenance_value"] != expected:
        _fail(f"{path}.written_provenance_value",
              "does not match the stored written value")
    if rec["written_provenance_source"] != "merge":
        _fail(f"{path}.written_provenance_source", "must be 'merge'")
    if not _is_num(rec["written_provenance_confidence"]):
        _fail(f"{path}.written_provenance_confidence", "expected number")
    if not 0.0 <= float(rec["written_provenance_confidence"]) <= 1.0:
        _fail(f"{path}.written_provenance_confidence",
              "must be between 0 and 1")


def validate_snapshot(snap: Any, *, merge_log_row: dict | None = None,
                      merge_log_id: int | None = None,
                      keep_id: int | None = None,
                      drop_id: int | None = None) -> None:
    path = "snapshot"
    _exact_keys(snap, (
        "format", "version", "merge_algo_version", "schema_version",
        "merge_log_id", "keep_id", "drop_id", "kept_folder", "dropped_folder",
        "drop", "keep"), path)
    if snap["format"] != MERGE_SNAPSHOT_FORMAT:
        _fail(f"{path}.format", f"unsupported format {snap['format']!r}")
    _require_int(snap["version"], f"{path}.version", min_value=1)
    if snap["version"] != MERGE_SNAPSHOT_VERSION:
        _fail(f"{path}.version",
              f"unsupported snapshot version {snap['version']}")
    _require_int(snap["schema_version"], f"{path}.schema_version", min_value=1)
    if snap["schema_version"] != SCHEMA_VERSION:
        _fail(f"{path}.schema_version",
              f"unsupported schema_version {snap['schema_version']!r}")
    _require_int(snap["merge_algo_version"], f"{path}.merge_algo_version",
                 min_value=1)
    if snap["merge_algo_version"] != MERGE_ALGO_VERSION:
        _fail(f"{path}.merge_algo_version",
              f"unsupported merge_algo_version {snap['merge_algo_version']}")
    _require_int(snap["merge_log_id"], f"{path}.merge_log_id", min_value=1)
    _require_int(snap["keep_id"], f"{path}.keep_id", min_value=1)
    _require_int(snap["drop_id"], f"{path}.drop_id", min_value=1)
    if snap["keep_id"] == snap["drop_id"]:
        _fail(path, "keep_id and drop_id must differ")
    _require_str(snap["kept_folder"], f"{path}.kept_folder")
    _require_str(snap["dropped_folder"], f"{path}.dropped_folder")
    if merge_log_id is not None and snap["merge_log_id"] != merge_log_id:
        _fail(f"{path}.merge_log_id", "does not match merge_log.id")
    if keep_id is not None and snap["keep_id"] != keep_id:
        _fail(f"{path}.keep_id", "does not match merge_log.keep_id")
    if drop_id is not None and snap["drop_id"] != drop_id:
        _fail(f"{path}.drop_id", "does not match merge_log.drop_id")
    if merge_log_row is not None:
        row_id = None
        try:
            row_id = merge_log_row["id"]
        except (KeyError, TypeError, IndexError):
            row_id = None
        if not _is_int(row_id):
            _fail(f"{path}.merge_log_id", "merge_log.id is missing/invalid")
        if snap["merge_log_id"] != int(row_id):
            _fail(f"{path}.merge_log_id", "does not match merge_log.id")
        if snap["keep_id"] != int(merge_log_row["keep_id"]):
            _fail(f"{path}.keep_id", "does not match merge_log.keep_id")
        if snap["drop_id"] != int(merge_log_row["drop_id"]):
            _fail(f"{path}.drop_id", "does not match merge_log.drop_id")
        if snap["kept_folder"] != merge_log_row["kept_folder"]:
            _fail(f"{path}.kept_folder",
                  "does not match merge_log.kept_folder")
        if snap["dropped_folder"] != merge_log_row["dropped_folder"]:
            _fail(f"{path}.dropped_folder",
                  "does not match merge_log.dropped_folder")

    # ---- drop ------------------------------------------------------------
    drop = _exact_keys(snap["drop"], (
        "row", "provenance", "authors", "tags", "links", "groups", "skip",
        "ai_outputs", "body"), f"{path}.drop")
    validate_paper_row(drop["row"], f"{path}.drop.row")
    if drop["row"]["id"] != snap["drop_id"]:
        _fail(f"{path}.drop.row.id", "does not match drop_id")
    if drop["row"]["folder"] != snap["dropped_folder"]:
        _fail(f"{path}.drop.row.folder", "does not match dropped_folder")
    prov_fields: list[str] = []
    if not isinstance(drop["provenance"], list):
        _fail(f"{path}.drop.provenance", "expected list")
    for i, p in enumerate(drop["provenance"]):
        validate_provenance_entry(p, f"{path}.drop.provenance[{i}]")
        prov_fields.append(p["field"])
    if prov_fields != sorted(prov_fields) or \
            len(prov_fields) != len(set(prov_fields)):
        _fail(f"{path}.drop.provenance",
              "provenance entries must be unique and sorted by field")
    authors = drop["authors"]
    if not isinstance(authors, list) or \
            not all(isinstance(x, str) and x for x in authors):
        _fail(f"{path}.drop.authors", "expected list of non-empty strings")
    if len(authors) != len(set(authors)):
        _fail(f"{path}.drop.authors", "duplicate author names")
    _validate_tag_records(drop["tags"], f"{path}.drop.tags")

    links = drop["links"]
    if not isinstance(links, list):
        _fail(f"{path}.drop.links", "expected list")
    link_ids: list[int] = []
    legacy_ids: list[int] = []
    moved_links: list[dict] = []
    for i, link in enumerate(links):
        p = f"{path}.drop.links[{i}]"
        validate_link(link, p, drop_id=snap["drop_id"])
        link_ids.append(link["link_id"])
        if link["legacy_file_id"] is not None:
            legacy_ids.append(link["legacy_file_id"])
        if link["moved"]:
            moved_links.append({
                "link_id": link["link_id"], "legacy_file_id":
                    link["legacy_file_id"], "asset_id": link["asset_id"],
                "original_role": link["role"],
                "original_rel_path": link["rel_path"],
                "moved_role": link["moved_role"],
                "moved_rel_path": link["moved_rel_path"],
            })
    if link_ids != sorted(link_ids) or len(link_ids) != len(set(link_ids)):
        _fail(f"{path}.drop.links",
              "links must be unique and sorted by link_id")
    if len(legacy_ids) != len(set(legacy_ids)):
        _fail(f"{path}.drop.links", "duplicate legacy_file_id")

    groups = drop["groups"]
    if not isinstance(groups, list) or any(not _is_int(g) or g < 1
                                           for g in groups):
        _fail(f"{path}.drop.groups", "expected list of positive integers")
    if groups != sorted(groups) or len(groups) != len(set(groups)):
        _fail(f"{path}.drop.groups", "groups must be unique and sorted")
    validate_skip(drop["skip"], f"{path}.drop.skip")
    ai = drop["ai_outputs"]
    if not isinstance(ai, list):
        _fail(f"{path}.drop.ai_outputs", "expected list")
    ai_ids: list[int] = []
    for i, row in enumerate(ai):
        p = f"{path}.drop.ai_outputs[{i}]"
        _exact_keys(row, ("id", "paper_id", "kind", "content", "model",
                          "created_at"), p)
        _require_int(row["id"], f"{p}.id", min_value=1)
        _require_int(row["paper_id"], f"{p}.paper_id", min_value=1)
        if row["paper_id"] != snap["drop_id"]:
            _fail(f"{p}.paper_id", "must equal the dropped paper id")
        for k in ("kind", "content", "model", "created_at"):
            _require_str(row[k], f"{p}.{k}")
        ai_ids.append(row["id"])
    if ai_ids != sorted(ai_ids) or len(ai_ids) != len(set(ai_ids)):
        _fail(f"{path}.drop.ai_outputs",
              "ai_outputs must be unique and sorted by id")
    _require_str(drop["body"], f"{path}.drop.body")

    # ---- keep ------------------------------------------------------------
    keep = _exact_keys(snap["keep"], (
        "row_before", "authors_before", "tags_before", "added_tags",
        "notes_before", "notes_after", "notes_applied", "fill_records",
        "moved_links", "body_before"), f"{path}.keep")
    validate_paper_row(keep["row_before"], f"{path}.keep.row_before")
    if keep["row_before"]["id"] != snap["keep_id"]:
        _fail(f"{path}.keep.row_before.id", "does not match keep_id")
    if keep["row_before"]["folder"] != snap["kept_folder"]:
        _fail(f"{path}.keep.row_before.folder", "does not match kept_folder")
    kb_authors = keep["authors_before"]
    if not isinstance(kb_authors, list) or \
            not all(isinstance(x, str) and x for x in kb_authors):
        _fail(f"{path}.keep.authors_before",
              "expected list of non-empty strings")
    if len(kb_authors) != len(set(kb_authors)):
        _fail(f"{path}.keep.authors_before", "duplicate author names")
    _validate_tag_records(keep["tags_before"], f"{path}.keep.tags_before")
    added_names = _validate_tag_records(keep["added_tags"],
                                        f"{path}.keep.added_tags")
    merge_ref = f"merge_log:{snap['merge_log_id']}"
    before_names = {t["name"] for t in keep["tags_before"]}
    for t in keep["added_tags"]:
        if t["source"] != "merge" or t["source_ref"] != merge_ref:
            _fail(f"{path}.keep.added_tags",
                  "added tags must carry this merge's source reference")
        if t["name"] in before_names:
            _fail(f"{path}.keep.added_tags",
                  f"tag {t['name']!r} was already present before merge")
    _require_str(keep["notes_before"], f"{path}.keep.notes_before")
    _require_str(keep["notes_after"], f"{path}.keep.notes_after")
    _require_bool(keep["notes_applied"], f"{path}.keep.notes_applied")
    if keep["notes_before"] != keep["row_before"]["notes"]:
        _fail(f"{path}.keep.notes_before",
              "does not match keep.row_before.notes")
    if keep["notes_after"] != keep["notes_before"] and not keep["notes_applied"]:
        _fail(f"{path}.keep.notes_after",
              "notes changed without notes_applied=true")
    if bool(keep["notes_applied"]) != \
            (keep["notes_after"] != keep["notes_before"]):
        _fail(f"{path}.keep.notes_applied",
              "must equal (notes_after != notes_before)")
    records = keep["fill_records"]
    if not isinstance(records, list):
        _fail(f"{path}.keep.fill_records", "expected list")
    fields: list[str] = []
    for i, rec in enumerate(records):
        validate_fill_record(rec, f"{path}.keep.fill_records[{i}]")
        fields.append(rec["field"])
        field = rec["field"]
        expected_old = (keep["authors_before"] if field == "authors"
                        else keep["row_before"][field])
        if rec["old_value"] != expected_old:
            _fail(f"{path}.keep.fill_records[{i}].old_value",
                  f"does not match keep.row_before.{field}")
        if rec["old_doi_normalized"] != keep["row_before"]["doi_normalized"]:
            _fail(f"{path}.keep.fill_records[{i}].old_doi_normalized",
                  "does not match keep.row_before.doi_normalized")
    if len(fields) != len(set(fields)) or fields != sorted(fields):
        _fail(f"{path}.keep.fill_records",
              "fill_records must be unique and sorted by field")
    moved = keep["moved_links"]
    if not isinstance(moved, list):
        _fail(f"{path}.keep.moved_links", "expected list")
    got_moved: list[dict] = []
    for i, row in enumerate(moved):
        p = f"{path}.keep.moved_links[{i}]"
        _exact_keys(row, ("link_id", "legacy_file_id", "asset_id",
                          "original_role", "original_rel_path", "moved_role",
                          "moved_rel_path"), p)
        _require_int(row["link_id"], f"{p}.link_id", min_value=1)
        _require_int(row["legacy_file_id"], f"{p}.legacy_file_id",
                     allow_none=True, min_value=1)
        _require_str(row["asset_id"], f"{p}.asset_id")
        _require_enum(row["original_role"], LINK_ROLES,
                      f"{p}.original_role")
        _require_str(row["original_rel_path"], f"{p}.original_rel_path")
        _require_enum(row["moved_role"], LINK_ROLES, f"{p}.moved_role")
        _require_str(row["moved_rel_path"], f"{p}.moved_rel_path")
        got_moved.append(row)
    if got_moved != moved_links:
        _fail(f"{path}.keep.moved_links",
              "does not match moved links in drop.links")
    _require_str(keep["body_before"], f"{path}.keep.body_before")


def _row_from_db(row: Any, path: str) -> dict:
    if isinstance(row, dict):
        data = dict(row)
    else:
        data = {k: row[k] for k in row.keys()}
    validate_paper_row(data, path)
    return data


def build_snapshot(*, merge_log_id: int, keep_row_before: dict,
                   drop_row: dict, kept_folder: str, dropped_folder: str,
                   drop_provenance: list[dict], drop_authors: list[str],
                   drop_tags: list[dict], drop_links: list[dict],
                   drop_groups: list[int], drop_skip: dict | None,
                   drop_ai_outputs: list[dict], drop_body: str,
                   keep_authors_before: list[str],
                   keep_tags_before: list[dict], keep_added_tags: list[dict],
                   keep_notes_before: str, keep_notes_after: str,
                   keep_notes_applied: bool, keep_fill_records: list[dict],
                   keep_body_before: str) -> tuple[dict, str, str]:
    moved_links = []
    for link in sorted(drop_links, key=lambda x: int(x["link_id"])):
        if link.get("moved"):
            moved_links.append({
                "link_id": int(link["link_id"]),
                "legacy_file_id": link.get("legacy_file_id"),
                "asset_id": link["asset_id"],
                "original_role": link["role"],
                "original_rel_path": link["rel_path"],
                "moved_role": link["moved_role"],
                "moved_rel_path": link["moved_rel_path"],
            })
    snap = {
        "format": MERGE_SNAPSHOT_FORMAT,
        "version": MERGE_SNAPSHOT_VERSION,
        "merge_algo_version": MERGE_ALGO_VERSION,
        "schema_version": SCHEMA_VERSION,
        "merge_log_id": int(merge_log_id),
        "keep_id": int(keep_row_before["id"]),
        "drop_id": int(drop_row["id"]),
        "kept_folder": kept_folder,
        "dropped_folder": dropped_folder,
        "drop": {
            "row": _row_from_db(drop_row, "drop.row"),
            "provenance": sorted(drop_provenance,
                                 key=lambda p: p["field"]),
            "authors": list(drop_authors),
            "tags": sorted(drop_tags, key=lambda t: t["name"]),
            "links": sorted(drop_links, key=lambda l: int(l["link_id"])),
            "groups": sorted(int(g) for g in drop_groups),
            "skip": drop_skip,
            "ai_outputs": sorted(drop_ai_outputs, key=lambda r: int(r["id"])),
            "body": drop_body or "",
        },
        "keep": {
            "row_before": _row_from_db(keep_row_before, "keep.row_before"),
            "authors_before": list(keep_authors_before),
            "tags_before": sorted(keep_tags_before,
                                  key=lambda t: t["name"]),
            "added_tags": sorted(keep_added_tags, key=lambda t: t["name"]),
            "notes_before": keep_notes_before or "",
            "notes_after": keep_notes_after or "",
            "notes_applied": bool(keep_notes_applied),
            "fill_records": sorted(keep_fill_records,
                                   key=lambda r: r["field"]),
            "moved_links": moved_links,
            "body_before": keep_body_before or "",
        },
    }
    validate_snapshot(snap, merge_log_id=int(merge_log_id),
                      keep_id=snap["keep_id"], drop_id=snap["drop_id"])
    text = canonical_snapshot_text(snap)
    return snap, text, snapshot_sha256(text)


# ------------------------------------------------------------- migrators

_OLD_LINK_KEYS = ("link_id", "legacy_file_id", "paper_id", "asset_id",
                  "role", "search_enabled", "status", "rel_path", "created_at",
                  "asset_kind", "sha256", "size", "storage_rel", "origin_path",
                  "asset_status", "moved", "original_role",
                  "original_rel_path", "moved_role", "moved_rel_path")


def _migrate_old_tags(names: list[str], *, source: str,
                      source_ref: str | None) -> list[dict]:
    if not isinstance(names, list) or \
            not all(isinstance(x, str) and x for x in names):
        raise MergeSnapshotError("legacy tags must be a list of names")
    if len(set(names)) != len(names):
        raise MergeSnapshotError("legacy tags contain duplicates")
    return [{"name": n, "source": source, "source_ref": source_ref}
            for n in sorted(names)]


def _legacy_authors(value: Any, path: str) -> list[str]:
    """Legacy author lists must already be list[str] (never split strings)."""
    if not isinstance(value, list) or \
            not all(isinstance(x, str) and x for x in value):
        raise MergeSnapshotError(
            f"{path} must be a list of non-empty strings")
    if len(set(value)) != len(value):
        raise MergeSnapshotError(f"{path} contains duplicate names")
    return list(value)


def _legacy_positive_int(value: Any, path: str) -> int:
    if not _is_int(value) or value < 1:
        raise MergeSnapshotError(f"{path} must be a positive integer")
    return int(value)


def _legacy_nonneg_int(value: Any, path: str) -> int:
    if not _is_int(value) or value < 0:
        raise MergeSnapshotError(f"{path} must be a non-negative integer")
    return int(value)


def _legacy_search_enabled(value: Any, path: str) -> int:
    if not _is_int(value) or value not in (0, 1):
        raise MergeSnapshotError(f"{path} must be integer 0 or 1")
    return int(value)


def _legacy_bool(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        raise MergeSnapshotError(f"{path} must be boolean")
    return value


def _legacy_str(value: Any, path: str) -> str:
    if not isinstance(value, str):
        raise MergeSnapshotError(f"{path} must be a string")
    return value


def _legacy_groups(value: Any, path: str) -> list[int]:
    if not isinstance(value, list) or \
            not all(_is_int(g) and g >= 1 for g in value):
        raise MergeSnapshotError(
            f"{path} must be a list of positive integers")
    if len(set(value)) != len(value):
        raise MergeSnapshotError(f"{path} contains duplicate group ids")
    return sorted(int(g) for g in value)


def migrate_legacy_v2a1(obj: dict, *, merge_log_row: dict) -> dict:
    """Convert a ``legacy-dict-v2a1`` snapshot to the current v1 format."""
    _exact_keys(obj, ("snapshot_format", "drop", "keep"), "legacy")
    if obj["snapshot_format"] != "legacy-dict-v2a1":
        raise MergeSnapshotError(
            f"no migrator for snapshot_format {obj['snapshot_format']!r}")
    mid = int(merge_log_row["id"])
    keep_id = int(merge_log_row["keep_id"])
    drop_id = int(merge_log_row["drop_id"])
    merge_ref = f"merge_log:{mid}"
    drop = _exact_keys(obj["drop"], (
        "row", "provenance", "authors", "tags", "files", "groups", "skip",
        "job_ids", "ai_outputs", "body"), "legacy.drop",
        optional=("row", "provenance", "authors", "tags", "files", "groups",
                  "skip", "ai_outputs", "body"))
    keep = _exact_keys(obj["keep"], (
        "row_before", "authors_before", "notes_before", "tags_before",
        "filled_fields", "fill_records", "moved_file_ids", "body_before",
        "added_tags"), "legacy.keep",
        optional=("notes_after",))
    # Unknown keys inside the old row dicts are still rejected.
    def _old_row(row: Any, path: str) -> dict:
        if not isinstance(row, dict):
            raise MergeSnapshotError(f"{path}: expected object")
        unknown = sorted(set(row) - set(PAPER_COLUMNS))
        if unknown:
            raise MergeSnapshotError(
                f"{path}: unknown field(s): {', '.join(unknown)}")
        out = {k: row.get(k) for k in PAPER_COLUMNS}
        if "kind" not in row:
            out["kind"] = "article"
        return out

    old_drop_row = _old_row(drop["row"], "legacy.drop.row")
    old_keep_row = _old_row(keep["row_before"], "legacy.keep.row_before")
    if not _is_int(old_drop_row["id"]) or old_drop_row["id"] != drop_id:
        raise MergeSnapshotError("legacy drop row id does not match merge_log")
    if not _is_int(old_keep_row["id"]) or old_keep_row["id"] != keep_id:
        raise MergeSnapshotError("legacy keep row id does not match merge_log")
    drop_authors = _legacy_authors(drop["authors"], "legacy.drop.authors")
    keep_authors_before = _legacy_authors(keep["authors_before"],
                                          "legacy.keep.authors_before")
    drop_groups = _legacy_groups(drop["groups"], "legacy.drop.groups")
    drop_body = _legacy_str(drop["body"], "legacy.drop.body")
    keep_body_before = _legacy_str(keep["body_before"],
                                   "legacy.keep.body_before")
    notes_before = _legacy_str(keep["notes_before"], "legacy.keep.notes_before")
    notes_after = _legacy_str(keep.get("notes_after", notes_before),
                              "legacy.keep.notes_after")
    notes_applied = notes_after != notes_before
    # job_ids is audit/observation: consumed (validated) and never restored.
    job_ids = drop.get("job_ids")
    if job_ids is not None and (
            not isinstance(job_ids, list) or
            not all(_is_int(j) for j in job_ids)):
        raise MergeSnapshotError("legacy drop.job_ids must be a list of ints")

    provenance = drop["provenance"]
    if not isinstance(provenance, list):
        raise MergeSnapshotError("legacy drop.provenance must be a list")
    for p in provenance:
        _exact_keys(p, ("field", "value", "source", "confidence",
                        "updated_at"), "legacy.drop.provenance[]")

    old_links = drop["files"]
    if not isinstance(old_links, list):
        raise MergeSnapshotError("legacy drop.files must be a list")
    links: list[dict] = []
    for i, link in enumerate(old_links):
        p = f"legacy.drop.files[{i}]"
        if not isinstance(link, dict):
            raise MergeSnapshotError(f"{p}: expected object")
        unknown = sorted(set(link) - set(_OLD_LINK_KEYS))
        if unknown:
            raise MergeSnapshotError(
                f"{p}: unknown field(s): {', '.join(unknown)}")
        for req in ("link_id", "paper_id", "asset_id", "role", "status",
                    "rel_path", "created_at", "asset_kind", "sha256", "size",
                    "asset_status", "origin_path"):
            if req not in link:
                raise MergeSnapshotError(f"{p}: missing field {req!r}")
        role = link.get("original_role", link["role"])
        rel_path = link.get("original_rel_path", link["rel_path"])
        moved = (_legacy_bool(link["moved"], f"{p}.moved")
                 if "moved" in link else False)
        legacy_file_id = link.get("legacy_file_id")
        if legacy_file_id is not None:
            legacy_file_id = _legacy_positive_int(
                legacy_file_id, f"{p}.legacy_file_id")
        links.append({
            "link_id": _legacy_positive_int(link["link_id"], f"{p}.link_id"),
            "legacy_file_id": legacy_file_id,
            "paper_id": _legacy_positive_int(link["paper_id"],
                                             f"{p}.paper_id"),
            "asset_id": link["asset_id"],
            "role": role,
            "search_enabled": _legacy_search_enabled(
                link.get("search_enabled", 0), f"{p}.search_enabled"),
            "status": link["status"],
            "rel_path": rel_path,
            "created_at": link["created_at"],
            "asset_kind": link["asset_kind"],
            "asset_sha256": link["sha256"],
            "asset_size": _legacy_nonneg_int(link["size"], f"{p}.size"),
            "asset_status": link["asset_status"],
            "asset_storage_rel": link.get("storage_rel"),
            "asset_origin_path": link["origin_path"],
            "asset_exists": None,
            "moved": moved,
            "moved_role": link.get("moved_role") if moved else None,
            "moved_rel_path": link.get("moved_rel_path") if moved else None,
        })
    # filled_fields / fill_records consistency
    filled_fields = keep["filled_fields"]
    if not isinstance(filled_fields, list) or \
            not all(isinstance(x, str) for x in filled_fields):
        raise MergeSnapshotError("legacy keep.filled_fields must be list[str]")
    old_records = keep["fill_records"]
    if not isinstance(old_records, list):
        raise MergeSnapshotError("legacy keep.fill_records must be a list")
    rec_fields = []
    fill_records: list[dict] = []
    for i, rec in enumerate(old_records):
        p = f"legacy.keep.fill_records[{i}]"
        if not isinstance(rec, dict):
            raise MergeSnapshotError(f"{p}: expected object")
        allowed = {"field", "old_value", "old_doi_normalized",
                   "old_provenance", "written_value",
                   "written_provenance_value", "old_authors"}
        unknown = sorted(set(rec) - allowed)
        if unknown:
            raise MergeSnapshotError(
                f"{p}: unknown field(s): {', '.join(unknown)}")
        for req in ("field", "old_value", "old_provenance", "written_value",
                    "written_provenance_value"):
            if req not in rec:
                raise MergeSnapshotError(f"{p}: missing field {req!r}")
        field = rec["field"]
        if not isinstance(field, str) or field not in FILL_FIELDS:
            raise MergeSnapshotError(
                f"{p}.field: {field!r} cannot be merge-filled")
        rec_fields.append(field)
        wval = rec["written_provenance_value"]
        if not isinstance(wval, str) or not wval:
            raise MergeSnapshotError(
                f"{p}: written_provenance_value missing (cannot skip value check)")
        old_prov = rec["old_provenance"]
        if old_prov is not None:
            _exact_keys(old_prov, ("field", "value", "source", "confidence",
                                   "updated_at"), f"{p}.old_provenance")
            if old_prov["field"] != field:
                raise MergeSnapshotError(
                    f"{p}.old_provenance.field must equal the filled field")
        old_doi = rec.get("old_doi_normalized")
        if field == "authors" and "old_doi_normalized" not in rec:
            # old author fill records omitted this duplicated audit field
            old_doi = old_keep_row.get("doi_normalized")
        fill_records.append({
            "field": field,
            "old_value": rec["old_value"],
            "old_doi_normalized": old_doi,
            "old_provenance": old_prov,
            "written_value": rec["written_value"],
            "written_provenance_value": wval,
            "written_provenance_source": "merge",
            "written_provenance_confidence": 0.5,
        })
    if sorted(filled_fields) != sorted(rec_fields):
        raise MergeSnapshotError(
            "legacy snapshot filled_fields and fill_records disagree; "
            "refusing a partial/imprecise undo")
    moved_ids = keep["moved_file_ids"]
    if not isinstance(moved_ids, list) or \
            not all(_is_int(x) and x >= 1 for x in moved_ids):
        raise MergeSnapshotError(
            "legacy keep.moved_file_ids must be a list of positive integers")
    if sorted(moved_ids) != sorted(l["link_id"] for l in links
                                   if l["moved"]):
        raise MergeSnapshotError(
            "legacy snapshot moved_file_ids disagree with moved links")
    drop_tags = _migrate_old_tags(drop["tags"], source="legacy",
                                  source_ref=None)
    tags_before = _migrate_old_tags(keep["tags_before"], source="legacy",
                                    source_ref=None)
    raw_added = keep.get("added_tags")
    if raw_added is None:
        before_names = {t["name"] for t in tags_before}
        raw_added = [t["name"] for t in drop_tags
                     if t["name"] not in before_names]
    added_tags = _migrate_old_tags(raw_added, source="merge",
                                   source_ref=merge_ref)
    skip = drop.get("skip")
    if skip is not None:
        if not isinstance(skip, dict):
            raise MergeSnapshotError("legacy drop.skip must be object/null")
        allowed_skip = {"paper_id", "kind", "reason", "source", "created_at",
                        "updated_at"}
        unknown = sorted(set(skip) - allowed_skip)
        if unknown:
            raise MergeSnapshotError(
                "legacy drop.skip unknown field(s): " + ", ".join(unknown))
        if "paper_id" in skip and skip["paper_id"] is not None:
            if _legacy_positive_int(skip["paper_id"],
                                    "legacy.drop.skip.paper_id") != drop_id:
                raise MergeSnapshotError("legacy drop.skip.paper_id mismatch")
        skip = {k: skip.get(k) for k in ("kind", "reason", "source",
                                         "created_at", "updated_at")}
    ai_outputs = drop["ai_outputs"]
    if not isinstance(ai_outputs, list):
        raise MergeSnapshotError("legacy drop.ai_outputs must be a list")
    for row in ai_outputs:
        _exact_keys(row, ("id", "paper_id", "kind", "content", "model",
                          "created_at"), "legacy.drop.ai_outputs[]")
        _legacy_positive_int(row["id"], "legacy.drop.ai_outputs[].id")
        _legacy_positive_int(row["paper_id"],
                             "legacy.drop.ai_outputs[].paper_id")
        if row["paper_id"] != drop_id:
            raise MergeSnapshotError(
                "legacy ai_outputs paper_id must equal drop_id")
    norm = {
        "format": MERGE_SNAPSHOT_FORMAT,
        "version": MERGE_SNAPSHOT_VERSION,
        "merge_algo_version": MERGE_ALGO_VERSION,
        "schema_version": SCHEMA_VERSION,
        "merge_log_id": mid,
        "keep_id": keep_id,
        "drop_id": drop_id,
        "kept_folder": str(merge_log_row["kept_folder"]),
        "dropped_folder": str(merge_log_row["dropped_folder"]),
        "drop": {
            "row": old_drop_row,
            "provenance": provenance,
            "authors": drop_authors,
            "tags": drop_tags,
            "links": sorted(links, key=lambda l: l["link_id"]),
            "groups": drop_groups,
            "skip": skip,
            "ai_outputs": sorted(ai_outputs, key=lambda r: r["id"]),
            "body": drop_body,
        },
        "keep": {
            "row_before": old_keep_row,
            "authors_before": keep_authors_before,
            "tags_before": tags_before,
            "added_tags": added_tags,
            "notes_before": notes_before,
            "notes_after": notes_after,
            "notes_applied": notes_applied,
            "fill_records": sorted(fill_records, key=lambda r: r["field"]),
            "moved_links": [
                {"link_id": l["link_id"],
                 "legacy_file_id": l.get("legacy_file_id"),
                 "asset_id": l["asset_id"],
                 "original_role": l["role"],
                 "original_rel_path": l["rel_path"],
                 "moved_role": l["moved_role"],
                 "moved_rel_path": l["moved_rel_path"]}
                for l in sorted(links, key=lambda x: x["link_id"])
                if l["moved"]
            ],
            "body_before": keep_body_before,
        },
    }
    validate_snapshot(norm, merge_log_row=merge_log_row)
    return norm


_OLD_V1_TOP = ("drop", "keep")
_OLD_V1_DROP = ("row", "provenance", "authors", "tags", "files")
_OLD_V1_KEEP = ("notes_before", "tags_before", "filled_fields",
                "moved_file_ids")


def migrate_legacy_v1(obj: dict, *, merge_log_row: dict) -> dict:
    """The original v1 dict snapshot cannot be restored precisely.

    It stores no per-field old values/old provenance and no asset identities
    for the moved files, so converting it into the strict v1 snapshot would
    require fabricating data.  Known fields are checked (unknown ones are
    rejected) and then an explicit error is raised instead of pretending.
    """
    _exact_keys(obj, _OLD_V1_TOP, "legacy-v1")
    drop = _exact_keys(obj["drop"], _OLD_V1_DROP, "legacy-v1.drop")
    keep = _exact_keys(obj["keep"], _OLD_V1_KEEP, "legacy-v1.keep")
    if not isinstance(drop["row"], dict):
        raise MergeSnapshotError("legacy-v1 drop.row must be an object")
    unknown_row = sorted(set(drop["row"]) - set(PAPER_COLUMNS))
    if unknown_row:
        raise MergeSnapshotError(
            "legacy-v1 drop.row unknown field(s): " + ", ".join(unknown_row))
    for key in ("provenance", "authors", "tags", "files"):
        if not isinstance(drop[key], list):
            raise MergeSnapshotError(f"legacy-v1 drop.{key} must be a list")
    if not isinstance(keep["tags_before"], list) or \
            not isinstance(keep["filled_fields"], list) or \
            not isinstance(keep["moved_file_ids"], list):
        raise MergeSnapshotError("legacy-v1 keep lists are malformed")
    raise MergeSnapshotError(
        "legacy v1 merge snapshot has no per-field old values/provenance and "
        "no asset/link identities; refusing to restore rather than fabricating "
        "a partial undo (manual recovery required)")


#: Pure read-only migrators registered for legacy snapshot shapes.  Dispatch
#: happens before the current-format validation/hash checks; old merge_log
#: rows are never rewritten.
SNAPSHOT_MIGRATORS = {
    "legacy-dict-v2a1": migrate_legacy_v2a1,
    "legacy-v1-dict": migrate_legacy_v1,
}


def load_merge_snapshot(raw_snapshot: str, merge_log_row: dict) -> dict:
    """Parse, migrate (if legacy) and strictly validate a stored snapshot.

    Returns ``{"snapshot", "text", "sha256", "migrated"}``.  Raises
    ``MergeSnapshotError`` for every malformed/tampered/unsupported case.
    """
    row = dict(merge_log_row)
    if not isinstance(raw_snapshot, str) or not raw_snapshot:
        raise MergeSnapshotError("stored merge snapshot is empty")
    try:
        obj = json.loads(raw_snapshot)
    except (TypeError, ValueError) as e:
        raise MergeSnapshotError(f"stored merge snapshot is not valid JSON: {e}") from e
    if not isinstance(obj, dict):
        raise MergeSnapshotError("stored merge snapshot is not a JSON object")
    row_snap_ver = row.get("snapshot_version")
    row_algo_ver = row.get("merge_algo_version")
    row_schema_ver = row.get("schema_version")
    row_sha = row.get("snapshot_sha256")
    for label, val, max_ver in (
            ("snapshot_version", row_snap_ver, MERGE_SNAPSHOT_VERSION),
            ("merge_algo_version", row_algo_ver, MERGE_ALGO_VERSION),
            ("schema_version", row_schema_ver, SCHEMA_VERSION)):
        if val is None:
            continue
        if not _is_int(val) or val < 0:
            raise MergeSnapshotError(f"invalid merge_log.{label} {val!r}")
        if val > max_ver:
            raise MergeSnapshotError(
                f"unsupported {label} {val} (max {max_ver})")

    if "format" in obj:
        if obj["format"] != MERGE_SNAPSHOT_FORMAT:
            raise MergeSnapshotError(
                f"unknown snapshot format {obj['format']!r} (no migrator)")
        version = obj.get("version")
        if not _is_int(version) or version < 1:
            raise MergeSnapshotError(
                f"invalid snapshot version {version!r}")
        if version > MERGE_SNAPSHOT_VERSION:
            raise MergeSnapshotError(
                f"unsupported snapshot version {version} (max "
                f"{MERGE_SNAPSHOT_VERSION})")
        if version != MERGE_SNAPSHOT_VERSION:
            raise MergeSnapshotError(
                f"no migrator registered for snapshot version {version}")
        if not _is_int(row_snap_ver) or row_snap_ver != version:
            raise MergeSnapshotError(
                "merge_log.snapshot_version is missing or does not match "
                "snapshot.version")
        if not _is_int(obj.get("schema_version")) or \
                obj["schema_version"] != SCHEMA_VERSION:
            raise MergeSnapshotError(
                f"invalid or unsupported snapshot.schema_version "
                f"{obj.get('schema_version')!r}")
        if not _is_int(obj.get("merge_algo_version")) or \
                obj["merge_algo_version"] != MERGE_ALGO_VERSION:
            raise MergeSnapshotError(
                f"invalid or unsupported snapshot.merge_algo_version "
                f"{obj.get('merge_algo_version')!r}")
        if not _is_int(row_schema_ver) or \
                row_schema_ver != obj.get("schema_version"):
            raise MergeSnapshotError(
                "merge_log.schema_version is missing or does not match snapshot")
        if not _is_int(row_algo_ver) or \
                row_algo_ver != obj.get("merge_algo_version"):
            raise MergeSnapshotError(
                "merge_log.merge_algo_version is missing or does not match "
                "snapshot")
        if not row_sha:
            raise MergeSnapshotError(
                "merge_log.snapshot_sha256 is missing for a current snapshot")
        actual = snapshot_sha256(raw_snapshot)
        if row_sha != actual:
            raise MergeSnapshotError(
                "snapshot_sha256 does not match the stored snapshot bytes")
        try:
            canonical = canonical_snapshot_text(obj)
        except MergeSnapshotError:
            raise
        if raw_snapshot != canonical:
            raise MergeSnapshotError(
                "stored snapshot is not canonical JSON (unexpected bytes)")
        validate_snapshot(obj, merge_log_row=row)
        return {"snapshot": obj, "text": canonical, "sha256": actual,
                "migrated": False}

    if "snapshot_format" in obj:
        fmt = obj["snapshot_format"]
        migrator = SNAPSHOT_MIGRATORS.get(fmt)
        if migrator is None:
            raise MergeSnapshotError(
                f"unknown snapshot_format {fmt!r} (no migrator registered)")
        if fmt == "legacy-v1-dict":
            migrator(obj, merge_log_row=row)  # always raises (not restorable)
        norm = migrator(obj, merge_log_row=row)
        text = canonical_snapshot_text(norm)
        sha = snapshot_sha256(text)
        if row_sha and row_sha != sha:
            raise MergeSnapshotError(
                "snapshot_sha256 does not match the migrated snapshot")
        validate_snapshot(norm, merge_log_row=row)
        return {"snapshot": norm, "text": text, "sha256": sha,
                "migrated": True}

    if "drop" in obj and "keep" in obj:
        SNAPSHOT_MIGRATORS["legacy-v1-dict"](obj, merge_log_row=row)
    raise MergeSnapshotError(
        "stored merge snapshot has no recognised format (missing 'format')")
