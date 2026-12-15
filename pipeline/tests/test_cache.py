"""cooker.cache: content-addressable store + cook-key index (the incremental skip)."""
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cooker import cache  # noqa: E402


class Counter:
    """A cook function that records how many times it actually ran."""
    def __init__(self, payload):
        self.payload = payload
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.payload


class TestCache(unittest.TestCase):
    def test_first_cook_is_a_miss_and_stores_a_blob(self):
        with tempfile.TemporaryDirectory() as d:
            c = cache.Cache(d)
            fn = Counter(b"cooked-bytes")
            r = c.cook_or_reuse("key1", "tex", fn)
            self.assertFalse(r.hit)
            self.assertEqual(fn.calls, 1)
            self.assertEqual(r.size, len(b"cooked-bytes"))
            self.assertTrue(os.path.exists(os.path.join(d, r.output_hash + ".tex")))

    def test_same_key_is_a_hit_without_recooking(self):
        with tempfile.TemporaryDirectory() as d:
            c = cache.Cache(d)
            fn = Counter(b"x")
            first = c.cook_or_reuse("key1", "tex", fn)
            second = c.cook_or_reuse("key1", "tex", fn)
            self.assertTrue(second.hit)
            self.assertEqual(fn.calls, 1)  # NOT re-run
            self.assertEqual(second.output_hash, first.output_hash)

    def test_changed_key_recooks(self):
        with tempfile.TemporaryDirectory() as d:
            c = cache.Cache(d)
            r1 = c.cook_or_reuse("key1", "tex", Counter(b"aaa"))
            r2 = c.cook_or_reuse("key2", "tex", Counter(b"bbb"))
            self.assertFalse(r2.hit)
            self.assertNotEqual(r1.output_hash, r2.output_hash)

    def test_index_persists_across_instances(self):
        with tempfile.TemporaryDirectory() as d:
            c1 = cache.Cache(d)
            c1.cook_or_reuse("key1", "tex", Counter(b"data"))
            c1.save()
            # a fresh Cache (new run) should hit from the persisted index
            c2 = cache.Cache(d)
            fn = Counter(b"data")
            r = c2.cook_or_reuse("key1", "tex", fn)
            self.assertTrue(r.hit)
            self.assertEqual(fn.calls, 0)  # never had to cook

    def test_missing_blob_is_a_miss_and_recooks(self):
        # The cache's warm-hit requires BOTH the index entry AND the backing blob on
        # disk. If the blob is gone (truncated/lost artifact) the key must MISS and
        # recook, never crash. This is the safety the warm-cache round-trip relies on.
        with tempfile.TemporaryDirectory() as d:
            c1 = cache.Cache(d)
            r1 = c1.cook_or_reuse("key1", "tex", Counter(b"data"))
            c1.save()
            os.remove(c1.blob_path(r1.output_hash, "tex"))   # blob vanishes; index remains
            c2 = cache.Cache(d)
            self.assertIsNone(c2.would_hit("key1"))           # read-only path: miss
            fn = Counter(b"data")
            r2 = c2.cook_or_reuse("key1", "tex", fn)
            self.assertFalse(r2.hit)                          # recooked, not crashed
            self.assertEqual(fn.calls, 1)

    def test_identical_output_dedupes_to_one_blob(self):
        with tempfile.TemporaryDirectory() as d:
            c = cache.Cache(d)
            r1 = c.cook_or_reuse("key1", "tex", Counter(b"same"))
            r3 = c.cook_or_reuse("key3", "tex", Counter(b"same"))  # different key, same bytes
            self.assertEqual(r1.output_hash, r3.output_hash)
            blobs = [f for f in os.listdir(d) if f.endswith(".tex")]
            self.assertEqual(len(blobs), 1)  # CAS dedupe

    def test_would_hit_is_readonly_and_matches_cook_or_reuse(self):
        with tempfile.TemporaryDirectory() as d:
            c = cache.Cache(d)
            self.assertIsNone(c.would_hit("k1"))               # empty index -> miss
            fn = Counter(b"data")
            r = c.cook_or_reuse("k1", "bin", fn)               # populate
            self.assertEqual(c.would_hit("k1"), r.output_hash) # now a hit
            self.assertEqual(fn.calls, 1)                      # would_hit did NOT cook
            self.assertIsNone(c.would_hit("nope"))             # unknown key -> miss


class TestCacheIntegrity(unittest.TestCase):
    """Regression: a truncated blob under a valid hash name used to be reused forever --
    reported as a HIT, and not even --force repaired it (the dedupe skipped the write)."""

    def _cook(self, d, payload=b"cooked-bytes-0123456789", load_index=True):
        c = cache.Cache(d, load_index=load_index)
        fn = Counter(payload)
        r = c.cook_or_reuse("key1", "tex", fn)
        c.save()
        return c, fn, r

    def _read(self, path):
        with open(path, "rb") as f:
            return f.read()

    def test_truncated_blob_is_a_miss_and_gets_repaired(self):
        with tempfile.TemporaryDirectory() as d:
            _, _, first = self._cook(d)
            blob = os.path.join(d, first.output_hash + ".tex")
            with open(blob, "wb") as f:
                f.write(b"cooked")  # interrupted write / truncation

            c2, fn2, second = self._cook(d)
            self.assertFalse(second.hit)
            self.assertEqual(fn2.calls, 1)
            self.assertEqual(self._read(blob), b"cooked-bytes-0123456789")

    def test_would_hit_rejects_truncated_blob(self):
        with tempfile.TemporaryDirectory() as d:
            _, _, first = self._cook(d)
            with open(os.path.join(d, first.output_hash + ".tex"), "wb") as f:
                f.write(b"")
            self.assertIsNone(cache.Cache(d).would_hit("key1"))

    def test_force_repairs_same_size_corruption(self):
        with tempfile.TemporaryDirectory() as d:
            payload = b"cooked-bytes-0123456789"
            _, _, first = self._cook(d, payload)
            blob = os.path.join(d, first.output_hash + ".tex")
            with open(blob, "wb") as f:
                f.write(b"X" * len(payload))  # bit rot: right size, wrong bytes

            self._cook(d, payload, load_index=False)  # --force
            self.assertEqual(self._read(blob), payload)

    def test_failed_write_leaves_no_partial_blob(self):
        with tempfile.TemporaryDirectory() as d:
            c = cache.Cache(d)
            real_replace = os.replace

            def boom(src, dst):
                raise OSError("disk full")

            os.replace = boom
            try:
                with self.assertRaises(OSError):
                    c.cook_or_reuse("key1", "tex", Counter(b"payload"))
            finally:
                os.replace = real_replace
            self.assertEqual(os.listdir(d), [])  # no blob, no temp litter


class TestIndexIntegrity(unittest.TestCase):
    """Regression: save() wrote .cookindex.json in place, and the loader called json.load
    unguarded. A cook killed mid-save left a truncated index, and every later cook crashed
    with a JSONDecodeError until someone deleted the file by hand."""

    def _index(self, d):
        return os.path.join(d, cache.INDEX_NAME)

    def _write_index(self, d, text):
        with open(self._index(d), "w", encoding="utf-8") as f:
            f.write(text)

    def _quiet_cache(self, d):
        with mock.patch.object(cache.sys, "stderr", io.StringIO()) as err:
            return cache.Cache(d), err.getvalue()

    def test_truncated_index_cooks_cold_and_is_rewritten(self):
        with tempfile.TemporaryDirectory() as d:
            self._write_index(d, '{"key1": {"outputHash": "ab')
            c, warning = self._quiet_cache(d)
            self.assertIn("cooking cold", warning)
            fn = Counter(b"data")
            self.assertFalse(c.cook_or_reuse("key1", "tex", fn).hit)
            self.assertEqual(fn.calls, 1)
            c.save()
            self.assertTrue(cache.Cache(d).cook_or_reuse("key1", "tex", fn).hit)

    def test_non_object_index_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            self._write_index(d, "[]")
            c, warning = self._quiet_cache(d)
            self.assertIn("not a JSON object", warning)
            self.assertIsNone(c.would_hit("key1"))

    def test_malformed_entry_is_a_miss(self):
        with tempfile.TemporaryDirectory() as d:
            self._write_index(d, '{"key1": {"outputHash": "ab"}, "key2": "junk"}')
            c = cache.Cache(d)
            self.assertIsNone(c.would_hit("key1"))
            self.assertIsNone(c.would_hit("key2"))
            fn = Counter(b"data")
            self.assertFalse(c.cook_or_reuse("key1", "tex", fn).hit)
            self.assertEqual(fn.calls, 1)

    def test_failed_save_keeps_the_previous_index(self):
        with tempfile.TemporaryDirectory() as d:
            c = cache.Cache(d)
            c.cook_or_reuse("key1", "tex", Counter(b"one"))
            c.save()
            with open(self._index(d), "rb") as f:
                before = f.read()
            c.cook_or_reuse("key2", "tex", Counter(b"two"))
            with mock.patch.object(cache.os, "replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    c.save()
            with open(self._index(d), "rb") as f:
                self.assertEqual(f.read(), before)
            self.assertFalse([n for n in os.listdir(d) if n.endswith(".tmp")])


if __name__ == "__main__":
    unittest.main()
