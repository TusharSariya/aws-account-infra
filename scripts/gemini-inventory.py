#!/usr/bin/env python3
"""Inventory finalized Gemini Studio snapshots without starting an application."""
import argparse
import base64
from collections import Counter
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys


CATALOG = "generated-images/library-index.sqlite"
TABLES = ("image_storage", "library_entries", "library_fts", "compression_jobs",
          "remote_ops", "catalog_backups")
CHAT_ID = re.compile(r"[A-Za-z0-9_-]+")
ASSET_NAME = re.compile(r"[A-Za-z0-9_.-]+")
STATUSES = ("pending", "running", "failed", "done")


class InventoryError(Exception):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False,
                      separators=(",", ":")).encode("ascii")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def file_manifest(root):
    entries = {}
    for tree in ("generated-images", "saved-chats"):
        start = root / tree
        if not start.exists() and not start.is_symlink():
            continue
        if start.is_symlink() or not start.is_dir():
            raise InventoryError("Snapshot dataset is not a directory")
        for folder, directories, files in os.walk(start, onerror=raise_walk_error):
            if any((Path(folder) / name).is_symlink() for name in directories):
                raise InventoryError("Snapshot contains a symbolic link")
            for name in files:
                path = Path(folder) / name
                if path.is_symlink() or not path.is_file():
                    raise InventoryError("Snapshot contains an unsupported file type")
                relative = path.relative_to(root).as_posix()
                if relative in {CATALOG + suffix for suffix in ("-wal", "-shm", "-journal")}:
                    raise InventoryError("Use a finalized SQLite backup without sidecar files")
                if relative != CATALOG:
                    with path.open("rb") as stream:
                        entries[relative] = {
                            "bytes": os.fstat(stream.fileno()).st_size,
                            "sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
                        }
    return entries


def raise_walk_error(error):
    raise error


def read_json(path):
    return json.loads(path.read_bytes())


def chat_counts(root, files, counts, gaps):
    index_path = "saved-chats/index.json"
    if index_path not in files:
        gaps["missing_chat_index"] += 1
        return
    indexed = {}
    for row in read_json(root / index_path)["chats"]:
        chat_id = row["id"]
        if not CHAT_ID.fullmatch(chat_id) or chat_id == "index" or chat_id in indexed:
            gaps["invalid_or_duplicate_chat_index_id"] += 1
            continue
        indexed[chat_id] = row
    counts["indexed_chats"] = len(indexed)
    for chat_id, summary in indexed.items():
        path = f"saved-chats/{chat_id}.json"
        if path not in files:
            gaps["missing_chat_session"] += 1
            continue
        session = read_json(root / path)
        messages = session["messages"]
        if (any(session.get(key) != summary.get(key) for key in
                ("id", "name", "updatedAt", "modelId"))
                or len(messages) != summary.get("messageCount")
                or not session.get("createdAt") or not isinstance(session.get("paramValues"), dict)):
            gaps["inconsistent_chat_summary"] += 1
        counts["saved_chats"] += 1
        counts["chat_messages"] += len(messages)
        for message in messages:
            counts["chat_tool_events"] += len(message.get("toolEvents", []))
            for attachment in message.get("images", []):
                counts["chat_attachments"] += 1
                try:
                    counts["chat_attachment_bytes"] += len(base64.b64decode(attachment["base64"], validate=True))
                except (KeyError, ValueError, TypeError):
                    gaps["malformed_chat_attachment"] += 1
    expected = {index_path, *(f"saved-chats/{chat_id}.json" for chat_id in indexed)}
    gaps["unindexed_chat_files"] = sum(
        path.startswith("saved-chats/") and path not in expected for path in files
    )


def encoded_sqlite(value):
    if isinstance(value, bytes):
        return {"blob_sha256": hashlib.sha256(value).hexdigest(), "bytes": len(value)}
    return value


def read_catalog(root, counts, gaps):
    path = root / CATALOG
    if not path.is_file():
        gaps["missing_catalog"] += 1
        return {}, {}
    rows = {}
    tables = {}
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as database:
        database.row_factory = sqlite3.Row
        database.execute("PRAGMA temp_store=MEMORY")
        if database.execute("PRAGMA quick_check").fetchall()[0][0] != "ok":
            raise InventoryError("SQLite quick check failed")
        available = {row[0] for row in database.execute("SELECT name FROM sqlite_schema")}
        for name in TABLES:
            if name not in available:
                gaps[f"missing_table_{name}"] += 1
                continue
            # Names are defined by TABLES, never taken from the inspected database.
            if name == "library_fts":
                # Read the stored FTS index through fts5vocab. A SELECT against
                # an external-content FTS table would read the source table.
                database.execute("CREATE VIRTUAL TABLE temp.terms USING fts5vocab(main, library_fts, 'instance')")
                index_hash = hashlib.sha256()
                term_count = 0
                for term in database.execute("""
                    SELECT term, entries.fileName, col, offset FROM temp.terms
                    LEFT JOIN library_entries AS entries ON entries.rowid = terms.doc
                    ORDER BY term, entries.fileName, col, offset
                """):
                    index_hash.update(canonical(list(term)) + b"\n")
                    term_count += 1
                    if term[1] is None:
                        gaps["search_terms_without_entry"] += 1
                tables[name] = {"terms": term_count, "sha256": index_hash.hexdigest()}
                counts["library_fts_term_occurrences"] = term_count
                continue
            rows[name] = [dict(row) for row in database.execute(f"SELECT * FROM {name}")]
            fingerprints = sorted(digest({key: encoded_sqlite(value) for key, value in row.items()})
                                  for row in rows[name])
            tables[name] = {"rows": len(fingerprints), "sha256": digest(fingerprints)}
            counts[f"{name}_rows"] = len(fingerprints)
    return rows, tables


def asset_counts(rows, collections, counts, gaps):
    files = collections["current"]
    catalog_names = set()
    search_names = {row["fileName"] for row in rows.get("library_entries", [])}
    for row in rows.get("image_storage", []):
        name = row["fileName"]
        if not ASSET_NAME.fullmatch(name) or name in {".", ".."}:
            gaps["invalid_catalog_filename"] += 1
            continue
        catalog_names.add(name)
        if row["deleted"]:
            counts["image_tombstones"] += 1
            continue
        counts["live_catalog_images"] += 1
        counts["archive_receipts"] += bool(row["archived"])
        counts["mirror_receipts"] += bool(row["handle"])
        counts["catalog_encoded_bytes"] += row["jxlBytes"] or 0
        counts["retained_images"] += bool(row["retained"])
        if name not in search_names:
            gaps["catalog_images_missing_search"] += 1
        metadata = f"generated-images/metadata/{name}.meta.json"
        if metadata not in files:
            gaps["catalog_images_missing_metadata"] += 1
        for relative, sha, needs_copy, kind in (
            (f"generated-images/images/{name}", row["sourceHash"], not row["archived"], "original"),
            (f"generated-images/jpegxl-max/images/{name}.jxl", row["jxlHash"],
             bool(row["jxlHash"]) and not row["handle"], "encoded"),
        ):
            current = files.get(relative)
            if current and sha and current["sha256"] != sha:
                gaps[f"mismatched_local_{kind}"] += 1
            if needs_copy and not current:
                gaps[f"pending_{kind}_missing_current_bytes"] += 1
            for label, entries in collections.items():
                entry = entries.get(relative)
                if entry and sha and entry["sha256"] == sha:
                    counts[f"{label}_verified_{kind}_copies"] += 1
    gaps["search_rows_without_catalog"] = len(search_names - catalog_names)
    for relative in files:
        prefix = "generated-images/images/"
        if relative.startswith(prefix) and relative.removeprefix(prefix) not in catalog_names:
            gaps["unregistered_originals"] += 1


def inventory(current, retained=None, independent=None):
    collections = {"current": file_manifest(current)}
    for label, root in (("retained", retained), ("independent", independent)):
        if root is not None:
            collections[label] = file_manifest(root)
    counts = Counter()
    gaps = Counter()
    for label, entries in collections.items():
        counts[f"{label}_files"] = len(entries)
        counts[f"{label}_bytes"] = sum(entry["bytes"] for entry in entries.values())
    files = collections["current"]
    chat_counts(current, files, counts, gaps)
    rows, tables = read_catalog(current, counts, gaps)
    catalogs = {"current": tables}
    for label, root in (("retained", retained), ("independent", independent)):
        if root is not None:
            copy_counts, copy_gaps = Counter(), Counter()
            _, catalogs[label] = read_catalog(root, copy_counts, copy_gaps)
            counts.update({f"{label}_{key}": value for key, value in copy_counts.items()})
            gaps.update({f"{label}_{key}": value for key, value in copy_gaps.items()})
    asset_counts(rows, collections, counts, gaps)
    for table in ("compression_jobs", "remote_ops"):
        for row in rows.get(table, []):
            status = row["status"]
            if status in STATUSES:
                counts[f"{table}_{status}"] += 1
            else:
                gaps[f"unknown_{table}_status"] += 1
    counts["compression_jobs_with_lease"] = sum(
        bool(row["lease_until"]) for row in rows.get("compression_jobs", [])
    )
    for section in ("images", "jpegxl-max/images", "metadata", "jpegxl-max/metadata",
                    "thumbnails", "videos", "video-metadata"):
        entries = [entry for relative, entry in files.items()
                   if relative.startswith(f"generated-images/{section}/")]
        label = section.replace("/", "_").replace("-", "_")
        counts[f"{label}_files"] = len(entries)
        counts[f"{label}_bytes"] = sum(entry["bytes"] for entry in entries)
    stars_path = "generated-images/stars.json"
    if stars_path in files:
        stars = read_json(current / stars_path)["entries"]
        counts["favorites"] = sum(bool(entry["starred"]) for entry in stars.values())
        counts["pending_favorites"] = sum(bool(entry.get("pending")) for entry in stars.values())
    summary = {"schema_version": 1, "coverage": sorted(collections),
               "counts": dict(counts), "gaps": {key: count for key, count in gaps.items() if count}}
    manifest = {"summary": summary, "files": collections, "catalog_tables": catalogs}
    manifest["logical_sha256"] = digest(manifest)
    summary = {**summary, "current_catalog_bytes": (current / CATALOG).stat().st_size
               if (current / CATALOG).is_file() else 0}
    return summary, manifest


def encrypt_manifest(manifest, recipient, output):
    # Write encrypted bytes only. O_EXCL also rejects preexisting symlinks.
    encrypted = subprocess.run(["age", "-r", recipient], input=canonical(manifest) + b"\n",
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True).stdout
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(encrypted)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("current", type=Path, help="read-only snapshot root")
    parser.add_argument("--retained", type=Path, help="older retained snapshot root")
    parser.add_argument("--independent", type=Path, help="independent snapshot root")
    parser.add_argument("--recipient", required=True, help="operator's age public recipient")
    parser.add_argument("--manifest", required=True, type=Path, help="new .age file outside input roots")
    args = parser.parse_args()
    try:
        roots = [root.resolve(strict=True) if root else None
                 for root in (args.current, args.retained, args.independent)]
        output = args.manifest.parent.resolve(strict=True) / args.manifest.name
        if output.suffix != ".age":
            raise InventoryError("Manifest output must use the .age suffix")
        if any(root and (not root.is_dir() or output.is_relative_to(root)) for root in roots):
            raise InventoryError("Snapshots must be directories and output must be outside them")
        selected = [root for root in roots if root]
        if len(set(selected)) != len(selected):
            raise InventoryError("Each supplied snapshot must have a distinct root")
        summary, manifest = inventory(*roots)
        encrypt_manifest(manifest, args.recipient, output)
    except InventoryError as error:
        print(f"Inventory failed: {error}", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        print("Inventory failed: invalid snapshot, encryption failure, or unavailable output", file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
