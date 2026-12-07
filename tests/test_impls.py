import collections
import pickle
import subprocess
import sys
import sysconfig
import time
import typing
from datetime import datetime, timedelta, timezone

import pytest

import cachebox

from . import mixins


class TestCache(
    mixins.InitializeMixin,
    mixins.InsertAndGetMixin,
    mixins.SetDefaultMixin,
    mixins.SetDefaultWithMixin,
    mixins.PopAndDeleteMixin,
    mixins.UpdateMixin,
    mixins.IntrospectionMixin,
    mixins.IterationMixin,
    mixins.DrainClearShrinkMixin,
    mixins.CopyMixin,
    mixins.GetSizeOfMixin,
    mixins.EdgeCasesMixin,
    mixins.IssuesMixin,
    mixins.FuzzyMixin,
):
    def create_cache(
        self,
        maxsize: int = 10,
        iterable: typing.Any = None,
        capacity: int = 0,
        getsizeof: typing.Any = None,
    ) -> cachebox.BaseCacheImpl:
        return cachebox.Cache(
            maxsize, iterable, capacity=capacity, getsizeof=getsizeof
        )

    def test_popitem_overflow_error(self):
        cache = self.create_cache()

        # cachebox.Cache does not have any algorithm to use
        with pytest.raises(OverflowError):
            cache.popitem()

    def test_insert_overflow_error(self):
        cache = self.create_cache(5)

        for i in range(5):
            cache.insert(i, i)

        with pytest.raises(OverflowError):
            cache.insert(6, 6)

        cache.insert(4, "A")  # <- Replacing should be OK

        # Try again with custom getsizeof
        cache = self.create_cache(5, getsizeof=lambda k, v: len(k))
        cache.insert("AA", 1)
        cache.insert("BBB", 1)  # <- Now is full

        assert cache.is_full()

        with pytest.raises(OverflowError):
            cache.insert("NEW", 1)

        cache.insert("AA", "A")  # <- Replacing should be OK

    def test_update_overflow_error(self):
        with pytest.raises(OverflowError):
            self.create_cache(5, {i: i for i in range(6)})

        cache = self.create_cache(5)
        cache.update({i: i for i in range(5)})  # <- Now is full

        with pytest.raises(OverflowError):
            cache.insert(6, 6)

        with pytest.raises(OverflowError):
            cache.update({10: 10})

        # Replacing should be OK
        cache.update({i: i for i in range(5)})


class TestFIFOCache(
    mixins.InitializeMixin,
    mixins.InsertAndGetMixin,
    mixins.PopitemMixin,
    mixins.SetDefaultMixin,
    mixins.SetDefaultWithMixin,
    mixins.PopAndDeleteMixin,
    mixins.UpdateMixin,
    mixins.IntrospectionMixin,
    mixins.IterationMixin,
    mixins.DrainClearShrinkMixin,
    mixins.CopyMixin,
    mixins.GetSizeOfMixin,
    mixins.EdgeCasesMixin,
    mixins.IssuesMixin,
    mixins.FuzzyMixin,
):
    def create_cache(
        self,
        maxsize: int = 10,
        iterable: typing.Any = None,
        capacity: int = 0,
        getsizeof: typing.Any = None,
    ) -> cachebox.FIFOCache:
        return cachebox.FIFOCache(
            maxsize,
            iterable,
            capacity=capacity,
            getsizeof=getsizeof,
        )


class TestFIFOCachePolicy(mixins.BaseMixin):
    def create_cache(
        self,
        maxsize: int = 10,
        iterable: typing.Any = None,
        capacity: int = 0,
        getsizeof: typing.Any = None,
    ) -> cachebox.FIFOCache:
        return cachebox.FIFOCache(
            maxsize,
            iterable,
            capacity=capacity,
            getsizeof=getsizeof,
        )

    def test_iterator_len_correct_across_ring_wrap(self):
        """Evictions wrap the ring buffer; len() must stay correct after every next()."""
        cache = self.create_cache(5)
        for i in range(9):
            cache.insert(f"k{i}", i)

        it = cache.keys()
        for left in range(len(cache), 0, -1):
            assert len(it) == left
            next(it)

        assert len(it) == 0

    def test_oldest_item_evicted_on_overflow(self):
        """When capacity is exceeded, the first inserted key must be evicted."""
        cache = self.create_cache(3, [(1, "a"), (2, "b"), (3, "c")])
        cache[4] = "d"  # triggers eviction of key 1
        assert 1 not in cache
        assert 4 in cache

    def test_eviction_is_strictly_insertion_ordered(self):
        """Keys evict in the exact order they were inserted, not access order."""
        cache = self.create_cache(3, [(1, "a"), (2, "b"), (3, "c")])

        cache[4] = "d"  # evicts 1
        cache[5] = "e"  # evicts 2
        cache[6] = "f"  # evicts 3

        assert 1 not in cache
        assert 2 not in cache
        assert 3 not in cache
        assert {4, 5, 6} == set(cache.keys())

    def test_accessing_key_does_not_reset_eviction_priority(self):
        """
        Unlike LRU, a cache hit must NOT push the key to the back.
        Key 1 is accessed repeatedly but must still be the first evicted.
        """
        cache = self.create_cache(3, [(1, "a"), (2, "b"), (3, "c")])

        _ = cache[1]
        _ = cache[1]
        _ = cache[1]

        cache[4] = "d"  # must still evict key 1
        assert 1 not in cache

    def test_overwriting_existing_key_does_not_change_eviction_order(self):
        """
        Updating the value of an existing key must NOT change its insertion
        position in the eviction queue.
        """
        cache = self.create_cache(3, [(1, "a"), (2, "b"), (3, "c")])

        cache[1] = "updated"  # update, not a new insertion
        cache[4] = "d"  # must still evict key 1

        assert 1 not in cache
        assert cache[4] == "d"

    def test_popitem_removes_oldest(self):
        """popitem() must always remove and return the oldest inserted entry."""
        cache = self.create_cache(3, [(10, "x"), (20, "y"), (30, "z")])
        key, value = cache.popitem()
        assert key == 10
        assert value == "x"

    def test_popitem_successive_calls_follow_fifo(self):
        """Successive popitem() calls must yield keys in insertion order."""
        insertion_order = [(1, "a"), (2, "b"), (3, "c"), (4, "d")]
        cache = self.create_cache(4, insertion_order)
        popped_keys = [cache.popitem()[0] for _ in range(4)]
        assert popped_keys == [1, 2, 3, 4]

    def test_drain_removes_n_oldest(self):
        """drain(n) must remove exactly n items, oldest-first."""
        cache = self.create_cache(5, [(i, str(i)) for i in range(1, 6)])
        removed = cache.drain(3)
        assert removed == 3
        assert 1 not in cache
        assert 2 not in cache
        assert 3 not in cache
        assert 4 in cache
        assert 5 in cache

    def test_first_returns_oldest_key(self):
        cache = self.create_cache(3, [(7, "a"), (8, "b"), (9, "c")])
        assert cache.first() == 7

    def test_last_returns_newest_key(self):
        cache = self.create_cache(3, [(7, "a"), (8, "b"), (9, "c")])
        assert cache.last() == 9

    def test_first_with_positive_n_browses_in_insertion_order(self):
        """first(n) must walk forward through insertion order."""
        cache = self.create_cache(
            4, [(10, "a"), (20, "b"), (30, "c"), (40, "d")]
        )
        assert cache.first(0) == 10
        assert cache.first(1) == 20
        assert cache.first(2) == 30
        assert cache.first(3) == 40

    def test_first_with_negative_n_browses_from_end(self):
        """first(-1) is an alias for last(); first(-2) is the second newest."""
        cache = self.create_cache(
            4, [(10, "a"), (20, "b"), (30, "c"), (40, "d")]
        )
        assert cache.first(-1) == 40
        assert cache.first(-2) == 30

    def test_first_after_eviction_reflects_new_head(self):
        """After an eviction, first() must return the new oldest key."""
        cache = self.create_cache(3, [(1, "a"), (2, "b"), (3, "c")])
        cache[4] = "d"  # evicts key 1
        assert cache.first() == 2

    def test_last_after_insertion_reflects_new_tail(self):
        cache = self.create_cache(3, [(1, "a"), (2, "b"), (3, "c")])
        cache[4] = "d"
        assert cache.last() == 4

    def test_first_on_single_element_cache(self):
        cache = self.create_cache(1, [(42, "only")])
        assert cache.first() == 42
        assert cache.last() == 42

    def test_first_raise_indexerror_on_empty_cache(self):
        cache = self.create_cache(0)

        with pytest.raises(IndexError):
            cache.first()

    def test_rolling_window_maintains_correct_contents(self):
        """
        Simulate a sliding-window workload: insert N items into a cache of
        size K and verify that only the most-recently inserted K items survive.
        """
        maxsize = 4
        total = 20
        cache = self.create_cache(maxsize)

        for i in range(total):
            cache[i] = i * 10

        expected = set(range(total - maxsize, total))
        assert set(cache.keys()) == expected

    def test_no_phantom_keys_after_eviction(self):
        """Evicted keys must not linger in contains() or iteration."""
        cache = self.create_cache(2, [(1, "a"), (2, "b")])
        cache[3] = "c"  # evicts 1

        for key in cache:
            assert key != 1

        assert not cache.contains(1)

    def test_reinsert_evicted_key_rejoins_at_tail(self):
        """
        Re-inserting a previously evicted key must treat it as a brand-new
        entry positioned at the back of the queue.
        """
        cache = self.create_cache(3, [(1, "a"), (2, "b"), (3, "c")])
        cache[4] = "d"  # evicts 1
        cache[1] = "re"  # re-insert 1 — should now be at the tail
        cache[5] = "e"  # must evict 2 (now the oldest), not 1

        assert 2 not in cache
        assert 1 in cache
        assert cache[1] == "re"

    def test_is_full_triggers_at_maxsize(self):
        cache = self.create_cache(3, [(1, "a"), (2, "b"), (3, "c")])
        assert cache.is_full()
        cache[4] = "d"  # eviction should keep it full, not overflow
        assert cache.is_full()
        assert len(cache) == 3

    def test_len_never_exceeds_maxsize(self):
        cache = self.create_cache(5)
        for i in range(100):
            cache[i] = i

        assert len(cache) <= 5

    def test_clear_resets_fifo_order(self):
        """After clear(), the insertion order restarts from scratch."""
        cache = self.create_cache(3, [(1, "a"), (2, "b"), (3, "c")])
        cache.clear()
        cache[10] = "x"
        cache[20] = "y"
        cache[30] = "z"
        assert cache.first() == 10
        assert cache.last() == 30

    @pytest.mark.skipif(
        not cachebox._use_small_offset_feature,
        reason="requires use-small-offset feature flag",
    )
    def test_edge_case_of_front_offset_overflow_entries_scan(self):
        """
        Verifies that FIFOCache correctly rebases its internal `front_offset`
        counter when it approaches `u8::MAX` (255 in the use-small-offset test build).
        """
        U8_MAX = 255
        CACHE_SIZE = 2

        # Phase 2
        cache = self.create_cache(CACHE_SIZE)

        # drive front_offset to the rebase boundary
        total_insertions = U8_MAX + CACHE_SIZE  # 265
        for i in range(total_insertions):
            cache.insert(i, i * 10)

        # Snapshot what *should* be alive: the last CACHE_SIZE keys inserted
        expected_keys = set(
            range(total_insertions - CACHE_SIZE, total_insertions)
        )

        # verify the cache is structurally sound after the rebase
        assert len(cache) == CACHE_SIZE
        assert cache.is_full()

        # Exact contents — no phantom or missing keys
        assert set(cache.keys()) == expected_keys

        # FIFO ordering must be intact
        assert cache.first() == min(expected_keys)
        assert cache.last() == max(expected_keys)

        # All surviving values are correct
        for key in expected_keys:
            assert cache[key] == key * 10

        # All evicted keys are truly gone
        for evicted in range(total_insertions - CACHE_SIZE):
            assert evicted not in cache

        # Prove the cache keeps working normally after the rebase

        # New insertions must evict the oldest surviving key (min of expected_keys)
        next_key = total_insertions  # 265
        oldest_before = cache.first()
        cache.insert(next_key, next_key * 10)

        assert oldest_before not in cache  # oldest was evicted
        assert cache[next_key] == next_key * 10  # new entry is present
        assert cache.last() == next_key  # sits at the tail
        assert len(cache) == CACHE_SIZE  # size is unchanged

        # Ordering of the remainder is still correct
        assert cache.first() == min(expected_keys) + 1

        # popitem() must still yield the oldest entry
        oldest_key, oldest_val = cache.popitem()
        assert oldest_val == oldest_key * 10

    @pytest.mark.skipif(
        not cachebox._use_small_offset_feature,
        reason="requires use-small-offset feature flag",
    )
    def test_edge_case_of_front_offset_overflow_table_scan(self):
        U8_MAX = 255
        CACHE_SIZE = 20

        # Phase 2
        cache = self.create_cache(CACHE_SIZE)

        # drive front_offset to the rebase boundary
        total_insertions = U8_MAX + CACHE_SIZE  # 265
        for i in range(total_insertions):
            cache.insert(i, i * 10)

        # Snapshot what *should* be alive: the last CACHE_SIZE keys inserted
        expected_keys = set(
            range(total_insertions - CACHE_SIZE, total_insertions)
        )

        # verify the cache is structurally sound after the rebase
        assert len(cache) == CACHE_SIZE
        assert cache.is_full()

        # Exact contents — no phantom or missing keys
        assert set(cache.keys()) == expected_keys

        # FIFO ordering must be intact
        assert cache.first() == min(expected_keys)
        assert cache.last() == max(expected_keys)

        # All surviving values are correct
        for key in expected_keys:
            assert cache[key] == key * 10

        # All evicted keys are truly gone
        for evicted in range(total_insertions - CACHE_SIZE):
            assert evicted not in cache

        # Prove the cache keeps working normally after the rebase

        # New insertions must evict the oldest surviving key (min of expected_keys)
        next_key = total_insertions  # 265
        oldest_before = cache.first()
        cache.insert(next_key, next_key * 10)

        assert oldest_before not in cache  # oldest was evicted
        assert cache[next_key] == next_key * 10  # new entry is present
        assert cache.last() == next_key  # sits at the tail
        assert len(cache) == CACHE_SIZE  # size is unchanged

        # Ordering of the remainder is still correct
        assert cache.first() == min(expected_keys) + 1

        # popitem() must still yield the oldest entry
        oldest_key, oldest_val = cache.popitem()
        assert oldest_val == oldest_key * 10


class TestRRCache(
    mixins.InitializeMixin,
    mixins.InsertAndGetMixin,
    mixins.PopitemMixin,
    mixins.SetDefaultMixin,
    mixins.SetDefaultWithMixin,
    mixins.PopAndDeleteMixin,
    mixins.UpdateMixin,
    mixins.IntrospectionMixin,
    mixins.IterationMixin,
    mixins.DrainClearShrinkMixin,
    mixins.CopyMixin,
    mixins.GetSizeOfMixin,
    mixins.EdgeCasesMixin,
    mixins.IssuesMixin,
    mixins.FuzzyMixin,
):
    def create_cache(
        self,
        maxsize: int = 10,
        iterable: typing.Any = None,
        capacity: int = 0,
        getsizeof: typing.Any = None,
    ) -> cachebox.RRCache:
        return cachebox.RRCache(
            maxsize,
            iterable,
            capacity=capacity,
            getsizeof=getsizeof,
        )

    def test_random_key_method(self):
        cache = self.create_cache(10)

        with pytest.raises(KeyError):
            cache.random_key()

        cache["a"] = 1
        assert cache.random_key() == "a"

        cache["b"] = 2
        cache["c"] = 3
        cache["d"] = 4
        assert cache.random_key() in ("a", "b", "c", "d")

    @staticmethod
    def _assert_roughly_uniform(draws, keys):
        counts = collections.Counter(draws)
        assert set(counts) == set(keys)
        expected = len(draws) / len(keys)
        # ~10 standard deviations: catches a biased pick, never flakes.
        assert all(abs(n - expected) < expected * 0.3 for n in counts.values())

    def test_random_key_is_uniform(self):
        keys = list(range(8))
        cache = self.create_cache(8, {k: k for k in keys})
        self._assert_roughly_uniform(
            [cache.random_key() for _ in range(8000)], keys
        )

    def test_random_key_is_uniform_in_sparse_table(self):
        # Many removals leave few entries in a large table (the fallback path).
        cache = self.create_cache(0, {k: k for k in range(10_000)})
        keys = [3, 1_234, 9_999]
        for k in range(10_000):
            if k not in keys:
                del cache[k]
        assert cache.capacity() >= 10_000
        self._assert_roughly_uniform(
            [cache.random_key() for _ in range(3000)], keys
        )

    def test_popitem_drains_sparse_table(self):
        cache = self.create_cache(0, {k: k for k in range(5_000)})
        for k in range(4_990):
            del cache[k]
        popped = {cache.popitem()[0] for _ in range(10)}
        assert popped == set(range(4_990, 5_000))
        assert len(cache) == 0

    def test_eviction_keeps_cache_full(self):
        cache = self.create_cache(1_000)
        for k in range(10_000):
            cache[k] = k
            assert len(cache) == min(k + 1, 1_000)
        assert all(cache[k] == k for k in cache)


class TestLRUCache(
    mixins.InitializeMixin,
    mixins.InsertAndGetMixin,
    mixins.PopitemMixin,
    mixins.SetDefaultMixin,
    mixins.SetDefaultWithMixin,
    mixins.PopAndDeleteMixin,
    mixins.UpdateMixin,
    mixins.IntrospectionMixin,
    mixins.IterationMixin,
    mixins.DrainClearShrinkMixin,
    mixins.CopyMixin,
    mixins.GetSizeOfMixin,
    mixins.EdgeCasesMixin,
    mixins.IssuesMixin,
    mixins.FuzzyMixin,
):
    def create_cache(
        self,
        maxsize: int = 10,
        iterable: typing.Any = None,
        capacity: int = 0,
        getsizeof: typing.Any = None,
    ) -> cachebox.LRUCache:
        return cachebox.LRUCache(
            maxsize,
            iterable,
            capacity=capacity,
            getsizeof=getsizeof,
        )


READ_UNDER_LIVE_ITERATOR = """
import cachebox

cache = cachebox.LRUCache(10)
for key in ("a", "b", "c"):
    cache[key] = 1

it = cache.keys()
assert "a" in cache

try:
    list(it)
except RuntimeError:
    print("ok")
"""


class TestLRUCachePolicy(mixins.BaseMixin):
    def create_cache(
        self,
        maxsize: int = 10,
        iterable: typing.Any = None,
        capacity: int = 0,
        getsizeof: typing.Any = None,
    ) -> cachebox.LRUCache:
        return cachebox.LRUCache(
            maxsize,
            iterable,
            capacity=capacity,
            getsizeof=getsizeof,
        )

    def test_evicts_lru_when_full(self):
        c = self.create_cache(3, {"a": 1, "b": 2, "c": 3})
        c.insert("d", 4)
        assert "a" not in c
        assert "d" in c

        c = self.create_cache(3, {"a": 1, "b": 2, "c": 3})
        c.insert("a", 1)
        c.insert("b", 2)
        c.insert("c", 3)
        c.insert("d", 4)
        assert "a" not in c
        assert "d" in c

    def test_read_under_live_iterator_invalidates_it(self):
        # a read promotes the key and relinks the list; without the generation
        # bump the iterator walks rewired memory and the process dies, so the
        # check runs in a child process
        done = subprocess.run(
            [sys.executable, "-c", READ_UNDER_LIVE_ITERATOR],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

        assert done.stdout.strip() == "ok", (
            done.stderr or f"exit code {done.returncode}"
        )

    def test_does_not_evict_recently_read_key(self):
        c = self.create_cache(3)
        c.insert("a", 1)
        c.insert("b", 2)
        c.insert("c", 3)
        _ = c["a"]  # promote "a" → "b" becomes LRU
        c.insert("d", 4)
        assert "b" not in c
        assert "a" in c

    def test_reinserting_existing_key_promotes_it(self):
        c = self.create_cache(3, [("a", 1), ("b", 2), ("c", 3)])
        c.insert("a", 99)  # "a" was LRU, now MRU
        c.insert("d", 4)  # should evict "b", not "a"
        assert "a" in c
        assert "b" not in c

    def test_cache_never_exceeds_maxsize(self):
        c = self.create_cache(5)
        for i in range(20):
            c.insert(i, i)
            assert len(c) <= 5

    def test_sequential_inserts_keep_only_latest(self):
        c = self.create_cache(3)
        for i in range(6):
            c.insert(i, i)

        for k in range(3):
            assert k not in c

        for k in range(3, 6):
            assert k in c

    def test_update_evicts_lru_to_make_room(self):
        c = self.create_cache(3)
        c.insert("a", 1)
        c.insert("b", 2)
        c.insert("c", 3)
        c.update({"d": 4})
        assert "a" not in c

    def test_update_existing_key_promotes_it(self):
        c = self.create_cache(3, [("a", 1), ("b", 2), ("c", 3)])
        c.update({"a": 99})  # "a" was LRU, now MRU
        c.update({"d": 4})  # should evict "b"
        assert "a" in c
        assert "b" not in c

    def test_lru_and_mru_key_methods(self):
        c = self.create_cache(3)
        c.insert("a", 1)

        assert c.least_recently_used() == "a"
        assert c.most_recently_used() == "a"

        c.insert("b", 2)
        c.insert("c", 3)

        assert c.least_recently_used() == "a"
        assert c.most_recently_used() == "c"

        _ = c["a"]  # promote "a"

        assert c.least_recently_used() == "b"
        assert c.most_recently_used() == "a"

        assert "b" in c  # promote "b"

        assert c.least_recently_used() == "c"
        assert c.most_recently_used() == "b"

    def test_setdefault_on_existing_key_promotes_it(self):
        c = self.create_cache(0, [("a", 1), ("b", 2), ("c", 3)])
        c.setdefault("a", 0)
        assert c.most_recently_used() == "a"

    def test_lru_mru_empty_raises(self):
        with pytest.raises(KeyError):
            self.create_cache(5).least_recently_used()

        with pytest.raises(KeyError):
            self.create_cache(5).most_recently_used()

    def test_removes_least_recently_used(self):
        c = self.create_cache(0, [("a", 1), ("b", 2), ("c", 3)])
        key, val = c.popitem()
        assert key == "a"
        assert val == 1
        assert "a" not in c

    def test_order_after_read(self):
        c = self.create_cache(0, [("a", 1), ("b", 2), ("c", 3)])
        _ = c["a"]  # "a" now MRU → "b" is LRU
        key, _ = c.popitem()
        assert key == "b"

    def test_order_after_reinsert(self):
        c = self.create_cache(0, [("a", 1), ("b", 2), ("c", 3)])
        c.insert("a", 99)  # "a" now MRU → "b" is LRU
        key, _ = c.popitem()
        assert key == "b"

    def test_repeated_popitem_respects_lru_order(self):
        c = self.create_cache(5)
        for i in range(5):
            c.insert(i, i * 10)

        for expected in range(5):
            key, _ = c.popitem()
            assert key == expected

    def test_empty_raises(self):
        with pytest.raises(KeyError):
            self.create_cache(5).popitem()

    def test_hot_key_never_evicted(self):
        c = self.create_cache(3)
        c.insert("hot", 0)
        for i in range(20):
            _ = c.get("hot")
            c.insert(f"cold_{i}", i)

        assert "hot" in c

    def test_mixed_reads_and_writes_evict_correctly(self):
        c = self.create_cache(4)
        c.insert("a", 1)
        c.insert("b", 2)
        c.insert("c", 3)
        c.insert("d", 4)
        _ = c["a"]  # order: b, c, d, a
        _ = c["c"]  # order: b, d, a, c
        c.insert("e", 5)  # evicts "b"
        assert "b" not in c
        c.insert("f", 6)  # evicts "d"
        assert "d" not in c

    def test_peek_existing_key(self):
        cache = self.create_cache()

        cache.insert("k", 42)
        assert cache.peek("k") == 42

    def test_peek_missing_key_returns_none(self):
        cache = self.create_cache()

        assert cache.peek("nope") is None

    def test_peek_missing_key_returns_custom_default(self):
        cache = self.create_cache()

        assert cache.peek("nope", "fallback") == "fallback"

    def test_peek_no_promote_key(self):
        c = self.create_cache(3)
        c.insert("a", 1)
        c.insert("b", 2)
        c.insert("c", 3)

        assert c.least_recently_used() == "a"
        assert c.most_recently_used() == "c"

        c.peek("a")

        assert c.least_recently_used() == "a"
        assert c.most_recently_used() == "c"


class TestLFUCache(
    mixins.InitializeMixin,
    mixins.InsertAndGetMixin,
    mixins.PopitemMixin,
    mixins.SetDefaultMixin,
    mixins.SetDefaultWithMixin,
    mixins.PopAndDeleteMixin,
    mixins.UpdateMixin,
    mixins.IntrospectionMixin,
    mixins.IterationMixin,
    mixins.DrainClearShrinkMixin,
    mixins.CopyMixin,
    mixins.GetSizeOfMixin,
    mixins.EdgeCasesMixin,
    mixins.IssuesMixin,
    mixins.FuzzyMixin,
):
    def create_cache(
        self,
        maxsize: int = 10,
        iterable: typing.Any = None,
        capacity: int = 0,
        getsizeof: typing.Any = None,
    ) -> cachebox.LFUCache:
        return cachebox.LFUCache(
            maxsize,
            iterable,
            capacity=capacity,
            getsizeof=getsizeof,
        )

    @staticmethod
    def _hit(cache: cachebox.LFUCache, key, times: int = 1) -> None:
        """Access a key `times` times to accumulate frequency."""
        for _ in range(times):
            cache[key]

    def test_evicts_least_frequent_on_insert(self):
        c = self.create_cache(3)
        c["a"] = 1
        c["b"] = 2
        c["c"] = 3
        self._hit(c, "a", 5)
        self._hit(c, "b", 3)
        # "c" has frequency 1 — should be evicted
        c["d"] = 4
        assert "c" not in c
        assert "a" in c
        assert "b" in c
        assert "d" in c

    def test_evicts_lowest_frequency_not_oldest(self):
        """LFU must evict by count, not by insertion order."""
        c = self.create_cache(3)
        c["old"] = 0  # inserted first
        c["mid"] = 0
        c["new"] = 0  # inserted last
        self._hit(c, "old", 10)
        self._hit(c, "mid", 10)
        # "new" has lowest frequency even though "old" is oldest
        c["x"] = 99
        assert "new" not in c
        assert "old" in c
        assert "mid" in c

    def test_frequency_survives_value_update(self):
        """Re-inserting a key should update value but preserve (and increment) frequency."""
        c = self.create_cache(2)
        c["a"] = 1
        c["b"] = 1
        self._hit(c, "a", 5)  # a.freq = 6 (5 reads + 1 insert)
        c["a"] = 99  # update — should NOT reset frequency to 1
        # b has freq=1, a has freq>=6; inserting "c" must evict "b"
        c["c"] = 3
        assert "b" not in c
        assert "a" in c

    def test_popitem_removes_lfu_item(self):
        c = self.create_cache(3)
        c["a"] = 1
        c["b"] = 2
        c["c"] = 3
        self._hit(c, "a", 5)
        self._hit(c, "b", 2)
        # c has lowest frequency
        key, val = c.popitem()
        assert key == "c"
        assert val == 3
        assert "c" not in c

    def test_tie_broken_by_recency_oldest_evicted(self):
        """When frequencies are equal, the oldest-inserted key is evicted."""
        c = self.create_cache(3)
        c["first"] = 1  # inserted first → evicted on tie
        c["second"] = 2
        c["third"] = 3
        # All have freq=1; "first" is oldest
        c["fourth"] = 4
        assert "first" not in c

    def test_single_item_cache_evicts_on_second_insert(self):
        c = self.create_cache(1)
        c["only"] = 42
        self._hit(c, "only", 100)
        c["new"] = 7
        assert "only" not in c
        assert c["new"] == 7

    def test_get_increments_frequency(self):
        c = self.create_cache(2)
        c["a"] = 1
        c["b"] = 2
        self._hit(c, "a", 3)  # a.freq = 4, b.freq = 1
        c["c"] = 3  # evicts b
        assert "b" not in c
        assert "a" in c

    def test_setdefault_increments_frequency_on_hit(self):
        c = self.create_cache(2)
        c["a"] = 1
        c["b"] = 2
        # setdefault on existing key should count as an access
        for _ in range(5):
            c.setdefault("a", 999)
        c["c"] = 3  # should evict "b", not "a"
        assert "b" not in c
        assert "a" in c

    def test_peek_does_not_increment_frequency(self):
        c = self.create_cache(2)
        c["a"] = 1
        c["b"] = 2

        # Peek "a" many times — frequency must NOT change
        for _ in range(100):
            c.peek("a")

        # hit b once so it has freq=2 vs a's freq=1
        self._hit(c, "b", 1)
        c["c"] = 3  # must evict "a" (lower freq due to peek not counting)
        assert "a" not in c
        assert "b" in c

    def test_least_frequently_used_reflects_access_counts(self):
        c = self.create_cache(4)
        c["a"] = 1
        c["b"] = 2
        c["c"] = 3
        c["d"] = 4
        self._hit(c, "a", 10)
        self._hit(c, "b", 5)
        self._hit(c, "c", 2)
        # d has freq=1, c has freq=3, b has freq=6, a has freq=11
        assert c.least_frequently_used(0) == "d"
        assert c.least_frequently_used(1) == "c"
        assert c.least_frequently_used(2) == "b"
        assert c.least_frequently_used(3) == "a"

    def test_frequency_not_reset_after_pop_and_reinsert(self):
        """A key that is popped and re-added starts fresh at frequency 1."""
        c = self.create_cache(2)
        c["a"] = 1
        c["b"] = 2
        self._hit(c, "a", 10)
        c.pop("a")
        c["a"] = 1  # fresh insert — freq resets to 1
        # now b also has freq=1; tie broken by insertion order — a is newer
        c["c"] = 3  # should evict b (older with same freq=1)
        assert "b" not in c
        assert "a" in c

    def test_cache_never_exceeds_maxsize(self):
        c = self.create_cache(5)
        for i in range(20):
            c[i] = i
        assert len(c) <= 5

    def test_update_triggers_eviction(self):
        c = self.create_cache(3)
        c["a"] = 1
        c["b"] = 2
        c["c"] = 3
        self._hit(c, "a", 5)
        self._hit(c, "b", 3)
        c.update({"d": 4, "e": 5})
        assert len(c) == 3

    def test_drain_removes_lfu_items_in_order(self):
        c = self.create_cache(4)
        c["a"] = 1
        c["b"] = 2
        c["c"] = 3
        c["d"] = 4
        self._hit(c, "d", 10)
        self._hit(c, "c", 5)
        self._hit(c, "b", 2)
        # a has freq=1 → evicted first; b next; etc.
        removed = c.drain(2)
        assert removed == 2
        assert "a" not in c
        assert "b" not in c
        assert "c" in c
        assert "d" in c

    def test_single_entry_popitem(self):
        c = self.create_cache(10)
        c["solo"] = 99
        k, v = c.popitem()
        assert k == "solo" and v == 99
        assert len(c) == 0

    def test_popitem_empty_raises(self):
        c = self.create_cache(5)
        with pytest.raises(KeyError):
            c.popitem()

    def test_least_frequently_used_empty_raises(self):
        c = self.create_cache(5)
        with pytest.raises(IndexError):
            c.least_frequently_used()

    def test_least_frequently_used_out_of_range_raises(self):
        c = self.create_cache(5)
        c["a"] = 1
        with pytest.raises(IndexError):
            c.least_frequently_used(5)

    def test_clear_resets_all_frequencies(self):
        c = self.create_cache(3)
        c["a"] = 1
        self._hit(c, "a", 50)
        c.clear()
        assert len(c) == 0
        # After clearing, re-inserted keys start at frequency 1
        c["a"] = 1
        c["b"] = 2
        c["c"] = 3
        # All freq=1; tie → oldest ("a") evicted
        c["d"] = 4
        assert "a" not in c

    def test_generation_version_on_least_frequently_used(self):
        c = self.create_cache(5, {i: i for i in range(5)})

        self._hit(c, 1, 5)
        self._hit(c, 2, 3)
        self._hit(c, 4, 10)

        # calling __iter__ causes sorts lazyheap
        # so least_frequently_used shouldn't intrupt iteration
        for _ in c:
            c.least_frequently_used()

    def test_popitem_after_reads_only(self):
        """Reads between two popitem() calls must be taken into account.

        Regression: get() incremented the frequency without invalidating the
        order established by the previous popitem(), so the second popitem()
        evicted the most frequently used key.
        """
        c = self.create_cache(10)
        for k in "abcd":
            c[k] = k
        assert c.popitem() == ("a", "a")
        self._hit(c, "b", 10)
        assert c.popitem() == ("c", "c")
        assert c.popitem() == ("d", "d")
        assert c.popitem() == ("b", "b")

    def test_popitem_agrees_with_least_frequently_used(self):
        c = self.create_cache(10, {i: i for i in range(8)})
        for step in range(8):
            for k in list(c.keys())[: step % 3 + 1]:
                self._hit(c, k, step + 1)
            expected = c.least_frequently_used()
            key, _ = c.popitem()
            assert key == expected

    def test_drain_after_reads_only(self):
        c = self.create_cache(10)
        for k in "abcde":
            c[k] = k
        c.popitem()  # "a"
        self._hit(c, "b", 5)
        self._hit(c, "c", 3)
        assert c.drain(2) == 2
        assert sorted(c.keys()) == ["b", "c"]

    def test_replace_lowers_priority_for_eviction(self):
        # Replacing a value resets the frequency (as before), so a hot key
        # that was just replaced becomes the eviction candidate again.
        c = self.create_cache(3)
        c["hot"] = 0
        c["warm"] = 0
        c["cold"] = 0
        self._hit(c, "hot", 10)
        self._hit(c, "warm", 3)
        self._hit(c, "cold", 2)
        c.popitem()  # "cold" — establishes the order
        c["hot"] = 1  # frequency reset
        assert c.least_frequently_used() == "hot"
        assert c.popitem()[0] == "hot"

    @pytest.mark.skipif(
        bool(sysconfig.get_config_var("Py_GIL_DISABLED")),
        reason="free-threaded builds invalidate iterators on replace by design",
    )
    def test_replace_during_iteration_yields_each_key_once(self):
        c = self.create_cache(10, {i: i for i in range(6)})
        self._hit(c, 0, 5)
        self._hit(c, 3, 2)
        seen = []
        for k in c:
            c[k] = (
                "new"  # changes priorities but must not reorder the live iterator
            )
            seen.append(k)
        assert sorted(seen) == list(range(6))

    def test_large_cache_evicts_coldest(self):
        n = 2000
        c = self.create_cache(n)
        for i in range(n):
            c[i] = i
        for i in range(n):
            self._hit(c, i, 1 + (i % 7))
        cold = {i for i in range(n) if i % 7 == 0}
        assert c.drain(len(cold)) == len(cold)
        assert not cold & set(c.keys())
        assert len(c) == n - len(cold)


class TestTTLCache(
    mixins.InitializeMixin,
    mixins.InsertAndGetMixin,
    mixins.PopitemMixin,
    mixins.SetDefaultMixin,
    mixins.SetDefaultWithMixin,
    mixins.PopAndDeleteMixin,
    mixins.UpdateMixin,
    mixins.IntrospectionMixin,
    mixins.IterationMixin,
    mixins.DrainClearShrinkMixin,
    mixins.CopyMixin,
    mixins.GetSizeOfMixin,
    mixins.EdgeCasesMixin,
    mixins.IssuesMixin,
    mixins.FuzzyMixin,
):
    def create_cache(
        self,
        maxsize: int = 10,
        iterable: typing.Any = None,
        capacity: int = 0,
        getsizeof: typing.Any = None,
    ) -> cachebox.TTLCache:
        return cachebox.TTLCache(
            maxsize,
            100,
            iterable,
            capacity=capacity,
            getsizeof=getsizeof,
        )


class TestTTLCachePolicy(mixins.SweepIntervalMixin):
    def create_cache(
        self,
        maxsize: int = 10,
        iterable: typing.Any = None,
        capacity: int = 0,
        getsizeof: typing.Any = None,
        global_ttl: float | timedelta = 1,
        sweep_interval: float | timedelta | None = None,
    ) -> cachebox.TTLCache:
        return cachebox.TTLCache(
            maxsize,
            global_ttl,
            iterable,
            capacity=capacity,
            getsizeof=getsizeof,
            sweep_interval=sweep_interval,
        )

    def test_iterator_len_correct_across_ring_wrap(self):
        """Evictions wrap the ring buffer; len() must stay correct after every next()."""
        cache = self.create_cache(5)
        for i in range(9):
            cache.insert(f"k{i}", i)

        it = cache.keys()
        for left in range(len(cache), 0, -1):
            assert len(it) == left
            next(it)

        assert len(it) == 0

    def test_global_ttl_property(self):
        c = self.create_cache(10, global_ttl=5)
        assert c.global_ttl == 5

        c = self.create_cache(10, global_ttl=timedelta(seconds=5))
        assert c.global_ttl == 5

        with pytest.raises(ValueError):
            c = self.create_cache(10, global_ttl=0)

        with pytest.raises(ValueError):
            c = self.create_cache(10, global_ttl=-1)

    def test_global_ttl_too_large_never_expires(self):
        # used to panic, which aborts the process in release builds
        for ttl in (float("inf"), 1e20, timedelta.max):
            c = self.create_cache(10, global_ttl=ttl)
            c["k"] = "v"
            assert c.get_with_expire("k")[1] > 1e9

            c = pickle.loads(pickle.dumps(c))
            assert c["k"] == "v"

        c = self.create_cache(10, global_ttl=float("inf"))
        assert c.global_ttl == float("inf")

    def test_iterator_len_skips_expired_item_behind_a_live_one(self):
        cache = self.create_cache(global_ttl=1)

        cache.insert("A", 1)
        cache.insert("B", 2)
        time.sleep(0.6)
        cache.insert("A", 11)  # refreshed, but keeps its place in front of "B"
        time.sleep(0.6)

        # "B" is expired, but the sweep stops at the live "A" in front of it
        assert len(cache) == 2

        assert len(cache.keys()) == 1
        assert list(cache.keys()) == ["A"]

    def test_global_ttl_with_iterable(self):
        c = self.create_cache(10, {"A": "B", "C": "D"}, global_ttl=1)
        assert c.global_ttl == 1

        assert "A" in c
        assert "C" in c

        time.sleep(1)

        assert "A" not in c
        assert "C" not in c

        # __len__ does not call expire
        assert len(c) == 2

        # current_size calls expire
        assert c.current_size() == 0
        assert len(c) == 0

    def test_oldest_item_evicted_on_overflow(self):
        """When capacity is exceeded, the first inserted key must be evicted."""
        cache = self.create_cache(
            3, [(1, "a"), (2, "b"), (3, "c")], global_ttl=10
        )
        cache[4] = "d"  # triggers eviction of key 1
        assert 1 not in cache
        assert 4 in cache

    def test_eviction_is_strictly_insertion_ordered(self):
        """Keys evict in the exact order they were inserted, not access order."""
        cache = self.create_cache(
            3, [(1, "a"), (2, "b"), (3, "c")], global_ttl=10
        )

        cache[4] = "d"  # evicts 1
        cache[5] = "e"  # evicts 2
        cache[6] = "f"  # evicts 3

        assert 1 not in cache
        assert 2 not in cache
        assert 3 not in cache
        assert {4, 5, 6} == set(cache.keys())

    def test_accessing_key_does_not_reset_eviction_priority(self):
        """
        Unlike LRU, a cache hit must NOT push the key to the back.
        Key 1 is accessed repeatedly but must still be the first evicted.
        """
        cache = self.create_cache(
            3, [(1, "a"), (2, "b"), (3, "c")], global_ttl=10
        )

        _ = cache[1]
        _ = cache[1]
        _ = cache[1]

        cache[4] = "d"  # must still evict key 1
        assert 1 not in cache

    def test_overwriting_existing_key_does_not_change_eviction_order(self):
        """
        Updating the value of an existing key must NOT change its insertion
        position in the eviction queue.
        """
        cache = self.create_cache(
            3, [(1, "a"), (2, "b"), (3, "c")], global_ttl=10
        )

        cache[1] = "updated"  # update, not a new insertion
        cache[4] = "d"  # must still evict key 1

        assert 1 not in cache
        assert cache[4] == "d"

    def test_popitem_removes_oldest(self):
        """popitem() must always remove and return the oldest inserted entry."""
        cache = self.create_cache(
            3, [(10, "x"), (20, "y"), (30, "z")], global_ttl=10
        )
        key, value = cache.popitem()
        assert key == 10
        assert value == "x"

    def test_popitem_expire_keys(self):
        """popitem() must always expire all expired keys, and return the oldest *alive* inserted entry."""
        cache = self.create_cache(5, global_ttl=0.5)

        cache.insert(1, "a")
        cache.insert(2, "b")

        time.sleep(0.5)

        cache.insert(3, "c")
        cache.insert(4, "d")
        cache.insert(5, "e")

        key, value = cache.popitem()
        assert key == 3
        assert value == "c"

    def test_popitem_successive_calls_follow_fifo(self):
        """Successive popitem() calls must yield keys in insertion order."""
        insertion_order = [(1, "a"), (2, "b"), (3, "c"), (4, "d")]
        cache = self.create_cache(4, insertion_order, global_ttl=10)
        popped_keys = [cache.popitem()[0] for _ in range(4)]
        assert popped_keys == [1, 2, 3, 4]

    def test_drain_removes_n_oldest(self):
        """drain(n) must remove exactly n items, oldest-first."""
        cache = self.create_cache(
            5, [(i, str(i)) for i in range(1, 6)], global_ttl=10
        )
        removed = cache.drain(3)
        assert removed == 3
        assert 1 not in cache
        assert 2 not in cache
        assert 3 not in cache
        assert 4 in cache
        assert 5 in cache

    def test_first_returns_oldest_key(self):
        cache = self.create_cache(
            3, [(7, "a"), (8, "b"), (9, "c")], global_ttl=10
        )
        assert cache.first() == 7

    def test_last_returns_newest_key(self):
        cache = self.create_cache(
            3, [(7, "a"), (8, "b"), (9, "c")], global_ttl=10
        )
        assert cache.last() == 9

    def test_first_with_positive_n_browses_in_insertion_order(self):
        """first(n) must walk forward through insertion order."""
        cache = self.create_cache(
            4, [(10, "a"), (20, "b"), (30, "c"), (40, "d")], global_ttl=10
        )
        assert cache.first(0) == 10
        assert cache.first(1) == 20
        assert cache.first(2) == 30
        assert cache.first(3) == 40

    def test_first_with_negative_n_browses_from_end(self):
        """first(-1) is an alias for last(); first(-2) is the second newest."""
        cache = self.create_cache(
            4, [(10, "a"), (20, "b"), (30, "c"), (40, "d")], global_ttl=10
        )
        assert cache.first(-1) == 40
        assert cache.first(-2) == 30

    def test_first_after_eviction_reflects_new_head(self):
        """After an eviction, first() must return the new oldest key."""
        cache = self.create_cache(
            3, [(1, "a"), (2, "b"), (3, "c")], global_ttl=10
        )
        cache[4] = "d"  # evicts key 1
        assert cache.first() == 2

    def test_last_after_insertion_reflects_new_tail(self):
        cache = self.create_cache(
            3, [(1, "a"), (2, "b"), (3, "c")], global_ttl=10
        )
        cache[4] = "d"
        assert cache.last() == 4

    def test_first_on_single_element_cache(self):
        cache = self.create_cache(1, [(42, "only")], global_ttl=10)
        assert cache.first() == 42
        assert cache.last() == 42

    def test_first_raise_indexerror_on_empty_cache(self):
        cache = self.create_cache(0)

        with pytest.raises(IndexError):
            cache.first()

    def test_rolling_window_maintains_correct_contents(self):
        """
        Simulate a sliding-window workload: insert N items into a cache of
        size K and verify that only the most-recently inserted K items survive.
        """
        maxsize = 4
        total = 20
        cache = self.create_cache(maxsize)

        for i in range(total):
            cache[i] = i * 10

        expected = set(range(total - maxsize, total))
        assert set(cache.keys()) == expected

    def test_no_phantom_keys_after_eviction(self):
        """Evicted keys must not linger in contains() or iteration."""
        cache = self.create_cache(2, [(1, "a"), (2, "b")], global_ttl=10)
        cache[3] = "c"  # evicts 1

        for key in cache:
            assert key != 1

        assert not cache.contains(1)

    def test_reinsert_evicted_key_rejoins_at_tail(self):
        """
        Re-inserting a previously evicted key must treat it as a brand-new
        entry positioned at the back of the queue.
        """
        cache = self.create_cache(
            3, [(1, "a"), (2, "b"), (3, "c")], global_ttl=10
        )
        cache[4] = "d"  # evicts 1
        cache[1] = "re"  # re-insert 1 — should now be at the tail
        cache[5] = "e"  # must evict 2 (now the oldest), not 1

        assert 2 not in cache
        assert 1 in cache
        assert cache[1] == "re"

    def test_is_full_triggers_at_maxsize(self):
        cache = self.create_cache(3, [(1, "a"), (2, "b"), (3, "c")])
        assert cache.is_full()
        cache[4] = "d"  # eviction should keep it full, not overflow
        assert cache.is_full()
        assert len(cache) == 3

    def test_len_never_exceeds_maxsize(self):
        cache = self.create_cache(5)
        for i in range(100):
            cache[i] = i

        assert len(cache) <= 5

    def test_clear_resets_fifo_order(self):
        """After clear(), the insertion order restarts from scratch."""
        cache = self.create_cache(3, [(1, "a"), (2, "b"), (3, "c")])
        cache.clear()
        cache[10] = "x"
        cache[20] = "y"
        cache[30] = "z"
        assert cache.first() == 10
        assert cache.last() == 30

    @pytest.mark.skipif(
        not cachebox._use_small_offset_feature,
        reason="requires use-small-offset feature flag",
    )
    def test_edge_case_of_front_offset_overflow_entries_scan(self):
        """
        Verifies that FIFOCache correctly rebases its internal `front_offset`
        counter when it approaches `u8::MAX` (255 in the use-small-offset test build).
        """
        U8_MAX = 255
        CACHE_SIZE = 2

        # Phase 2
        cache = self.create_cache(CACHE_SIZE)

        # drive front_offset to the rebase boundary
        total_insertions = U8_MAX + CACHE_SIZE  # 265
        for i in range(total_insertions):
            cache.insert(i, i * 10)

        # Snapshot what *should* be alive: the last CACHE_SIZE keys inserted
        expected_keys = set(
            range(total_insertions - CACHE_SIZE, total_insertions)
        )

        # verify the cache is structurally sound after the rebase
        assert len(cache) == CACHE_SIZE
        assert cache.is_full()

        # Exact contents — no phantom or missing keys
        assert set(cache.keys()) == expected_keys

        # FIFO ordering must be intact
        assert cache.first() == min(expected_keys)
        assert cache.last() == max(expected_keys)

        # All surviving values are correct
        for key in expected_keys:
            assert cache[key] == key * 10

        # All evicted keys are truly gone
        for evicted in range(total_insertions - CACHE_SIZE):
            assert evicted not in cache

        # Prove the cache keeps working normally after the rebase

        # New insertions must evict the oldest surviving key (min of expected_keys)
        next_key = total_insertions  # 265
        oldest_before = cache.first()
        cache.insert(next_key, next_key * 10)

        assert oldest_before not in cache  # oldest was evicted
        assert cache[next_key] == next_key * 10  # new entry is present
        assert cache.last() == next_key  # sits at the tail
        assert len(cache) == CACHE_SIZE  # size is unchanged

        # Ordering of the remainder is still correct
        assert cache.first() == min(expected_keys) + 1

        # popitem() must still yield the oldest entry
        oldest_key, oldest_val = cache.popitem()
        assert oldest_val == oldest_key * 10

    @pytest.mark.skipif(
        not cachebox._use_small_offset_feature,
        reason="requires use-small-offset feature flag",
    )
    def test_edge_case_of_front_offset_overflow_table_scan(self):
        U8_MAX = 255
        CACHE_SIZE = 20

        # Phase 2
        cache = self.create_cache(CACHE_SIZE)

        # drive front_offset to the rebase boundary
        total_insertions = U8_MAX + CACHE_SIZE  # 265
        for i in range(total_insertions):
            cache.insert(i, i * 10)

        # Snapshot what *should* be alive: the last CACHE_SIZE keys inserted
        expected_keys = set(
            range(total_insertions - CACHE_SIZE, total_insertions)
        )

        # verify the cache is structurally sound after the rebase
        assert len(cache) == CACHE_SIZE
        assert cache.is_full()

        # Exact contents — no phantom or missing keys
        assert set(cache.keys()) == expected_keys

        # FIFO ordering must be intact
        assert cache.first() == min(expected_keys)
        assert cache.last() == max(expected_keys)

        # All surviving values are correct
        for key in expected_keys:
            assert cache[key] == key * 10

        # All evicted keys are truly gone
        for evicted in range(total_insertions - CACHE_SIZE):
            assert evicted not in cache

        # Prove the cache keeps working normally after the rebase

        # New insertions must evict the oldest surviving key (min of expected_keys)
        next_key = total_insertions  # 265
        oldest_before = cache.first()
        cache.insert(next_key, next_key * 10)

        assert oldest_before not in cache  # oldest was evicted
        assert cache[next_key] == next_key * 10  # new entry is present
        assert cache.last() == next_key  # sits at the tail
        assert len(cache) == CACHE_SIZE  # size is unchanged

        # Ordering of the remainder is still correct
        assert cache.first() == min(expected_keys) + 1

        # popitem() must still yield the oldest entry
        oldest_key, oldest_val = cache.popitem()
        assert oldest_val == oldest_key * 10

    def test_global_ttl_on_insert(self):
        obj = self.create_cache(2, global_ttl=0.5)
        assert obj.global_ttl == 0.5

        obj.insert(0, 1)
        time.sleep(0.8)

        with pytest.raises(KeyError):
            obj[0]

        obj = self.create_cache(2, global_ttl=20)

        obj.insert(0, 0)
        obj.insert(1, 1)
        obj.insert(2, 2)

        assert 0 not in obj
        assert (1, 1) == obj.popitem()

    def test_global_ttl_on_update(self):
        obj = self.create_cache(2, global_ttl=0.5)

        # maxsize=2 - (1, 1) should be evicated because
        obj.update((i + 1, i + 1) for i in range(3))

        with pytest.raises(KeyError):
            obj[1]

        time.sleep(0.8)

        with pytest.raises(KeyError):
            obj[2]

        with pytest.raises(KeyError):
            obj[3]

    def test_get_with_expire(self):
        obj = self.create_cache(2, global_ttl=10)

        obj.insert(1, 1)
        time.sleep(0.1)
        value, dur = obj.get_with_expire(1)
        assert 1 == value
        assert 10 > dur > 9, f"10 > dur > 9 failed [dur: {dur}]"

        value, dur = obj.get_with_expire("no-exists")
        assert value is None
        assert 0 == dur

        value, dur = obj.get_with_expire("no-exists", "value")
        assert "value" == value
        assert 0 == dur

    def test_pop_with_expire(self):
        obj = self.create_cache(2, global_ttl=10)

        obj.insert(1, 1)
        time.sleep(0.1)
        value, dur = obj.pop_with_expire(1)
        assert 1 == value
        assert 10 > dur > 9, f"10 > dur > 9 failed [dur: {dur}]"

        value, dur = obj.pop_with_expire("no-exists", None)
        assert value is None
        assert 0 == dur

        value, dur = obj.pop_with_expire("no-exists", "value")
        assert "value" == value
        assert 0 == dur

    def test_popitem_with_expire(self):
        obj = self.create_cache(2, global_ttl=10)

        obj.insert(1, 1)
        obj.insert(2, 2)
        time.sleep(0.1)
        key, value, dur = obj.popitem_with_expire()
        assert (1, 1) == (key, value)
        assert 10 > dur > 9, f"10 > dur > 9 failed [dur: {dur}]"

        key, value, dur = obj.popitem_with_expire()
        assert (2, 2) == (key, value)
        assert 10 > dur > 9, f"10 > dur > 9 failed [dur: {dur}]"

        with pytest.raises(KeyError):
            obj.popitem_with_expire()

    def test_items_with_expire(self):
        # no need to test completely items_with_expire
        # because it's tested in test_iterators
        obj = self.create_cache(10, {1: 2, 3: 4})
        for key, val, ttl in obj.items_with_expire():
            assert key in obj
            assert val == obj[key]
            assert isinstance(ttl, float)

    def test_sweep_interval(self):
        # Entries expire at t≈1s and the sweeper wakes every second. The sweep at
        # t≈1s races with expiry (Event.wait() may return a few ms early, notably on
        # Windows), so assert only after the next sweep at t≈2s has surely run.
        obj = cachebox.TTLCache(10, 1, {1: 1, 2: 2, 3: 3}, sweep_interval=1)

        # __len__ doesn't call expire itself
        assert len(obj) == 3
        time.sleep(2.5)
        assert len(obj) == 0


class TestVTTLCache(
    mixins.InitializeMixin,
    mixins.InsertAndGetMixin,
    mixins.PopitemMixin,
    mixins.SetDefaultMixin,
    mixins.SetDefaultWithMixin,
    mixins.PopAndDeleteMixin,
    mixins.UpdateMixin,
    mixins.IntrospectionMixin,
    mixins.IterationMixin,
    mixins.DrainClearShrinkMixin,
    mixins.CopyMixin,
    mixins.GetSizeOfMixin,
    mixins.EdgeCasesMixin,
    mixins.IssuesMixin,
    mixins.FuzzyMixin,
):
    def create_cache(
        self,
        maxsize: int = 10,
        iterable: typing.Any = None,
        capacity: int = 0,
        getsizeof: typing.Any = None,
    ) -> cachebox.VTTLCache:
        return cachebox.VTTLCache(
            maxsize,
            iterable,
            100,
            capacity=capacity,
            getsizeof=getsizeof,
        )


class TestVTTLCachePolicy(mixins.SweepIntervalMixin):
    def create_cache(
        self,
        maxsize: int = 10,
        iterable: typing.Any = None,
        capacity: int = 0,
        getsizeof: typing.Any = None,
        sweep_interval: float | timedelta | None = None,
    ) -> cachebox.VTTLCache:
        return cachebox.VTTLCache(
            maxsize,
            iterable,
            100,
            capacity=capacity,
            getsizeof=getsizeof,
            sweep_interval=sweep_interval,
        )

    def test_item_accessible_before_ttl(self):
        c = self.create_cache()
        c.insert("k", "v", ttl=0.5)
        assert c["k"] == "v"

    def test_item_expires_after_ttl(self):
        c = self.create_cache()
        c.insert("k", "v", ttl=0.1)
        time.sleep(0.15)
        assert "k" not in c

    def test_iterator_len_skips_item_expired_after_creation(self):
        c = self.create_cache()
        c.insert("alive", 1, ttl=10)
        c.insert("soon", 2, ttl=0.2)

        it = c.keys()
        assert len(it) == 2

        time.sleep(0.25)
        assert len(it) == 1

        # asking for the length does not consume the iterator
        assert list(it) == ["alive"]

    def test_expired_item_not_returned_by_get(self):
        c = self.create_cache()
        c.insert("k", "v", ttl=0.1)
        time.sleep(0.15)
        assert c.get("k") is None
        assert c.get("k", "default") == "default"

    def test_expired_item_raises_on_getitem(self):
        c = self.create_cache()
        c.insert("k", "v", ttl=0.1)
        time.sleep(0.15)
        with pytest.raises(KeyError):
            _ = c["k"]

    def test_no_ttl_item_never_expires(self):
        c = self.create_cache()
        c.insert("k", "v")  # no TTL
        time.sleep(0.1)
        assert c["k"] == "v"

    def test_expired_key_not_in_contains(self):
        c = self.create_cache()
        c.insert("k", "v", ttl=0.1)
        time.sleep(0.15)
        assert not c.contains("k")
        assert "k" not in c

    def test_ttl_as_float(self):
        c = self.create_cache()
        c.insert("k", "v", ttl=0.1)
        time.sleep(0.15)
        assert "k" not in c

    def test_ttl_as_timedelta(self):
        c = self.create_cache()
        c.insert("k", "v", ttl=timedelta(milliseconds=100))
        time.sleep(0.15)
        assert "k" not in c

    def test_ttl_too_large_never_expires(self):
        # used to panic, which aborts the process in release builds
        c = self.create_cache()
        for ttl in (float("inf"), 1e20, timedelta.max):
            c.insert("k", "v", ttl=ttl)
            assert c.get_with_expire("k")[1] > 1e9

        c = pickle.loads(pickle.dumps(c))
        assert c["k"] == "v"

    def test_ttl_as_datetime(self):
        c = self.create_cache()
        expiry = datetime.now() + timedelta(milliseconds=100)
        c.insert("k", "v", ttl=expiry)
        assert "k" in c
        time.sleep(0.15)
        assert "k" not in c

    def test_datetime_in_the_past_expires_immediately(self):
        c = self.create_cache()
        past = datetime.now(tz=timezone.utc) - timedelta(seconds=1)
        c.insert("k", "v", ttl=past)
        assert "k" not in c

        c.insert("k", "v", ttl=-0.1)
        assert "k" not in c

        c.insert("k", "v", ttl=-1)
        assert "k" not in c

        c.insert("k", "v", ttl=timedelta(days=-1))
        assert "k" not in c

    def test_items_have_independent_ttls(self):
        c = self.create_cache()
        c.insert("short", "s", ttl=0.1)
        c.insert("long", "l", ttl=1.0)
        time.sleep(0.15)
        assert "short" not in c
        assert "long" in c

    def test_mixed_ttl_and_no_ttl(self):
        c = self.create_cache()
        c.insert("expires", "e", ttl=0.1)
        c.insert("permanent", "p")
        time.sleep(0.15)
        assert "expires" not in c
        assert "permanent" in c

    def test_multiple_items_expire_independently(self):
        c = self.create_cache()
        c.insert("a", 1, ttl=0.2)
        c.insert("b", 2, ttl=0.6)
        c.insert("c", 3, ttl=1)
        time.sleep(0.2)
        assert "a" not in c
        assert "b" in c
        assert "c" in c
        time.sleep(0.4)
        assert "b" not in c
        assert "c" in c

    def test_reinsertion_resets_ttl(self):
        c = self.create_cache()
        c.insert("k", "v1", ttl=0.2)
        time.sleep(0.1)
        c.insert("k", "v2", ttl=0.3)
        time.sleep(0.15)
        # original TTL would have expired; new one should not
        assert "k" in c
        assert c["k"] == "v2"

    def test_reinsertion_without_ttl_makes_permanent(self):
        c = self.create_cache()
        c.insert("k", "v1", ttl=0.1)
        c.insert("k", "v2")  # no TTL — should become permanent
        time.sleep(0.15)
        assert "k" in c

    def test_setitem_uses_no_ttl(self):
        """__setitem__ inserts without TTL; previously TTL'd key should persist."""
        c = self.create_cache()
        c.insert("k", "v1", ttl=0.1)
        c["k"] = "v2"
        time.sleep(0.15)
        assert "k" in c
        assert c["k"] == "v2"

    def test_update_applies_ttl_to_all_items(self):
        c = self.create_cache()
        c.update({"a": 1, "b": 2}, ttl=0.1)
        time.sleep(0.15)
        assert "a" not in c
        assert "b" not in c

    def test_update_without_ttl_items_are_permanent(self):
        c = self.create_cache()
        c.update({"a": 1, "b": 2})
        time.sleep(0.1)
        assert "a" in c
        assert "b" in c

    def test_update_mixes_with_existing_items(self):
        c = self.create_cache()
        c.insert("perm", 0)
        c.update({"temp": 1}, ttl=0.1)
        time.sleep(0.15)
        assert "temp" not in c
        assert "perm" in c

    def test_setdefault_inserts_with_ttl_when_absent(self):
        c = self.create_cache()
        c.setdefault("k", "v", ttl=0.1)
        assert c["k"] == "v"
        time.sleep(0.15)
        assert "k" not in c

    def test_setdefault_does_not_update_existing_key(self):
        c = self.create_cache()
        c.insert("k", "original", ttl=1.0)
        c.setdefault("k", "new", ttl=0.1)
        time.sleep(0.15)
        # should still be there with original TTL
        assert c["k"] == "original"

    def test_popitem_removes_soonest_expiring_item(self):
        c = self.create_cache()
        c.insert("soon", "s", ttl=0.1)
        c.insert("later", "l", ttl=10.0)
        key, _ = c.popitem()
        assert key == "soon"

    def test_popitem_prefers_expiring_over_permanent(self):
        c = self.create_cache()
        c.insert("perm", "p")
        c.insert("temp", "t", ttl=0.5)
        key, _ = c.popitem()
        assert key == "temp"

    def test_popitem_on_empty_raises(self):
        c = self.create_cache()
        with pytest.raises(KeyError):
            c.popitem()

    def test_popitem_expire_keys(self):
        """popitem() must always expire all expired keys, and return the soonest expiring *alive* inserted entry."""
        cache = self.create_cache(5)

        cache.insert(1, "a", ttl=0.5)
        cache.insert(2, "b", ttl=2)
        cache.insert(3, "c", ttl=None)
        cache.insert(4, "d", ttl=0.1)
        cache.insert(5, "e", ttl=3)

        time.sleep(0.5)

        key, value = cache.popitem()
        assert key == 2
        assert value == "b"

    def test_popitem_follows_expiry_after_ttl_changes(self):
        c = cachebox.VTTLCache(10)
        c.insert("a", 1, ttl=100)
        c.insert("b", 2, ttl=200)
        c.insert("c", 3, ttl=300)
        assert c.popitem()[0] == "a"  # establishes the order
        c.insert("c", 3, ttl=50)  # moved to the front
        c.insert("b", 2, ttl=None)  # moved to the back
        c.insert("d", 4, ttl=150)
        assert [c.popitem()[0] for _ in range(3)] == ["c", "d", "b"]

    def test_entries_without_ttl_evicted_in_insertion_order(self):
        c = cachebox.VTTLCache(3)
        c.insert("x", 1, ttl=None)
        c.insert("y", 2, ttl=None)
        c.insert("z", 3, ttl=None)
        c.insert("w", 4, ttl=None)  # evicts the oldest permanent entry
        assert sorted(c.keys()) == ["w", "y", "z"]
        assert [c.popitem()[0] for _ in range(3)] == ["y", "z", "w"]

    def test_expire_removes_stale_items(self):
        c = self.create_cache()
        c.insert("stale", "s", ttl=0.1)
        c.insert("fresh", "f", ttl=10.0)
        time.sleep(0.15)
        c.expire()
        assert "stale" not in c
        assert "fresh" in c

    def test_expire_does_not_remove_unexpired_items(self):
        c = self.create_cache()
        c.insert("a", 1, ttl=10.0)
        c.insert("b", 2)
        c.expire()
        assert "a" in c
        assert "b" in c

    def test_expire_reuse_retains_capacity(self):
        c = self.create_cache()
        c.insert("k", "v", ttl=0.1)
        cap_before = c.capacity()
        time.sleep(0.15)
        c.expire(reuse=True)
        assert c.capacity() >= cap_before

    def test_soonest_expiring_evicted_when_full(self):
        c = self.create_cache(maxsize=2)
        c.insert("a", 1, ttl=0.2)
        c.insert("b", 2, ttl=10.0)
        # inserting a third item must evict "a" (soonest expiry)
        c.insert("c", 3, ttl=10.0)
        assert "b" in c
        assert "c" in c
        assert "a" not in c

    def test_expired_items_cleared_on_insert_when_full(self):
        c = self.create_cache(maxsize=2)
        c.insert("a", 1, ttl=0.1)
        c.insert("b", 2, ttl=0.1)
        time.sleep(0.15)
        # both expired; inserting should succeed
        c.insert("c", 3)
        assert "c" in c

    def test_keys_excludes_expired(self):
        c = self.create_cache()
        c.insert("exp", "e", ttl=0.1)
        c.insert("live", "l")
        time.sleep(0.15)
        assert "exp" not in list(c.keys())
        assert "live" in list(c.keys())

    def test_values_excludes_expired(self):
        c = self.create_cache()
        c.insert("exp", "expired_val", ttl=0.1)
        c.insert("live", "live_val")
        time.sleep(0.15)
        assert "expired_val" not in list(c.values())
        assert "live_val" in list(c.values())

    def test_items_excludes_expired(self):
        c = self.create_cache()
        c.insert("exp", "e", ttl=0.1)
        c.insert("live", "l")
        time.sleep(0.15)
        keys = [k for k, _ in c.items()]
        assert "exp" not in keys
        assert "live" in keys

    def test_get_with_expire(self):
        obj = self.create_cache(2)

        obj.insert(1, 1, 10)
        time.sleep(0.1)
        value, dur = obj.get_with_expire(1)
        assert 1 == value
        assert isinstance(dur, float) and 10 > dur > 9, (
            f"10 > dur > 9 failed [dur: {dur}]"
        )

        obj.insert(1, 1, None)
        time.sleep(0.1)
        value, dur = obj.get_with_expire(1)
        assert 1 == value
        assert dur is None, f"dur is None failed [dur: {dur}]"

        value, dur = obj.get_with_expire("no-exists")
        assert value is None
        assert dur is None

        value, dur = obj.get_with_expire("no-exists", "value")
        assert "value" == value
        assert dur is None

    def test_pop_with_expire(self):
        obj = self.create_cache(2)

        obj.insert(1, 1, 10)
        time.sleep(0.1)
        value, dur = obj.pop_with_expire(1)
        assert 1 == value
        assert isinstance(dur, float) and 10 > dur > 9, (
            f"10 > dur > 9 failed [dur: {dur}]"
        )

        obj.insert(1, 1, None)
        time.sleep(0.1)
        value, dur = obj.pop_with_expire(1)
        assert 1 == value
        assert dur is None, f"dur is None failed [dur: {dur}]"

        value, dur = obj.pop_with_expire("no-exists", None)
        assert value is None
        assert dur is None

        value, dur = obj.pop_with_expire("no-exists", "value")
        assert "value" == value
        assert dur is None

    def test_popitem_with_expire(self):
        obj = self.create_cache(2)

        obj.insert(1, 1, 10)
        obj.insert(2, 2, 20)
        time.sleep(0.1)
        key, value, dur = obj.popitem_with_expire()
        assert (1, 1) == (key, value)
        assert isinstance(dur, float) and 10 > dur > 9, (
            f"10 > dur > 9 failed [dur: {dur}]"
        )

        key, value, dur = obj.popitem_with_expire()
        assert (2, 2) == (key, value)
        assert isinstance(dur, float) and 20 > dur > 19, (
            f"20 > dur > 19 failed [dur: {dur}]"
        )

        with pytest.raises(KeyError):
            obj.popitem_with_expire()

    def test_items_with_expire(self):
        # no need to test completely items_with_expire
        # because it's tested in test_iterators
        obj = self.create_cache(10, {1: 2, 3: 4})
        for key, val, ttl in obj.items_with_expire():
            assert key in obj
            assert val == obj[key]
            assert isinstance(ttl, float)

    def test_sweep_interval(self):
        obj = cachebox.VTTLCache(10, {1: 1, 2: 2, 3: 3}, 3, sweep_interval=3)

        # __len__ doesn't call expire itself
        assert len(obj) == 3
        time.sleep(3.5)
        assert len(obj) == 0


def test_onceinit_doesnt_panic(cache_cls: type[cachebox.BaseCacheImpl]):
    class Child(cache_cls):
        def __init__(self) -> None:
            pass

    c = Child()

    with pytest.raises(RuntimeError, match="not"):
        c.is_full()
