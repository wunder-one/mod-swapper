from __future__ import annotations

import logging
from typing import Iterable, Literal, TypedDict

from storage.blob_store import BlobStore
from config.manifest import Manifest, ManifestEntry
from constants import PROFILES_SNAPSHOT_DIR
from functions.manifest import (
    create_filename_hash_dict,
    load_global_manifest,
    load_profile_manifest,
)

logger = logging.getLogger(__name__)


class CleanupItem(TypedDict):
    """One blob within a versioned cleanup group."""

    hash: str
    disposition: Literal["keep", "delete"]
    version: str
    size: int


class CleanupGroup(TypedDict):
    """Blobs grouped for presentation in the blob cleanup dialog.

    Versioned groups (``has_version_info``) list individual blobs with their
    versions. Unversioned groups aggregate referenced/orphan counts by filename.
    ``delete_hashes`` lists the orphan blob hashes the user would be deleting.
    """

    key: str
    name: str
    author: str | None
    has_version_info: bool
    items: list[CleanupItem]
    keep_count: int
    delete_count: int
    delete_size: int
    delete_hashes: list[str]


def _hash_from_ref(blob_ref: str) -> str:
    """Normalize a manifest blob ref (``ab\\cdef...``) into its hash."""
    return blob_ref.replace("\\", "").replace("/", "")


def collect_referenced_hashes(profiles_dir=PROFILES_SNAPSHOT_DIR) -> set[str]:
    """Collect the set of blob hashes referenced by any profile manifest."""
    referenced: set[str] = set()
    if not profiles_dir.is_dir():
        return referenced
    for profile_dir in profiles_dir.iterdir():
        if not profile_dir.is_dir():
            continue
        manifest_path = profile_dir / "manifest.json"
        if not manifest_path.exists():
            continue
        profile_manifest = load_profile_manifest(profile_dir)
        for blob_ref in profile_manifest.get("targets", {}).values():
            referenced.add(_hash_from_ref(blob_ref))
    return referenced


def _entry_version(entry: ManifestEntry) -> str | None:
    """Return the mod version to display, or None when no version info exists."""
    metadata = entry.get("mod_metadata")
    if not metadata:
        return None
    version = (metadata.get("version") or "").strip()
    return version or None


def build_cleanup_groups(
    manifest: Manifest, referenced: set[str], filename_hash_dict=None
) -> list[CleanupGroup]:
    """Group every blob in the global manifest into cleanup groups.

    A blob's disposition depends solely on whether any profile manifest
    references it. Groups that contain nothing to delete are omitted.

    ``filename_hash_dict`` (hash -> filename, from profile manifests) provides a
    friendlier display name for entries whose own filename is missing.
    """
    filename_hash_dict = filename_hash_dict or {}
    versioned: dict[str, CleanupGroup] = {}
    unversioned: dict[str, CleanupGroup] = {}

    for hash, entry in manifest["entries"].items():
        disposition: Literal["keep", "delete"] = (
            "keep" if hash in referenced else "delete"
        )
        size = entry.get("size") or 0
        metadata = entry.get("mod_metadata")
        name = metadata.get("name") if metadata else None
        author = metadata.get("author") if metadata else None
        version = _entry_version(entry)

        if name and version:
            key = f"mod:{metadata.get('uuid') or name}"
            group = versioned.get(key)
            if group is None:
                group = CleanupGroup(
                    key=key,
                    name=name,
                    author=author or None,
                    has_version_info=True,
                    items=[],
                    keep_count=0,
                    delete_count=0,
                    delete_size=0,
                    delete_hashes=[],
                )
                versioned[key] = group
            group["items"].append(
                CleanupItem(
                    hash=hash, disposition=disposition, version=version, size=size
                )
            )
            if disposition == "delete":
                group["delete_count"] += 1
                group["delete_size"] += size
                group["delete_hashes"].append(hash)
            else:
                group["keep_count"] += 1
        else:
            filename = entry.get("filename") or filename_hash_dict.get(hash)
            name = filename or f"Unknown file ({hash[:8]})"
            key = f"file:{name}"
            group = unversioned.get(key)
            if group is None:
                group = CleanupGroup(
                    key=key,
                    name=name,
                    author=None,
                    has_version_info=False,
                    items=[],
                    keep_count=0,
                    delete_count=0,
                    delete_size=0,
                    delete_hashes=[],
                )
                unversioned[key] = group
            if disposition == "keep":
                group["keep_count"] += 1
            else:
                group["delete_count"] += 1
                group["delete_size"] += size
                group["delete_hashes"].append(hash)

    groups: list[CleanupGroup] = []

    def _item_sort_key(item: CleanupItem) -> tuple[int, str]:
        metadata = manifest["entries"][item["hash"]].get("mod_metadata") or {}
        version64 = metadata.get("version64") or 0
        return (version64, item["version"])

    for group in versioned.values():
        if group["delete_count"] > 0:
            group["items"].sort(key=_item_sort_key, reverse=True)
            groups.append(group)

    for group in unversioned.values():
        if group["delete_count"] > 0:
            groups.append(group)

    groups.sort(key=lambda group: group["name"].lower())
    return groups


def compute_cleanup_groups() -> list[CleanupGroup]:
    """Build cleanup groups from the current global manifest and profiles."""
    manifest: Manifest = load_global_manifest()
    referenced = collect_referenced_hashes()
    filename_hash_dict = create_filename_hash_dict()
    return build_cleanup_groups(manifest, referenced, filename_hash_dict)


def delete_unused_blobs(
    store: BlobStore,
    hashes: Iterable[str],
    referenced: set[str] | None = None,
    manifest: Manifest | None = None,
) -> tuple[list[str], int]:
    """Delete unreferenced blobs and prune their global manifest entries.

    Args:
        store: The blob store to delete from.
        hashes: Candidate blob hashes to delete.
        referenced: Hashes referenced by profiles. Recomputed when omitted.
        manifest: Global manifest to prune. Loaded when omitted; the caller is
            responsible for saving it afterwards.

    Returns:
        ``(deleted_hashes, freed_bytes)``. Blobs referenced by a profile are
        skipped, as are candidate hashes with no blob in the store (their
        stale manifest entries are pruned without freeing bytes).
    """
    if referenced is None:
        referenced = collect_referenced_hashes()
    if manifest is None:
        manifest = load_global_manifest()

    deleted: list[str] = []
    freed = 0
    for hash in hashes:
        if hash in referenced:
            logger.info("Keeping %s: referenced by a profile.", hash)
            continue
        entry = manifest["entries"].get(hash)
        if store.delete_blob(hash):
            freed += (entry.get("size") or 0) if entry else 0
        else:
            logger.warning("No blob file in store for %s; pruning stale entry.", hash)
        manifest["entries"].pop(hash, None)
        deleted.append(hash)
    return deleted, freed
