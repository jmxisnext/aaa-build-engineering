"""Content-addressable store + cook-key index -- the incremental-cook engine.

Two parts working together:
  * CAS store    -- cooked blobs written as <cooked_dir>/<output_hash>.<ext>, so identical
                    outputs dedupe to a single file.
  * cook index   -- <cooked_dir>/.cookindex.json mapping cook_key -> {outputHash, ext, size},
                    persisted across runs. An unchanged cook_key whose blob still exists is a
                    HIT: cook_or_reuse returns the known result WITHOUT running the cook fn.

Integrity: the store never trusts a blob just because a file with its name exists. A HIT
requires the blob's on-disk size to match the index; on a miss the existing blob is
re-hashed before the CAS dedupe skips the write, and blobs are written temp-then-rename so
an interrupted cook cannot leave a truncated file under a valid hash name. (A same-size
bit-flip is only caught on the miss path, i.e. by --force -- hits stay stat-only, cheap.)
The index itself is also saved temp-then-rename, and an index that can't be read (truncated,
not JSON, not an object) is treated as empty: the run cooks cold and rewrites it, instead
of crashing every cook until someone deletes the file by hand.

Orphaned blobs/keys (left when an input changes) are not garbage-collected in this slice --
they are harmless (the .toc only references current assets). GC is a future add.
"""
import json
import os
import sys
from dataclasses import dataclass

from . import hashing

INDEX_NAME = ".cookindex.json"


@dataclass
class CacheResult:
    output_hash: str
    size: int
    hit: bool
    ext: str


class Cache:
    def __init__(self, cooked_dir, load_index=True):
        self.dir = cooked_dir
        os.makedirs(cooked_dir, exist_ok=True)
        self.index_path = os.path.join(cooked_dir, INDEX_NAME)
        self._index = {}
        # load_index=False => every lookup misses (a forced/clean re-cook)
        if load_index and os.path.exists(self.index_path):
            self._index = self._load_index(self.index_path)

    @staticmethod
    def _load_index(path):
        """The persisted index, or {} (a cold cook) if it can't be trusted."""
        try:
            with open(path, "r", encoding="utf-8") as f:
                index = json.load(f)
        except (OSError, ValueError) as e:  # JSONDecodeError/UnicodeDecodeError are ValueErrors
            sys.stderr.write(f"cooker: unreadable cook index {path} ({e}); cooking cold\n")
            return {}
        if not isinstance(index, dict):
            sys.stderr.write(f"cooker: cook index {path} is not a JSON object; cooking cold\n")
            return {}
        return index

    def blob_path(self, output_hash, ext):
        return os.path.join(self.dir, f"{output_hash}.{ext}")

    def cook_or_reuse(self, cook_key, ext, cook_fn):
        """Return the cooked result for cook_key, running cook_fn only on a miss."""
        entry = self._reusable(cook_key)
        if entry:
            return CacheResult(entry["outputHash"], entry["size"], True, entry["ext"])

        data = cook_fn()
        output_hash = hashing.output_hash(data)
        blob = self.blob_path(output_hash, ext)
        # CAS dedupe -- don't rewrite an identical blob. "Identical" is verified by content,
        # not by filename: a truncated/corrupt file squatting on the hash name is replaced.
        if not self._blob_intact(blob, output_hash):
            self._write_atomic(blob, data)
        self._index[cook_key] = {"outputHash": output_hash, "ext": ext, "size": len(data)}
        return CacheResult(output_hash, len(data), False, ext)

    def would_hit(self, cook_key):
        """Return the cached output_hash for cook_key if a reusable blob exists, else None.
        Read-only: never cooks, never writes -- the --dry-run primitive."""
        entry = self._reusable(cook_key)
        return entry["outputHash"] if entry else None

    def _reusable(self, cook_key):
        """The index entry for cook_key iff its blob is on disk at the recorded size."""
        entry = self._index.get(cook_key)
        if not entry:
            return None
        try:
            size = os.path.getsize(self.blob_path(entry["outputHash"], entry["ext"]))
            return entry if size == entry["size"] else None
        except (OSError, KeyError, TypeError):  # missing blob, or a malformed entry
            return None

    @staticmethod
    def _blob_intact(blob, output_hash):
        try:
            with open(blob, "rb") as f:
                return hashing.output_hash(f.read()) == output_hash
        except OSError:
            return False

    @staticmethod
    def _write_atomic(path, data):
        """Write via a temp file + rename, so a crash mid-write never leaves a partial blob
        under its final (hash) name."""
        tmp = f"{path}.{os.getpid()}.tmp"
        try:
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise

    def save(self):
        # sorted keys -> deterministic index file; temp-then-rename so a crash mid-save
        # leaves the previous index in place, never a truncated one.
        data = json.dumps(self._index, indent=2, sort_keys=True).encode("utf-8")
        self._write_atomic(self.index_path, data)
