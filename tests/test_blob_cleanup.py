import pytest

from config.manifest import Manifest, ManifestEntry
from config.mod_metadata import ModMetadata
from storage.blob_store import BlobStore
from functions.blob_cleanup import (
    build_cleanup_groups,
    collect_referenced_hashes,
    delete_unused_blobs,
)

MOD_UUID = "11111111-2222-3333-4444-555555555555"


def _metadata(
    *,
    name: str = "Test Mod",
    uuid: str = MOD_UUID,
    author: str = "Test Author",
    version: str = "1.0.0.0",
    version64: int = 65536,
) -> ModMetadata:
    return ModMetadata(
        name=name,
        uuid=uuid,
        author=author,
        description="",
        version=version,
        version64=version64,
        tags=[],
    )


def _entry(
    filename: str = "mod.pak",
    mod_metadata: ModMetadata | None = None,
    size: int = 100,
) -> ManifestEntry:
    return ManifestEntry(filename=filename, size=size, mod_metadata=mod_metadata)


def _write_profile_manifest(profiles_dir, profile: str, targets: dict) -> None:
    profile_dir = profiles_dir / profile
    profile_dir.mkdir(parents=True)
    (profile_dir / "manifest.json").write_text(
        '{"version": 2, "targets": ' + str(targets).replace("'", '"') + "}",
        encoding="utf-8",
    )


class TestCollectReferencedHashes:
    def test_unions_targets_across_profiles(self, tmp_path):
        profiles = tmp_path / "profiles"
        _write_profile_manifest(
            profiles,
            "Main",
            {r"C:\Mods\a.pak": r"ab\cd123"},
        )
        _write_profile_manifest(
            profiles,
            "Testing",
            {r"C:\Mods\b.pak": "ef/gh456"},
        )

        referenced = collect_referenced_hashes(profiles)

        assert referenced == {"abcd123", "efgh456"}

    def test_skips_profiles_without_manifest(self, tmp_path):
        profiles = tmp_path / "profiles"
        _write_profile_manifest(profiles, "Main", {"x": r"ab\cd"})
        (profiles / "Broken").mkdir()
        (profiles / "notes.txt").write_text("not a profile")

        referenced = collect_referenced_hashes(profiles)

        assert referenced == {"abcd"}

    def test_empty_when_profiles_dir_missing(self, tmp_path):
        assert collect_referenced_hashes(tmp_path / "nope") == set()


class TestBuildCleanupGroups:
    def test_versioned_group_keeps_and_deletes(self):
        manifest = {
            "version": 1,
            "entries": {
                "hash-1": _entry(mod_metadata=_metadata(version="1.0.0.2", version64=65536)),
                "hash-2": _entry(mod_metadata=_metadata(version="1.0", version64=65537)),
                "hash-3": _entry(mod_metadata=_metadata(version="0.40.1", version64=40100)),
            },
        }
        # Version numbers don't sort version64-ascending on purpose: 1.0 (65537)
        # outranks 1.0.0.2 (65536) to prove sorting is by version64, not text.

        groups = build_cleanup_groups(manifest, referenced={"hash-1"})

        assert len(groups) == 1
        group = groups[0]
        assert group["name"] == "Test Mod"
        assert group["author"] == "Test Author"
        assert group["has_version_info"] is True
        assert [(i["version"], i["disposition"]) for i in group["items"]] == [
            ("1.0", "delete"),
            ("1.0.0.2", "keep"),
            ("0.40.1", "delete"),
        ]
        assert group["delete_count"] == 2
        assert group["delete_size"] == 200
        assert group["delete_hashes"] == ["hash-2", "hash-3"]

    def test_rollback_respected_delete_by_reference_only(self):
        manifest = {
            "version": 1,
            "entries": {
                "old-hash": _entry(
                    mod_metadata=_metadata(version="1.0", version64=65536)
                ),
                "new-hash": _entry(
                    mod_metadata=_metadata(version="2.0", version64=131072)
                ),
            },
        }

        # The user rolled back to 1.0; 2.0 is unreferenced and still marked for
        # deletion — usage decides, not version recency.
        groups = build_cleanup_groups(manifest, referenced={"old-hash"})

        assert [(i["version"], i["disposition"]) for i in groups[0]["items"]] == [
            ("2.0", "delete"),
            ("1.0", "keep"),
        ]

    def test_unversioned_group_counts_by_filename(self):
        manifest = {
            "version": 1,
            "entries": {
                "hash-1": _entry(filename="ELF_F_Fangs.GR2"),
                "hash-2": _entry(filename="ELF_F_Fangs.GR2"),
                "hash-3": _entry(filename="ELF_F_Fangs.GR2"),
            },
        }

        groups = build_cleanup_groups(manifest, referenced={"hash-1"})

        assert len(groups) == 1
        group = groups[0]
        assert group["name"] == "ELF_F_Fangs.GR2"
        assert group["author"] is None
        assert group["has_version_info"] is False
        assert group["keep_count"] == 1
        assert group["delete_count"] == 2
        assert group["delete_size"] == 200
        assert group["delete_hashes"] == ["hash-2", "hash-3"]

    def test_falls_back_to_unknown_label_when_filename_missing(self):
        manifest = {"version": 1, "entries": {"abcd1234rest": _entry(filename=None)}}

        groups = build_cleanup_groups(manifest, referenced=set())

        assert groups[0]["name"] == "Unknown file (abcd1234)"

    def test_filename_lookup_from_profiles_used_when_entry_name_missing(self):
        manifest = {"version": 1, "entries": {"abcd1234rest": _entry(filename=None)}}

        groups = build_cleanup_groups(
            manifest, referenced=set(), filename_hash_dict={"abcd1234rest": "Nice Name.pak"}
        )

        assert groups[0]["name"] == "Nice Name.pak"

    def test_groups_without_deletes_are_excluded(self):
        manifest = {
            "version": 1,
            "entries": {
                "hash-1": _entry(mod_metadata=_metadata()),
                "hash-2": _entry(
                    filename="other.GR2",
                    mod_metadata=_metadata(name="Other Mod", uuid="other-uuid"),
                ),
            },
        }

        groups = build_cleanup_groups(manifest, referenced={"hash-1", "hash-2"})

        assert groups == []


class TestDeleteUnusedBlobs:
    @pytest.fixture
    def store(self, tmp_path):
        return BlobStore(cache={}, store_dir=tmp_path / "store")

    @staticmethod
    def _store_blob(store: BlobStore, content: bytes) -> str:
        source = store.store_dir.parent / f"source-{content[:4].hex()}.bin"
        source.write_bytes(content)
        dest_rel, _ = store.store_file(source)
        return str(dest_rel).replace("\\", "").replace("/", "")

    def test_deletes_orphans_and_prunes_manifest(self, store):
        keep_hash = self._store_blob(store, b"kept content")
        delete_hash = self._store_blob(store, b"old content")
        delete_hash_2 = self._store_blob(store, b"older content")
        manifest = {
            "version": 1,
            "entries": {
                keep_hash: _entry(size=11),
                delete_hash: _entry(size=11),
                delete_hash_2: _entry(size=13),
            },
        }

        deleted, freed = delete_unused_blobs(
            store,
            [keep_hash, delete_hash, delete_hash_2],
            referenced={keep_hash},
            manifest=manifest,
        )

        assert deleted == [delete_hash, delete_hash_2]
        assert freed == 24
        assert store.has_blob(keep_hash)
        assert not store.has_blob(delete_hash)
        assert not store.has_blob(delete_hash_2)
        assert manifest["entries"] == {keep_hash: _entry(size=11)}

    def test_prunes_empty_shard_dir(self, store, tmp_path):
        orphan_hash = self._store_blob(store, b"orphan content")

        delete_unused_blobs(
            store, [orphan_hash], referenced=set(), manifest={"version": 1, "entries": {}}
        )

        shard_dir = store.store_dir / orphan_hash[:2]
        assert not shard_dir.exists()

    def test_skips_hashes_that_became_referenced(self, store):
        keep_hash = self._store_blob(store, b"kept content")
        manifest = {"version": 1, "entries": {keep_hash: _entry()}}

        deleted, freed = delete_unused_blobs(
            store,
            [keep_hash],
            referenced={keep_hash},
            manifest=manifest,
        )

        assert deleted == []
        assert freed == 0
        assert store.has_blob(keep_hash)
        assert keep_hash in manifest["entries"]

    def test_prunes_stale_entry_without_blob_file(self, store):
        missing_hash = "ab" + "cd" * 31
        manifest = {"version": 1, "entries": {missing_hash: _entry(size=999)}}

        deleted, freed = delete_unused_blobs(
            store, [missing_hash], referenced=set(), manifest=manifest
        )

        assert deleted == [missing_hash]
        assert freed == 0
        assert manifest["entries"] == {}

    def test_store_delete_blob_missing_returns_false(self, store):
        assert store.delete_blob("ab" + "cd" * 31) is False
