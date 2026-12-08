import copy as stdcopy
import dataclasses
import gc
import pickle
import platform
import subprocess
import sys
import sysconfig
import threading
import time
import typing
import weakref
from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

import cachebox

# Strategy for keys that are hashable (str, int, tuple of ints)
hashable_keys = st.one_of(
    st.text(),
    st.integers(),
    st.floats(allow_nan=False),
    st.decimals(allow_nan=False),
    st.tuples(st.integers(), st.integers()),
)

# Strategy for arbitrary values
any_value = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(),
    st.floats(allow_nan=False),
    st.text(),
    st.binary(),
    st.lists(st.integers(), max_size=5),
)


class BaseMixin:
    def create_cache(
        self,
        maxsize: int = 10,
        iterable: typing.Any = None,
        capacity: int = 0,
        getsizeof: typing.Any = None,
    ) -> cachebox.BaseCacheImpl:
        raise NotImplementedError


class InitializeMixin(BaseMixin):
    def test_empty_on_creation(self):
        cache = self.create_cache()
        assert len(cache) == 0

    def test_maxsize_stored(self):
        cache = self.create_cache()
        assert cache.maxsize == 10

    def test_maxsize_zero_means_unlimited(self):
        cache = self.create_cache(0)
        assert cache.maxsize == sys.maxsize

    def test_init_from_dict(self):
        c = self.create_cache(maxsize=10, iterable={"a": 1, "b": 2})
        assert c.get("a") == 1
        assert c.get("b") == 2
        assert len(c) == 2

    def test_init_from_list_of_tuples(self):
        c = self.create_cache(maxsize=10, iterable=[("x", 10), ("y", 20)])
        assert c.get("x") == 10
        assert c.get("y") == 20

    def test_init_from_other_cache(self):
        iterable = self.create_cache(
            maxsize=10, iterable=[("x", 10), ("y", 20)]
        )

        c = self.create_cache(maxsize=10, iterable=iterable)
        assert c.get("x") == 10
        assert c.get("y") == 20

    def test_capacity_param(self):
        c = self.create_cache(maxsize=10, capacity=10)
        assert c.capacity() >= 10

    def test_getsizeof_stored(self):
        sizer = lambda k, v: len(v)

        c = self.create_cache(maxsize=100, getsizeof=sizer)
        assert c.getsizeof is sizer

    def test_gc_traverse_clear(self):
        c = self.create_cache(maxsize=100)
        gc.collect(0)

        c_type = type(c)
        c = c_type.__new__(c_type)
        gc.collect(0)


class InsertAndGetMixin(BaseMixin):
    def test_evicted_value_may_read_the_cache(self):
        # the finalizer of an evicted value is Python code; a deadlock here
        # would never return, so the calls run in a child process
        if isinstance(self.create_cache(), cachebox.Cache):
            pytest.skip("Cache doesn't evict")

        name = type(self.create_cache()).__name__

        try:
            done = subprocess.run(
                [sys.executable, "-c", EVICTED_VALUE_READING_THE_CACHE, name],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(f"{name} insert evicting a value never returned")

        assert done.stdout.strip() == "ok", done.stderr

    def test_key_eq_may_trigger_the_gc(self):
        # __eq__ runs in the middle of a probe, with the lock held; a deadlock
        # here would keep the GIL, so the call runs in a child process
        name = type(self.create_cache()).__name__

        try:
            done = subprocess.run(
                [sys.executable, "-c", EQ_TRIGGERING_GC, name],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(f"{name}.get() with a colliding key never returned")

        assert done.stdout.strip() == "ok", done.stderr

    def test_insert_returns_none_on_new_key(self):
        cache = self.create_cache()

        result = cache.insert("k", "v")
        assert result is None

    def test_insert_returns_old_value_on_update(self):
        cache = self.create_cache()

        cache.insert("k", "v1")
        result = cache.insert("k", "v2")
        assert result == "v1"

    def test_get_existing_key(self):
        cache = self.create_cache()

        cache.insert("k", 42)
        assert cache.get("k") == 42

    def test_get_missing_key_returns_none(self):
        cache = self.create_cache()

        assert cache.get("nope") is None

    def test_get_missing_key_returns_custom_default(self):
        cache = self.create_cache()

        assert cache.get("nope", "fallback") == "fallback"

    def test_setitem_getitem(self):
        cache = self.create_cache()

        cache["k"] = "v"
        assert cache["k"] == "v"

    def test_getitem_missing_raises_keyerror(self):
        cache = self.create_cache()

        with pytest.raises(KeyError):
            _ = cache["ghost"]

    def test_none_value_stored_correctly(self):
        cache = self.create_cache()

        cache.insert("k", None)
        # None value is present — default should NOT be returned
        assert cache.get("k", "MISS") is None

    def test_overwrite_keeps_len_unchanged(self):
        cache = self.create_cache()

        cache.insert("k", 1)
        cache.insert("k", 2)
        assert len(cache) == 1

    def test_insert_get_raw_type(self):
        class AType:
            pass

        cache = self.create_cache()
        cache[AType] = AType
        assert cache[AType] is AType


class PopitemMixin(BaseMixin):
    def test_popitem_raises_keyerror(self):
        cache = self.create_cache()

        with pytest.raises(KeyError):
            cache.popitem()

    def test_popitem_updates_currsize(self):
        cache = self.create_cache(10, {i: i for i in range(20)})

        assert cache.is_full()
        assert cache.remaining_size() == 0
        assert cache.current_size() == 10
        assert len(cache) == 10

        cache.popitem()

        assert not cache.is_full()
        assert cache.remaining_size() == 1
        assert cache.current_size() == 9
        assert len(cache) == 9


class SetDefaultMixin(BaseMixin):
    def test_setdefault_inserts_when_absent(self):
        cache = self.create_cache()

        result = cache.setdefault("k", "default")
        assert result == "default"
        assert cache.get("k") == "default"

    def test_setdefault_returns_existing_value(self):
        cache = self.create_cache()

        cache.insert("k", "existing")
        result = cache.setdefault("k", "default")
        assert result == "existing"
        assert cache.get("k") == "existing"


DROPPED_VALUE_TRIGGERING_GC = """
import gc
import sys

import cachebox

name = sys.argv[1]
cls = getattr(cachebox, name)
cache = cls(10, global_ttl=60) if name == "TTLCache" else cls(10)


class Boom:
    def __del__(self):
        gc.collect()


cache.insert("k", Boom())
cache.clear()
print("ok")
"""

EQ_TRIGGERING_GC = """
import gc
import sys

import cachebox

name = sys.argv[1]
cls = getattr(cachebox, name)
cache = cls(10, global_ttl=60) if name == "TTLCache" else cls(10)


class Key:
    def __init__(self, name):
        self.name = name

    def __hash__(self):
        return 42  # same hash for every key, so lookups have to call __eq__

    def __eq__(self, other):
        gc.collect()
        return self.name == other.name


cache.insert(Key("a"), 1)
assert cache.get(Key("b")) is None
print("ok")
"""

EVICTED_VALUE_READING_THE_CACHE = """
import sys

import cachebox

name = sys.argv[1]
cls = getattr(cachebox, name)
cache = cls(1, global_ttl=60) if name == "TTLCache" else cls(1)


class Value:
    def __del__(self):
        cache.get("missing")


cache.insert("a", Value())
cache.insert("b", 1)
cache["c"] = Value()
cache.setdefault("d", 1)
cache["e"] = Value()
cache.setdefault_with("f", lambda: 1)
cache["g"] = Value()
cache.update({"g": 1})
cache["h"] = Value()
cache.update([("i", Value())])
cache.update(iter([("j", 1)]))
cache.update({i: Value() for i in range(200)})
cache.update([(i, Value()) for i in range(200)])
cache.update((i, Value()) for i in range(2000))
print("ok")
"""

FACTORY_TOUCHING_CACHE = """
import gc
import sys

import cachebox

name = sys.argv[1]
cls = getattr(cachebox, name)
cache = cls(10, global_ttl=60) if name == "TTLCache" else cls(10)
cache.insert("seen", "value")


def factory():
    gc.collect()
    return cache["seen"]


assert cache.setdefault_with("k", factory) == "value"
print("ok")
"""


class SetDefaultWithMixin(BaseMixin):
    def test_setdefault_with_inserts_when_absent(self):
        cache = self.create_cache()

        factory = Mock(return_value="default")
        result = cache.setdefault_with("k", factory)
        assert result == "default"
        assert cache.get("k") == "default"

        factory.assert_called_once()

    def test_setdefault_with_returns_existing_value(self):
        cache = self.create_cache()
        cache.insert("k", "existing")

        factory = Mock(return_value="default")
        result = cache.setdefault_with("k", factory)
        assert result == "existing"
        assert cache.get("k") == "existing"

        factory.assert_not_called()

    def test_setdefault_with_not_copy(self):
        cache = self.create_cache()

        obj = {1: 2}
        result = cache.setdefault_with("k", lambda: obj)
        assert result is obj
        assert cache.get("k") is obj

    def test_setdefault_with_exception_propagates(self):
        cache = self.create_cache()

        factory = Mock(side_effect=ValueError("boom"))

        with pytest.raises(ValueError):
            cache.setdefault_with("k", factory)

    def test_setdefault_with_factory_may_touch_the_cache_and_the_gc(self):
        # a deadlock here would keep the GIL, so the call runs in a child process
        name = type(self.create_cache()).__name__

        try:
            done = subprocess.run(
                [sys.executable, "-c", FACTORY_TOUCHING_CACHE, name],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(f"{name}.setdefault_with never returned")

        assert done.stdout.strip() == "ok", done.stderr


class PopAndDeleteMixin(BaseMixin):
    def test_pop_existing_key(self):
        cache = self.create_cache()

        cache.insert("k", "v")
        result = cache.pop("k")
        assert result == "v"
        assert cache.get("k") is None

    def test_pop_missing_key_with_default(self):
        cache = self.create_cache()

        assert cache.pop("ghost", "default") == "default"

    def test_pop_missing_key_raises_keyerror(self):
        cache = self.create_cache()

        with pytest.raises(KeyError):
            cache.pop("ghost")

    def test_delitem_existing_key(self):
        cache = self.create_cache()

        cache["k"] = "v"
        del cache["k"]
        assert cache.get("k") is None

    def test_delitem_missing_key_raises_keyerror(self):
        cache = self.create_cache()

        with pytest.raises(KeyError):
            del cache["ghost"]


class UpdateMixin(BaseMixin):
    def test_update_from_dict(self):
        cache = self.create_cache()

        cache.update({"a": 1, "b": 2})
        assert cache.get("a") == 1
        assert cache.get("b") == 2

    def test_update_from_other(self):
        iterable = self.create_cache(10, ((str(i), i) for i in range(10)))
        cache = self.create_cache()

        cache.update(iterable)
        for i in range(10):
            assert cache.get(str(i)) == i

    def test_update_from_list_of_tuples(self):
        cache = self.create_cache()

        cache.update([("x", 10), ("y", 20)])
        assert cache.get("x") == 10
        assert cache.get("y") == 20

    def test_update_overwrites_existing(self):
        cache = self.create_cache()

        cache.insert("a", 1)
        cache.update({"a": 99})
        assert cache.get("a") == 99

    def test_update_from_tuple_set_and_list_subclass(self):
        cache = self.create_cache()

        cache.update((("t", 1),))
        cache.update({("s", 2)})
        cache.update(frozenset({("f", 3)}))

        class Pairs(list):
            # a subclass may run Python code (even this cache) while iterated
            def __iter__(self):
                assert len(cache) >= 0
                return super().__iter__()

        cache.update(Pairs([("l", 4)]))
        assert [cache.get(k) for k in "tsfl"] == [1, 2, 3, 4]

    def test_update_keeps_entries_read_before_an_error(self):
        cache = self.create_cache()

        def pairs():
            yield "a", 1
            yield "b", 2
            raise ValueError("stop")

        with pytest.raises(ValueError, match="stop"):
            cache.update(pairs())

        assert cache.get("a") == 1
        assert cache.get("b") == 2

    def test_update_memory_follows_the_cache_not_the_input(self):
        tracemalloc = pytest.importorskip("tracemalloc")  # not on PyPy
        cache = self.create_cache(10)
        if isinstance(cache, cachebox.Cache):
            pytest.skip("Cache does not evict")

        tracemalloc.start()
        try:
            cache.update((i, bytes(1000)) for i in range(20_000))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        # all 20k values alive at once would be about 20 MB
        assert peak < 5_000_000, peak

    def test_update_ignores_a_wrong_len(self):
        class Lying:
            def __len__(self):
                return 2**62

            def __iter__(self):
                return iter([("a", 1)])

        cache = self.create_cache()

        cache.update(Lying())
        assert cache.get("a") == 1

    def test_update_invalid_argument(self):
        cache = self.create_cache()

        with pytest.raises(TypeError):
            cache.update("abc")  # type: ignore

        with pytest.raises(TypeError):
            cache.update({1, 2, 3})  # type: ignore

        class _invalid_items:
            def items(self):
                return [1, 2, 3]

        with pytest.raises(TypeError):
            cache.update(_invalid_items())  # type: ignore


REPR_OF_A_CACHE_INSIDE_ITSELF = """
import sys

import cachebox

name = sys.argv[1]
cls = getattr(cachebox, name)
cache = cls(10, global_ttl=60) if name == "TTLCache" else cls(10)
cache.insert("self", cache)
print(repr(cache))
"""


class IntrospectionMixin(BaseMixin):
    def test_repr_of_a_cache_inside_itself(self):
        # repr() of the value is Python code; a deadlock here would never
        # return, so the call runs in a child process
        name = type(self.create_cache()).__name__

        try:
            done = subprocess.run(
                [sys.executable, "-c", REPR_OF_A_CACHE_INSIDE_ITSELF, name],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(f"repr() of a {name} inside itself never returned")

        assert done.stdout.strip().endswith("({'self':...})"), done.stderr

    def test_len_reflects_insertions(self):
        cache = self.create_cache()

        assert len(cache) == 0
        cache.insert("a", 1)
        assert len(cache) == 1
        cache.insert("b", 2)
        assert len(cache) == 2

    def test_current_size_equals_len_without_getsizeof(self):
        cache = self.create_cache()

        cache.insert("a", 1)
        cache.insert("b", 2)
        assert cache.current_size() == len(cache)

    def test_remaining_size(self):
        cache = self.create_cache()

        cache.insert("a", 1)
        assert cache.remaining_size() == cache.maxsize - cache.current_size()

    def test_is_empty_on_new_cache(self):
        cache = self.create_cache()

        assert cache.is_empty()

    def test_is_not_empty_after_insert(self):
        cache = self.create_cache()

        cache.insert("k", "v")
        assert not cache.is_empty()

    def test_bool_false_when_empty(self):
        cache = self.create_cache()

        assert not bool(cache)

    def test_bool_true_when_not_empty(self):
        cache = self.create_cache()

        cache.insert("k", "v")
        assert bool(cache)

    def test_contains_operator(self):
        cache = self.create_cache()

        cache.insert("k", "v")
        assert "k" in cache
        assert "ghost" not in cache

    def test_contains_method(self):
        cache = self.create_cache()

        cache.insert("k", "v")
        assert cache.contains("k")
        assert not cache.contains("ghost")

    def test_repr_string(self):
        cache = self.create_cache()

        cache.insert("k", "v")
        out = repr(cache)

        assert isinstance(out, str)
        assert type(cache).__name__ in out

    def test_eq_same_contents(self):
        c1 = self.create_cache(maxsize=10, iterable={"a": 1})
        c2 = self.create_cache(maxsize=10, iterable={"a": 1})
        assert c1 == c2

    def test_ne_different_contents(self):
        c1 = self.create_cache(maxsize=10, iterable={"a": 1})
        c2 = self.create_cache(maxsize=10, iterable={"b": 2})
        assert c1 != c2


WALKING_A_TEMPORARY_CACHE = """
import sys

import cachebox

name = sys.argv[1]
cls = getattr(cachebox, name)


def make():
    cache = cls(10, global_ttl=60) if name == "TTLCache" else cls(10)
    cache.update({"a": 1, "b": 2})
    return cache


# nothing else holds the cache by the time the walk starts
assert set(make().keys()) == {"a", "b"}
assert set(make().items()) == {("a", 1), ("b", 2)}
assert sorted(make().values()) == [1, 2]
print("ok")
"""

ITERATING_WHILE_OTHER_THREADS_MUTATE = """
import faulthandler
import random
import sys
import threading
import time

import cachebox

name = sys.argv[1]
cls = getattr(cachebox, name)
if name == "TTLCache":
    cache = cls(500, global_ttl=60)
elif name == "Cache":
    cache = cls(0)
else:
    cache = cls(500)

if name == "VTTLCache":
    def put(key):
        cache.insert(key, key, 60)
else:
    def put(key):
        cache[key] = key

stop = threading.Event()
errors = []
# a hang prints every thread's stack before the parent's timeout
faulthandler.dump_traceback_later(50, exit=True)


def worker(seed):
    rng = random.Random(seed)
    while not stop.is_set():
        key = rng.randrange(2000)
        op = rng.random()
        try:
            if op < 0.25:
                cache.get(key)
            elif op < 0.55:
                put(key)
            elif op < 0.7:
                cache.pop(key, None)
            else:
                if rng.random() < 0.5:
                    view = rng.choice((cache.keys, cache.values))()
                    bool(view), len(view)
                    for _ in view:
                        pass
                else:
                    # every entry is key -> key: a torn or reused-node read shows up here
                    view = cache.items()
                    bool(view), len(view)
                    seen = set()
                    for k, v in view:
                        if k != v or k in seen:
                            raise AssertionError(f"items() yielded {k!r} -> {v!r}")
                        seen.add(k)
        except RuntimeError:
            pass  # the cache changed during iteration: expected
        except Exception as e:
            errors.append(repr(e))
            return


threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
for t in threads:
    t.start()
time.sleep(2)
stop.set()
for t in threads:
    t.join()

assert not errors, errors[:3]
print("ok")
"""


class IterationMixin(BaseMixin):
    def test_keys_returns_all_keys(self):
        cache = self.create_cache()

        cache.update({"a": 1, "b": 2, "c": 3})
        assert set(cache.keys()) == {"a", "b", "c"}

    def test_values_returns_all_values(self):
        cache = self.create_cache()

        cache.update({"a": 1, "b": 2, "c": 3})
        assert set(cache.values()) == {1, 2, 3}

    def test_items_returns_all_pairs(self):
        cache = self.create_cache()

        cache.update({"a": 1, "b": 2})
        assert set(cache.items()) == {("a", 1), ("b", 2)}

    def test_iter_yields_keys(self):
        cache = self.create_cache()

        cache.update({"x": 10, "y": 20})
        assert set(iter(cache)) == {"x", "y"}

    def test_walking_a_cache_nothing_else_holds(self):
        # reading freed memory faults instead of failing, so it runs in a child process
        name = type(self.create_cache()).__name__

        done = subprocess.run(
            [sys.executable, "-c", WALKING_A_TEMPORARY_CACHE, name],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

        assert done.stdout.strip() == "ok", (
            done.stderr or f"exit code {done.returncode}"
        )

    def test_iterating_while_other_threads_mutate(self):
        # Free-threaded builds: an iterator must not read entries another thread is
        # changing. Reading freed memory faults instead of failing, hence a child process.
        name = type(self.create_cache()).__name__

        try:
            done = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    ITERATING_WHILE_OTHER_THREADS_MUTATE,
                    name,
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(
                f"{name}: iterating while other threads mutate never finished"
            )

        assert done.stdout.strip() == "ok", (
            done.stderr or f"exit code {done.returncode}"
        )

    @pytest.mark.skipif(
        platform.python_implementation() == "PyPy",
        reason="PyPy's GC does not collect cycles through the cache objects: "
        "a cache holding itself is not collected either",
    )
    def test_cache_holding_its_own_iterator_is_collected(self):
        class Canary:
            pass

        canary = Canary()
        ref = weakref.ref(canary)

        cache = self.create_cache()
        cache.insert("canary", canary)
        cache.insert(
            "self", cache.keys()
        )  # the cycle: cache -> iterator -> cache
        del cache, canary
        gc.collect()

        assert ref() is None

    def test_iterators_report_len(self):
        cache = self.create_cache()

        cache.update({"a": 1, "b": 2, "c": 3})
        assert len(cache.keys()) == 3
        assert len(cache.values()) == 3
        assert len(cache.items()) == 3

    def test_iterator_len_counts_what_is_left(self):
        cache = self.create_cache()

        cache.update({"a": 1, "b": 2, "c": 3})
        it = cache.keys()

        next(it)
        assert len(it) == 2

        list(it)
        assert len(it) == 0

    def test_empty_iterator_is_falsy(self):
        cache = self.create_cache()

        assert not cache.keys()
        assert not cache.values()
        assert not cache.items()

        cache.insert("a", 1)
        assert cache.keys()

    def test_iterator_len_after_cache_changed(self):
        cache = self.create_cache()

        cache.insert("a", 1)
        it = cache.keys()
        cache.insert("b", 2)

        with pytest.raises(RuntimeError):
            len(it)

    def test_generation_version_on_remove(self):
        cache = self.create_cache(10, {i: i for i in range(10)})

        with pytest.raises(RuntimeError):
            for _ in cache:
                del cache[9]

        with pytest.raises(RuntimeError):
            for _ in cache.values():
                del cache[8]

        with pytest.raises(RuntimeError):
            for _ in cache.items():
                del cache[7]

        for _ in cache:
            # It should not increment the generation version
            # because the key doesn't exist
            cache.pop("hello", None)

    def test_generation_version_on_insert(self):
        cache = self.create_cache(10, {i: i for i in range(3)})

        with pytest.raises(RuntimeError):
            for _ in cache:
                cache.insert("A", 1)

        with pytest.raises(RuntimeError):
            for _ in cache.values():
                cache.insert("B", 1)

        with pytest.raises(RuntimeError):
            for _ in cache.items():
                cache.insert("C", 1)

        if not isinstance(
            cache, cachebox.LRUCache
        ) and not sysconfig.get_config_var("Py_GIL_DISABLED"):
            for i in cache:
                cache.insert(i, "hello")

        else:
            with pytest.raises(RuntimeError):
                for i in cache:
                    cache.insert(i, "hello")

    def test_generation_version_on_shrink_to_fit(self):
        cache = self.create_cache(10, {i: i for i in range(3)})

        if isinstance(cache, cachebox.LRUCache):
            pytest.skip("LRUCache is excluded")

        with pytest.raises(RuntimeError):
            for _ in cache:
                cache.shrink_to_fit()

    def test_generation_version_on_clear(self):
        cache = self.create_cache(10, {i: i for i in range(3)})

        with pytest.raises(RuntimeError):
            for _ in cache:
                cache.clear()

    def test_generation_version_on_popitem(self):
        cache = self.create_cache(10, {i: i for i in range(3)})

        if isinstance(cache, cachebox.Cache):
            pytest.skip("Cache doesn't implemented popitem")

        with pytest.raises(RuntimeError):
            for _ in cache:
                cache.popitem()


class DrainClearShrinkMixin(BaseMixin):
    def test_dropping_a_value_may_trigger_the_gc(self):
        # a deadlock here would keep the GIL, so the call runs in a child process
        name = type(self.create_cache()).__name__

        try:
            done = subprocess.run(
                [sys.executable, "-c", DROPPED_VALUE_TRIGGERING_GC, name],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(f"{name}.clear() never returned")

        assert done.stdout.strip() == "ok", done.stderr

    def test_clear_removes_all_items(self):
        cache = self.create_cache()

        cache.update({"a": 1, "b": 2})
        cache.clear()
        assert len(cache) == 0
        assert cache.is_empty()
        assert cache.current_size() == 0

    def test_clear_with_reuse(self):
        cache = self.create_cache()

        cache.update({"a": 1, "b": 2})
        cache.clear(reuse=True)
        assert len(cache) == 0

    def test_items_accessible_after_clear_and_reinsert(self):
        cache = self.create_cache()

        cache.insert("a", 1)
        cache.clear()
        cache.insert("b", 2)
        assert cache.get("b") == 2
        assert cache.get("a") is None

    def test_shrink_to_fit_does_not_lose_data(self):
        cache = self.create_cache()

        cache.update({"a": 1, "b": 2, "c": 3})
        cache.shrink_to_fit()
        assert cache.get("a") == 1
        assert cache.get("b") == 2
        assert cache.get("c") == 3


class CopyMixin(BaseMixin):
    def test_copy_has_same_items(self):
        cache = self.create_cache()

        cache.update({"a": 1, "b": 2})
        c2 = cache.copy()
        assert set(c2.items()) == set(cache.items())

    def test_copy_is_independent(self):
        cache = self.create_cache()

        cache.insert("a", 1)
        c2 = cache.copy()
        c2.insert("b", 2)
        assert not cache.contains("b")

    def test_copy_preserves_maxsize(self):
        cache = self.create_cache()

        c2 = cache.copy()
        assert c2.maxsize == cache.maxsize
        assert c2.current_size() == cache.current_size()

    def test_copy_is_shallow(self):
        cache = self.create_cache()

        cache["A"] = [1, 2]
        cache["B"] = {1: 1, 2: 2}

        c2 = cache.copy()

        assert len(cache["A"]) == 2
        assert len(cache["B"]) == 2
        assert len(c2["A"]) == 2
        assert len(c2["B"]) == 2

        c2["A"].append(3)
        c2["B"][3] = 3

        assert len(cache["A"]) == 3
        assert len(cache["B"]) == 3
        assert len(c2["A"]) == 3
        assert len(c2["B"]) == 3

    def test_deepcopy_has_same_items(self):
        cache = self.create_cache()

        cache.update({"a": 1, "b": 2})
        c2 = stdcopy.deepcopy(cache)
        assert set(c2.items()) == set(cache.items())

    def test_deepcopy_is_independent(self):
        cache = self.create_cache()

        cache.insert("a", 1)
        c2 = stdcopy.deepcopy(cache)
        c2.insert("b", 2)
        assert not cache.contains("b")

    def test_deepcopy_preserves_maxsize(self):
        cache = self.create_cache()

        c2 = stdcopy.deepcopy(cache)
        assert c2.maxsize == cache.maxsize
        assert c2.current_size() == cache.current_size()

    def test_deepcopy_is_not_shallow(self):
        cache = self.create_cache()

        cache["A"] = [1, 2]
        cache["B"] = {1: 1, 2: 2}

        c2 = stdcopy.deepcopy(cache)

        assert len(cache["A"]) == 2
        assert len(cache["B"]) == 2
        assert len(c2["A"]) == 2
        assert len(c2["B"]) == 2

        c2["A"].append(3)
        c2["B"][3] = 3

        assert len(cache["A"]) == 2
        assert len(cache["B"]) == 2
        assert len(c2["A"]) == 3
        assert len(c2["B"]) == 3


@dataclasses.dataclass
class Sized:
    size: int
    key: typing.Any

    def __hash__(self) -> int:
        return hash(self.key)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Sized) and self.key == other.key


class GetSizeOfMixin(BaseMixin):
    def test_current_size_uses_getsizeof(self):
        # Each value is a list; size = len(value)
        sizer = lambda k, v: len(v)

        c = self.create_cache(maxsize=10, getsizeof=sizer)
        c.insert("a", [1, 2, 3])  # size 3
        c.insert("b", [1])  # size 1
        assert c.current_size() == 4

    def test_overflow_based_on_weighted_size(self):
        # maxsize=5; each entry costs its value
        sizer = lambda k, v: v

        c = self.create_cache(maxsize=5, getsizeof=sizer)
        c.insert("a", 3)  # size now 3
        c.insert("b", 2)  # size now 5 — full

        if isinstance(c, cachebox.Cache):
            with pytest.raises(OverflowError):
                c.insert("c", 1)  # would push to 6

    def test_getsizeof_invalid_handle_size(self):
        c = self.create_cache(maxsize=5, getsizeof=lambda x, _: len(x))

        with pytest.raises(OverflowError):
            c["more than 5"] = 1

        with pytest.raises(OverflowError):
            c.update({"more than 5": 1})

        with pytest.raises(OverflowError):
            c.update({"5": 1, "more than 5": 2})

        assert "5" in c

    def test_getsizeof_insert_enforced(self):
        c = self.create_cache(
            maxsize=100, getsizeof=lambda x, v: x.size + v.size
        )

        k1 = Sized(10, 1)
        v1 = Sized(80, 101)
        c[k1] = v1

        k2 = Sized(10, 2)
        v2 = Sized(80, 102)

        if isinstance(c, cachebox.Cache):
            with pytest.raises(OverflowError):
                c[k2] = v2

            assert k1 in c

        else:
            c[k2] = v2
            assert k1 not in c
            assert k2 in c
            assert c.current_size() <= c.maxsize

    def test_getsizeof_insert_existing_key_enforced(self):
        c = self.create_cache(maxsize=100, getsizeof=lambda x, _: x.size)

        a_size_10 = Sized(10, "A")
        a_size_100 = Sized(100, "A")

        b_size_10 = Sized(10, "B")

        c[a_size_10] = 1
        c[b_size_10] = 2

        # A(10) -> currsize=10
        # B(10) -> currsize=20
        #
        # A(100) -> currsize=110 - exceeded maxsize, should call evict
        if isinstance(c, cachebox.Cache):
            with pytest.raises(OverflowError):
                c[a_size_100] = "new"

            return

        c[a_size_100] = "new"


class EdgeCasesMixin(BaseMixin):
    def test_integer_keys(self):
        cache = self.create_cache()

        cache.insert(1, "one")
        assert cache.get(1) == "one"

    def test_tuple_keys(self):
        cache = self.create_cache()

        cache.insert((1, 2), "tuple")
        assert cache.get((1, 2)) == "tuple"

    def test_empty_string_key_and_value(self):
        cache = self.create_cache()

        cache.insert("", "")
        assert cache.get("") == ""

    def test_large_value(self):
        unlimited = self.create_cache(0)

        big = "x" * 100_000
        unlimited.insert("big", big)
        assert unlimited.get("big") == big

    def test_multiple_types_as_values(self):
        cache = self.create_cache()

        cache.insert("int", 1)
        cache.insert("list", [1, 2])
        cache.insert("dict", {"a": 1})
        assert cache.get("int") == 1
        assert cache.get("list") == [1, 2]
        assert cache.get("dict") == {"a": 1}

    def test_bad_hash_key(self):

        @dataclasses.dataclass
        class BadHash:
            val: int

            def __hash__(self) -> int:
                return 1

        size = 1000
        cache = self.create_cache(size, capacity=size)

        for i in range(size):
            cache.insert(BadHash(val=i), i)
            cache.get(BadHash(val=i))


CONCURRENT_FINALIZER_INSERTS = """
import sys
import threading

import cachebox

name = sys.argv[1]
cls = getattr(cachebox, name)
cache = cls(100, global_ttl=60) if name == "TTLCache" else cls(100)


class Value:
    def __del__(self):
        self.dropped = True  # any Python-level finalizer


def insert(base):
    for i in range(200_000):
        cache[base + i % 1000] = Value()


threads = [
    threading.Thread(target=insert, args=(b,), daemon=True)
    for b in (0, 10_000)
]

for t in threads:
    t.start()

for t in threads:
    t.join()

print("finished")
"""

UPDATE_RUNNING_PYTHON_CODE = """
import faulthandler
import sys
import threading

import cachebox

name = sys.argv[1]
cls = getattr(cachebox, name)
# a hang prints every thread's stack before the parent's timeout
faulthandler.dump_traceback_later(50, exit=True)
# switch threads as often as possible, also inside Key.__eq__
sys.setswitchinterval(1e-6)


def make(n):
    cache = cls(0, global_ttl=60) if name == "TTLCache" else cls(0)
    for i in range(n):
        cache[Key(i)] = i
    return cache


class Key:
    def __init__(self, v):
        self.v = v

    def __hash__(self):
        return self.v

    def __eq__(self, other):
        return self.v == other.v


# the iterable reads the cache that is being updated
a = make(10)
a.update((Key(i), a.get(Key(i), 0) + 1) for i in range(20))
assert a.get(Key(19)) == 1, a.get(Key(19))

# two caches updated from each other
a, b = make(200), make(200)


def update(x, y):
    for _ in range(100):
        x.update(y)


threads = [
    threading.Thread(target=update, args=(a, b)),
    threading.Thread(target=update, args=(b, a)),
]
for t in threads:
    t.start()
for t in threads:
    t.join()
print("ok")
"""

LOCK_WAITERS_WITH_FINALIZERS = """
import faulthandler
import random
import sys
import threading
import time

import cachebox

name = sys.argv[1]
cls = getattr(cachebox, name)
if name == "TTLCache":
    cache = cls(500, global_ttl=60)
elif name == "Cache":
    cache = cls(0)
else:
    cache = cls(500)

# a hang prints every thread's stack before the parent's timeout
faulthandler.dump_traceback_later(50, exit=True)
# switch threads as often as possible, also in the middle of a finalizer
sys.setswitchinterval(1e-6)

errors = []
threading.excepthook = lambda args: errors.append(repr(args.exc_value))


class Value:
    def __del__(self):
        # runs while clear() or an eviction holds the cache lock
        self.dropped = True


# every method that waits for the cache lock without an argument
methods = [
    getattr(cache, m)
    for m in (
        "__len__", "__bool__", "__sizeof__", "capacity", "current_size",
        "is_empty", "is_full", "shrink_to_fit", "popitem", "clear",
    )
]
methods += [
    getattr(cache, m)
    for m in ("remaining_size", "expire", "popitem_with_expire")
    if hasattr(cache, m)
]
stop = threading.Event()


def worker(seed):
    rng = random.Random(seed)
    while not stop.is_set():
        if rng.random() < 0.6:
            cache[rng.randrange(2000)] = Value()
        else:
            try:
                rng.choice(methods)()
            except (KeyError, OverflowError):
                pass  # empty cache, or Cache has nothing to pop


deadline = time.monotonic() + 3
started = 0
while time.monotonic() < deadline:
    # starting threads stops the world on free-threaded builds
    batch = [threading.Thread(target=worker, args=(started + i,)) for i in range(8)]
    for t in batch:
        t.start()
    started += len(batch)
    time.sleep(0.1)
    stop.set()
    for t in batch:
        t.join()
    stop.clear()

assert not errors, errors[:3]
print("ok")
"""

COMPARE_WITH_ARGUMENTS_SWAPPED = """
import faulthandler
import sys
import threading

import cachebox

name = sys.argv[1]
cls = getattr(cachebox, name)
# a hang prints every thread's stack before the parent's timeout
faulthandler.dump_traceback_later(50, exit=True)
# switch threads as often as possible, also inside Key.__eq__
sys.setswitchinterval(1e-6)


class Key:
    def __init__(self, v):
        self.v = v

    def __hash__(self):
        return self.v

    def __eq__(self, other):
        return self.v == other.v


def make():
    cache = cls(0, global_ttl=60) if name == "TTLCache" else cls(0)
    for i in range(200):
        cache[Key(i)] = i
    return cache


a, b = make(), make()


def compare(x, y):
    for _ in range(300):
        assert x == y
        assert not x != y


threads = [
    threading.Thread(target=compare, args=(a, b)),
    threading.Thread(target=compare, args=(b, a)),
]
for t in threads:
    t.start()
for t in threads:
    t.join()
print("ok")
"""


class IssuesMixin(BaseMixin):
    def test_issue_5(self):
        # https://github.com/awolverp/cachebox/issues/5

        @dataclasses.dataclass
        class EQ:
            val: int

            def __hash__(self) -> int:
                return self.val

        @dataclasses.dataclass
        class NoEQ:
            val: int

            def __hash__(self) -> int:
                return self.val

        size = 1000
        cache = self.create_cache(size, capacity=size)

        for i in range(size):
            cache.insert(NoEQ(val=i), i)
            cache.get(NoEQ(val=i))

        cache = self.create_cache(size, capacity=size)

        for i in range(size):
            cache.insert(EQ(val=i), i)
            cache.get(EQ(val=i))

    def test_concurrent_inserts_with_finalizers(self):
        # https://github.com/awolverp/cachebox/issues/95
        #
        # join() deadlocks instead of raising, and the workers hold the GIL,
        # so a hang here would stall the whole run. The child is killed when
        # the timeout expires and this test fails.
        name = type(self.create_cache()).__name__

        try:
            done = subprocess.run(
                [sys.executable, "-c", CONCURRENT_FINALIZER_INSERTS, name],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(
                f"{name} concurrent inserts with finalizers never returned"
            )

        assert done.stdout.strip() == "finished", (
            done.stderr or f"exit code {done.returncode}"
        )

    def test_update_running_python_code(self):
        # https://github.com/awolverp/cachebox/issues/118
        #
        # update() iterated its argument while holding the cache lock, so an
        # iterable that used the same cache hung, and so did a.update(b) with
        # b.update(a) on another thread.
        name = type(self.create_cache()).__name__

        try:
            done = subprocess.run(
                [sys.executable, "-c", UPDATE_RUNNING_PYTHON_CODE, name],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(f"{name}: update() never returned")

        assert done.stdout.strip() == "ok", (
            done.stderr or f"exit code {done.returncode}"
        )

    def test_lock_waiters_with_finalizers(self):
        # Follow-up to #95: methods such as len() and clear() waited for the
        # cache lock without detaching. With the GIL, a finalizer running under
        # clear() hands the GIL to a thread blocked there; on free-threaded
        # builds the blocked thread holds up a stop-the-world.
        name = type(self.create_cache()).__name__

        try:
            done = subprocess.run(
                [sys.executable, "-c", LOCK_WAITERS_WITH_FINALIZERS, name],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(
                f"{name}: threads waiting for the cache lock never returned"
            )

        assert done.stdout.strip() == "ok", (
            done.stderr or f"exit code {done.returncode}"
        )

    def test_compare_with_arguments_swapped(self):
        # https://github.com/awolverp/cachebox/issues/118
        #
        # `a == b` locks both caches; with `b == a` running on another thread
        # the locks were taken in opposite orders and both threads hung.
        name = type(self.create_cache()).__name__

        try:
            done = subprocess.run(
                [sys.executable, "-c", COMPARE_WITH_ARGUMENTS_SWAPPED, name],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(
                f"{name}: a == b and b == a on two threads never returned"
            )

        assert done.stdout.strip() == "ok", (
            done.stderr or f"exit code {done.returncode}"
        )

    def test_none_refcount(self):
        cache = self.create_cache(1000)

        if isinstance(cache, cachebox.Cache):
            pytest.skip()

        for i in range(10_000):
            cache[i] = None

        for i in range(10_000):
            v = cache.get(i)
            assert v is None


class SweepIntervalMixin(BaseMixin):
    def _create_sweep_cache(
        self, *args, **kwds
    ) -> cachebox.TTLCache | cachebox.VTTLCache:
        return typing.cast(
            cachebox.TTLCache | cachebox.VTTLCache,
            self.create_cache(*args, **kwds),
        )

    def test_none_by_default_no_thread(self):
        cache = self._create_sweep_cache(maxsize=10)
        assert cache.sweep_interval is None
        assert cache._thread is None
        assert cache._stop_event.is_set() is False

    def test_numeric_sweep_interval_starts_thread(self):
        cache = self._create_sweep_cache(maxsize=10, sweep_interval=1)

        try:
            assert cache._thread is not None
            assert cache._thread.is_alive()
            assert cache._stop_event.is_set() is False
        finally:
            cache.stop_sweeper()

    def test_timedelta_sweep_interval_starts_thread(self):
        cache = self._create_sweep_cache(
            maxsize=10, sweep_interval=timedelta(seconds=1)
        )
        try:
            assert cache._thread is not None
            assert cache._thread.is_alive()
        finally:
            cache.stop_sweeper()

    def test_timedelta_converted_to_seconds(self):
        cache = self._create_sweep_cache(
            maxsize=10, sweep_interval=timedelta(seconds=5)
        )
        try:
            assert cache.sweep_interval == 5.0
        finally:
            cache.stop_sweeper()

    def test_sweep_interval_stored_as_float(self):
        cache = self._create_sweep_cache(maxsize=10, sweep_interval=2)
        try:
            assert cache.sweep_interval == 2.0
        finally:
            cache.stop_sweeper()

    def test_sweep_interval_below_1_raises(self):
        with pytest.raises(
            ValueError, match="sweep_interval must be at least 1 second."
        ):
            self._create_sweep_cache(maxsize=10, sweep_interval=0.5)

    def test_sweep_interval_zero_raises(self):
        with pytest.raises(ValueError):
            self._create_sweep_cache(maxsize=10, sweep_interval=0)

    def test_sweep_interval_negative_raises(self):
        with pytest.raises(ValueError):
            self._create_sweep_cache(maxsize=10, sweep_interval=-1)

    def test_sweep_interval_exactly_1_is_valid(self):
        cache = self._create_sweep_cache(maxsize=10, sweep_interval=1)
        try:
            assert cache.sweep_interval == 1.0
        finally:
            cache.stop_sweeper()

    def test_thread_is_daemon(self):
        cache = self._create_sweep_cache(maxsize=10, sweep_interval=1)
        try:
            assert cache._thread.daemon is True  # type: ignore
        finally:
            cache.stop_sweeper()

    def test_stop_sets_flag_false(self):
        cache = self._create_sweep_cache(maxsize=10, sweep_interval=1)
        assert cache._stop_event.is_set() is False
        cache.stop_sweeper()
        assert cache._stop_event.is_set() is True

    def test_stop_on_cache_without_sweeper_is_safe(self):
        cache = self._create_sweep_cache(maxsize=10)
        cache.stop_sweeper()  # should not raise
        assert cache._stop_event.is_set() is True

    def test_stop_idempotent(self):
        cache = self._create_sweep_cache(maxsize=10, sweep_interval=1)
        cache.stop_sweeper()
        cache.stop_sweeper()  # second call must not raise
        assert cache._stop_event.is_set() is True

    def test_thread_eventually_stops_after_signal(self):
        cache = self._create_sweep_cache(maxsize=10, sweep_interval=1)
        cache.stop_sweeper()
        cache._thread.join(timeout=3)  # type: ignore
        assert not cache._thread.is_alive()  # type: ignore

    def test_expire_called_periodically(self):
        """expire() should be invoked by the background thread on schedule."""
        cache = self._create_sweep_cache(maxsize=10, sweep_interval=1)
        try:
            with patch.object(
                cache, "expire", wraps=cache.expire
            ) as mock_expire:
                time.sleep(2.5)
            assert mock_expire.call_count >= 2
        finally:
            cache.stop_sweeper()

    def test_expired_items_removed_by_sweeper(self):
        """Items with elapsed TTLs should be absent after a sweep cycle."""
        cache = self._create_sweep_cache(maxsize=50, sweep_interval=1)
        try:
            if isinstance(cache, cachebox.TTLCache):
                cache.insert("b", 2)
            else:
                cache.insert("b", 2, 0.1)

            time.sleep(2)
            assert "b" not in cache
        finally:
            cache.stop_sweeper()

    def test_concurrent_writes_with_sweeper_running(self):
        """Concurrent inserts alongside the sweeper must not raise."""
        cache = self._create_sweep_cache(maxsize=100, sweep_interval=1)
        errors = []

        def writer(start):
            try:
                for i in range(start, start + 50):
                    cache[f"k{i}"] = i
                    time.sleep(0.01)
            except Exception as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=writer, args=(i * 50,)) for i in range(4)
        ]
        try:
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert errors == [], f"Unexpected errors: {errors}"
        finally:
            cache.stop_sweeper()

    def test_stop_sweeper_while_sleeping(self):
        """stop_sweeper() called mid-sleep should clear the flag without hanging."""
        cache = self._create_sweep_cache(
            maxsize=10, sweep_interval=30
        )  # long interval
        thread = cache._thread
        cache.stop_sweeper()
        assert cache._stop_event.is_set() is True
        assert thread is not None

    def test_del_stops_sweeper(self):
        cache = self._create_sweep_cache(maxsize=10, sweep_interval=1)
        assert cache._stop_event.is_set() is False
        cache.__del__()
        assert cache._stop_event.is_set() is True

    def test_del_without_sweeper_is_safe(self):
        cache = self._create_sweep_cache(maxsize=10)
        cache.__del__()  # must not raise


class FuzzyMixin(BaseMixin):
    @given(key=hashable_keys, value=any_value)
    def test_fuzzy_insert_then_get_returns_same_value(self, key, value):
        c = self.create_cache(maxsize=0)
        c.insert(key, value)
        assert c.get(key) == value

    @given(key=hashable_keys, value=any_value)
    def test_fuzzy_insert_new_key_returns_none(self, key, value):
        c = self.create_cache(maxsize=0)
        result = c.insert(key, value)
        assert result is None

    @given(key=hashable_keys, v1=any_value, v2=any_value)
    def test_fuzzy_insert_existing_key_returns_old_value(self, key, v1, v2):
        c = self.create_cache(maxsize=0)
        c.insert(key, v1)
        old = c.insert(key, v2)
        assert old == v1

    @given(pairs=st.lists(st.tuples(hashable_keys, any_value), max_size=20))
    def test_fuzzy_len_never_exceeds_unique_keys(self, pairs):
        c = self.create_cache(maxsize=0)
        expected = {}
        for k, v in pairs:
            c.insert(k, v)
            expected[k] = v
        assert len(c) == len(expected)

    @given(key=hashable_keys, value=any_value)
    def test_fuzzy_len_increases_by_one_on_new_key(self, key, value):
        c = self.create_cache(maxsize=0)
        before = len(c)
        c.insert(key, value)
        assert len(c) == before + 1

    @given(key=hashable_keys, v1=any_value, v2=any_value)
    def test_fuzzy_len_unchanged_on_overwrite(self, key, v1, v2):
        c = self.create_cache(maxsize=0)
        c.insert(key, v1)
        before = len(c)
        c.insert(key, v2)
        assert len(c) == before

    @given(key=hashable_keys, value=any_value)
    def test_fuzzy_contains_true_after_insert(self, key, value):
        c = self.create_cache(maxsize=0)
        c.insert(key, value)
        assert key in c
        assert c.contains(key)

    @given(key=hashable_keys, value=any_value)
    def test_fuzzy_contains_false_after_delete(self, key, value):
        c = self.create_cache(maxsize=0)
        c.insert(key, value)
        del c[key]
        assert key not in c

    @given(key=hashable_keys, value=any_value)
    def test_fuzzy_pop_returns_inserted_value(self, key, value):
        c = self.create_cache(maxsize=0)
        c.insert(key, value)
        assert c.pop(key) == value

    @given(key=hashable_keys, value=any_value)
    def test_fuzzy_pop_removes_key(self, key, value):
        c = self.create_cache(maxsize=0)
        c.insert(key, value)
        c.pop(key)
        assert key not in c

    @given(
        maxsize=st.integers(min_value=1, max_value=50),
        pairs=st.lists(st.tuples(hashable_keys, any_value), max_size=50),
    )
    def test_fuzzy_current_size_plus_remaining_equals_maxsize(
        self, maxsize, pairs
    ):
        c = self.create_cache(maxsize=maxsize)
        for k, v in pairs:
            if c.is_full():
                break
            c.insert(k, v)
        assert c.current_size() + c.remaining_size() == maxsize

    @given(pairs=st.lists(st.tuples(hashable_keys, any_value), max_size=20))
    def test_fuzzy_clear_always_leaves_cache_empty(self, pairs):
        c = self.create_cache(maxsize=0)
        for k, v in pairs:
            c.insert(k, v)
        c.clear()
        assert len(c) == 0
        assert c.is_empty()

    @given(pairs=st.lists(st.tuples(hashable_keys, any_value), max_size=20))
    def test_fuzzy_keys_values_items_are_consistent(self, pairs):
        c = self.create_cache(maxsize=0)
        truth = {}
        for k, v in pairs:
            c.insert(k, v)
            truth[k] = v

        cache_items = dict(c.items())
        assert cache_items == truth
        assert set(c.keys()) == set(truth.keys())
        assert sorted(str(v) for v in c.values()) == sorted(
            str(v) for v in truth.values()
        )

    @given(key=hashable_keys, existing=any_value, default=any_value)
    def test_fuzzy_setdefault_never_overwrites_existing(
        self, key, existing, default
    ):
        c = self.create_cache(maxsize=0)
        c.insert(key, existing)
        c.setdefault(key, default)
        assert c.get(key) == existing

    @given(key=hashable_keys, default=any_value)
    def test_fuzzy_setdefault_inserts_when_missing(self, key, default):
        c = self.create_cache(maxsize=0)
        c.setdefault(key, default)
        assert c.get(key) == default

    @given(pairs=st.lists(st.tuples(hashable_keys, any_value), max_size=20))
    def test_fuzzy_copy_equals_original(self, pairs):
        c = self.create_cache(maxsize=0)
        for k, v in pairs:
            c.insert(k, v)
        assert c.copy() == c

    @given(
        key=hashable_keys,
        value=any_value,
        new_key=hashable_keys,
        new_value=any_value,
    )
    def test_fuzzy_copy_is_independent_of_original(
        self, key, value, new_key, new_value
    ):
        assume(new_key != key)
        c = self.create_cache(maxsize=0)
        c.insert(key, value)
        c2 = c.copy()
        c2.insert(new_key, new_value)
        assert not c.contains(new_key)

    @given(key=hashable_keys, value=any_value)
    def test_fuzzy_chain_methods(self, key, value):
        c = self.create_cache(maxsize=0)
        assert c.insert(key, value) is None
        assert c.setdefault(key, value) == value
        assert c.get(key) == value
        assert c[key] == value
        assert c.pop(key) == value

    @given(pairs=st.lists(st.tuples(hashable_keys, any_value), max_size=20))
    def test_fuzzy_getstate_setstate(self, pairs):
        original = self.create_cache(20, pairs)

        state = original.__getstate__()

        pickled = original.__class__.__new__(original.__class__)
        pickled.__setstate__(state)

        assert pickled.current_size() == original.current_size()
        assert pickled == original

    @given(pairs=st.lists(st.tuples(hashable_keys, any_value), max_size=20))
    def test_fuzzy_pickle_loads_dumps(self, pairs):
        original = self.create_cache(20, pairs)

        state = pickle.dumps(original)
        pickled = pickle.loads(state)

        assert pickled.current_size() == original.current_size()
        assert pickled == original


class BenchmarkMixin(BaseMixin):
    @pytest.fixture(autouse=True)
    def _set_benchmark_name(self, benchmark, request):
        benchmark.name = f"{type(self).__name__}.{request.node.originalname}"

    @pytest.fixture()
    def cache(self) -> cachebox.BaseCacheImpl:
        return self.create_cache(256)

    @pytest.fixture()
    def full_cache(self) -> cachebox.BaseCacheImpl:
        """A cache pre-populated to capacity."""
        c = self.create_cache(256)

        for i in range(256):
            c.insert(i, i)

        return c

    def test_bench_insert(self, benchmark, cache):
        i = 0

        def run():
            nonlocal i
            cache.insert(i % 256, i)
            i += 1

        benchmark.pedantic(run, iterations=1000, rounds=100, warmup_rounds=2)

    def test_bench_update(self, benchmark, cache):
        data = {i: i for i in range(64)}
        benchmark.pedantic(
            cache.update,
            args=(data,),
            iterations=1000,
            rounds=100,
            warmup_rounds=2,
        )

    def test_bench_get_hit(self, benchmark, full_cache):
        key = 0
        benchmark.pedantic(
            full_cache.get,
            args=(key,),
            iterations=1000,
            rounds=100,
            warmup_rounds=2,
        )

    def test_bench_get_miss(self, benchmark, cache):
        key = 9999
        benchmark.pedantic(
            cache.get,
            args=(key, None),
            iterations=1000,
            rounds=100,
            warmup_rounds=2,
        )

    def test_bench_getitem(self, benchmark, full_cache):
        key = 0
        benchmark.pedantic(
            full_cache.__getitem__,
            args=(key,),
            iterations=1000,
            rounds=100,
            warmup_rounds=2,
        )

    def test_bench_contains(self, benchmark, full_cache):
        key = 0
        benchmark.pedantic(
            full_cache.contains,
            args=(key,),
            iterations=1000,
            rounds=100,
            warmup_rounds=2,
        )

    def test_bench_pop(self, benchmark):
        """Each round gets a fresh cache so pop always finds the key."""
        key = 0
        val = 0

        def setup():
            c = self.create_cache(256)
            c.insert(key, val)
            return (c,), {}

        benchmark.pedantic(
            lambda c: c.pop(key, None),
            setup=setup,
            iterations=1,
            rounds=1000,
            warmup_rounds=5,
        )

    def test_bench_popitem(self, benchmark):
        """Each round gets a fresh full cache."""
        if isinstance(self.create_cache(0), cachebox.Cache):
            pytest.skip("cachebox.Cache not supported this")

        def setup():
            c = self.create_cache(1000)
            for i in range(1000):
                c.insert(i, i)

            return (c,), {}

        benchmark.pedantic(
            lambda c: c.popitem(),
            setup=setup,
            iterations=1,
            rounds=200,
            warmup_rounds=5,
        )

    def test_bench_delitem(self, benchmark):
        key = 0
        val = 0

        def setup():
            c = self.create_cache(256)
            c.insert(key, val)
            return (c,), {}

        benchmark.pedantic(
            lambda c: c.__delitem__(key),
            setup=setup,
            iterations=1,
            rounds=200,
            warmup_rounds=5,
        )
