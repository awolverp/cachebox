use crate::hashbrown;
use crate::internal::alias;
use crate::internal::lazyheap;
use crate::internal::lazyheap::HeapNode;
use crate::internal::pickle::Builder;
use crate::internal::utils;
use crate::policies::traits;
use crate::policies::traits::HandleExt;
use crate::policies::traits::PolicyExt;
use crate::policies::traits::SharedExt;

pub use crate::policies::common::Shared;

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, PartialOrd, Ord)]
#[repr(transparent)]
pub struct Frequency(u64);

impl Frequency {
    #[inline(always)]
    fn increment(&mut self) {
        self.0 = self.0.saturating_add(1)
    }
}

/// Same as [`Handle`](struct@super::common::Handle), but with a frequency counter.
pub struct FrequencyHandle {
    key: utils::PrecomputedHashObject,
    value: alias::PyObject,
    size: usize,
    frequency: Frequency,
    slot: lazyheap::HeapSlot<u64>,
}

impl lazyheap::HeapNode for FrequencyHandle {
    type Key = u64;

    #[inline(always)]
    fn heap_key(&self) -> u64 {
        self.frequency.0
    }

    #[inline(always)]
    fn heap_slot(&self) -> &lazyheap::HeapSlot<u64> {
        &self.slot
    }

    #[inline(always)]
    fn heap_slot_mut(&mut self) -> &mut lazyheap::HeapSlot<u64> {
        &mut self.slot
    }
}

impl FrequencyHandle {
    /// Creates a new [`FrequencyHandle`] with an initial frequency (always is zero, except
    /// in loading pickle states).
    #[inline]
    pub fn new(
        py: pyo3::Python<'_>,
        getsizeof: &utils::GetsizeofFunction,
        key: alias::PyObject,
        value: alias::PyObject,
        frequency: u128,
    ) -> pyo3::PyResult<Self> {
        Self::with_precomputed_hash_key(
            py,
            getsizeof,
            utils::PrecomputedHashObject::new(py, key)?,
            value,
            frequency,
        )
    }

    /// Creates a new [`FrequencyHandle`] from an already-hashed key,
    /// with an initial frequency (always is zero, except in loading pickle states).
    #[inline]
    pub fn with_precomputed_hash_key(
        py: pyo3::Python<'_>,
        getsizeof: &utils::GetsizeofFunction,
        key: utils::PrecomputedHashObject,
        value: alias::PyObject,
        frequency: u128,
    ) -> pyo3::PyResult<Self> {
        let size = getsizeof.call(py, key.as_ref(), &value)?;
        Ok(Self {
            key,
            value,
            size,
            frequency: Frequency(u64::try_from(frequency).unwrap_or(u64::MAX)),
            slot: Default::default(),
        })
    }

    /// Returns the frequency.
    #[inline]
    pub fn frequency(&self) -> u128 {
        self.frequency.0 as u128
    }

    /// Consumes `self` and returns the [`utils::PrecomputedHashObject`].
    #[inline]
    pub fn into_key(self) -> utils::PrecomputedHashObject {
        self.key
    }

    /// Returns a reference to the value.
    #[inline]
    pub fn value(&self) -> &alias::PyObject {
        &self.value
    }

    /// Consumes `self` and returns the value of the pair.
    #[inline]
    pub fn into_value(self) -> alias::PyObject {
        self.value
    }

    /// Consumes `self` and returns the pair.
    #[inline]
    pub fn into_pair(self) -> (utils::PrecomputedHashObject, alias::PyObject) {
        (self.key, self.value)
    }

    /// Makes a clone of self.
    ///
    /// This creates another pointer to the same object, increasing its reference count.
    #[inline]
    pub fn clone_ref(&self, py: pyo3::Python<'_>) -> Self {
        Self {
            key: self.key.clone_ref(py),
            value: self.value.clone_ref(py),
            size: self.size,
            frequency: self.frequency,
            slot: Default::default(),
        }
    }
}

impl HandleExt for FrequencyHandle {
    type Key = utils::PrecomputedHashObject;

    #[inline(always)]
    fn key(&self) -> &utils::PrecomputedHashObject {
        &self.key
    }

    #[inline(always)]
    fn size(&self) -> usize {
        self.size
    }
}

/// A view into an occupied entry in [`LFUPolicy`].
pub struct Occupied<'a> {
    /// The parent storage that owns the hash table.
    policy: &'a mut LFUPolicy,
    /// The shared configuration
    shared: &'a Shared,
    /// Raw bucket pointing to the occupied index.
    bucket: hashbrown::raw::Bucket<lazyheap::Cursor<FrequencyHandle>>,
}

impl traits::OccupiedExt for Occupied<'_> {
    type Handle = FrequencyHandle;
    type Shared = Shared;

    fn replace(self, new: Self::Handle) -> Self::Handle {
        // The replace operation does not modify memory range here in the normal case,
        // but when the GIL is disabled, concurrent modification can cause a segfault.
        // Therefore, in free-threaded versions we have to change the generation version
        // before manipulating memory.
        #[cfg(Py_GIL_DISABLED)]
        self.shared.generation_version().increment();

        unsafe {
            let cursor = self.bucket.as_mut();

            self.policy.currsize = self
                .policy
                .currsize
                .saturating_sub(cursor.element().size())
                .saturating_add(new.size());

            let mut new = new;
            *new.heap_slot_mut() = *cursor.element().heap_slot();
            let old = std::mem::replace(cursor.element_mut(), new);

            cursor.element_mut().frequency.increment();

            // The key may move either way; re-position lazily (no layout change now).
            self.policy.heap.mark_changed(*cursor);

            old
        }
    }

    #[inline]
    fn remove(self) -> Self::Handle {
        self.shared.generation_version().increment();

        let (cursor, _) = unsafe { self.policy.table.remove(self.bucket) };
        let item = self.policy.heap.remove(cursor);

        self.policy.currsize = self.policy.currsize.saturating_sub(item.size());
        item
    }
}

/// A view into a vacant slot in [`LFUPolicy`].
pub struct Vacant<'a> {
    /// The parent policy that owns the hash table.
    policy: &'a mut LFUPolicy,
    /// The shared configuration
    shared: &'a Shared,
}

impl traits::VacantExt for Vacant<'_> {
    type Handle = FrequencyHandle;
    type Shared = Shared;

    #[inline]
    fn would_exceed(&self, extra_size: usize) -> bool {
        self.policy.currsize.saturating_add(extra_size) > self.shared.maxsize()
    }

    #[inline]
    fn evict(&mut self) -> pyo3::PyResult<Self::Handle> {
        self.policy.evict(self.shared)
    }

    fn insert(self, handle: Self::Handle) {
        self.shared.generation_version().increment();

        self.policy.currsize = self.policy.currsize.saturating_add(handle.size());

        let hash = handle.key().hash();
        let cursor = self.policy.heap.push(handle);

        self.policy
            .table
            .insert(hash, cursor, |x| unsafe { x.element().key().hash() });
    }
}

pub struct LFUPolicy {
    /// Maps each key to its node pointer into [`LFUPolicy::entries`], enabling O(1) lookups.
    table: hashbrown::raw::RawTable<lazyheap::Cursor<FrequencyHandle>>,

    /// A lazy binary heap.
    heap: lazyheap::LazyHeap<FrequencyHandle>,

    /// Running total of all stored handles' sizes, maintained incrementally.
    currsize: usize,
}

impl LFUPolicy {
    /// Creates a new [`LFUPolicy`].
    ///
    /// The underlying hash map is pre-allocated to hold at least `capacity` entries
    /// without reallocation.
    pub fn new(capacity: usize) -> Self {
        Self {
            table: hashbrown::raw::RawTable::with_capacity(capacity),
            heap: lazyheap::LazyHeap::new(),
            currsize: 0,
        }
    }

    #[inline]
    pub fn table(&self) -> &hashbrown::raw::RawTable<lazyheap::Cursor<FrequencyHandle>> {
        &self.table
    }

    #[inline]
    pub fn heap(&self) -> &lazyheap::LazyHeap<FrequencyHandle> {
        &self.heap
    }

    /// Returns a raw iterator over the heap in sorted order.
    ///
    /// # Safety
    ///
    /// The caller must not mutate or drop the policy while the returned
    /// `RawIter` (or any `Cursor` obtained from it) is in use.
    #[inline]
    pub unsafe fn iter(
        &mut self,
        gv: &utils::GenerationVersion,
    ) -> lazyheap::RawIter<FrequencyHandle> {
        // We don't want to intrupt other iterators with no reason
        // so need to manually call sort_by to only intrupt them on changes.
        if self.heap.sort_by() {
            gv.increment();
        }

        // SAFETY: the caller upholds the same contract for the heap.
        unsafe { self.heap.iter() }
    }

    #[inline]
    pub fn least_frequently_used(
        &mut self,
        py: pyo3::Python,
        n: usize,
        gv: &utils::GenerationVersion,
    ) -> Option<utils::PrecomputedHashObject> {
        if self.heap.sort_by() {
            gv.increment();
        }

        self.heap
            .get(n)
            .map(|cursor| unsafe { cursor.element().key().clone_ref(py) })
    }

    #[inline]
    pub fn peek(
        &self,
        py: pyo3::Python,
        key: &utils::PrecomputedHashObject,
    ) -> pyo3::PyResult<Option<&FrequencyHandle>> {
        unsafe {
            let bucket = self
                .table
                .find(key.hash(), |cursor| key.py_eq(py, &cursor.element().key))?;

            Ok(bucket.map(|x| x.as_ref().element()))
        }
    }
}

impl PolicyExt for LFUPolicy {
    type Shared = Shared;
    type Handle = FrequencyHandle;

    type Occupied<'a>
        = Occupied<'a>
    where
        Self: 'a;

    type Vacant<'a>
        = Vacant<'a>
    where
        Self: 'a;

    const PICKLE_SIZE: usize = 1;

    #[inline]
    fn current_size(&self) -> usize {
        self.currsize
    }

    #[inline]
    fn get(
        &mut self,
        py: pyo3::Python,
        key: &<Self::Handle as HandleExt>::Key,
        _shared: &Self::Shared,
    ) -> pyo3::PyResult<Option<&Self::Handle>> {
        let cursor = self
            .table
            .get_mut(key.hash(), |x| unsafe { key.py_eq(py, &x.element().key) })?;

        match cursor {
            Some(cursor) => unsafe {
                // Lazy priority increase: O(1), no buffer movement. The heap repairs
                // its root on the next eviction; ordered iteration re-sorts.
                cursor.element_mut().frequency.increment();
                self.heap.mark_unsorted();

                Ok(Some(cursor.element()))
            },
            None => Ok(None),
        }
    }

    fn entry<'a>(
        &'a mut self,
        py: pyo3::Python,
        key: &<Self::Handle as HandleExt>::Key,
        shared: &'a Self::Shared,
    ) -> pyo3::PyResult<traits::PolicyEntry<Self::Occupied<'a>, Self::Vacant<'a>>> {
        let eq = |cursor: &lazyheap::Cursor<Self::Handle>| unsafe {
            key.py_eq(py, cursor.element().key())
        };

        match self.table.find(key.hash(), eq)? {
            Some(bucket) => {
                let result = Occupied {
                    policy: self,
                    shared,
                    bucket,
                };
                Ok(traits::PolicyEntry::Occupied(result))
            }
            None => {
                let result = Vacant {
                    policy: self,
                    shared,
                };
                Ok(traits::PolicyEntry::Vacant(result))
            }
        }
    }

    fn evict(&mut self, shared: &Self::Shared) -> pyo3::PyResult<Self::Handle> {
        {
            let front_cursor = self
                .heap
                .front()
                .ok_or_else(|| new_py_error!(PyKeyError, "cache is empty"))?;

            self.table
                .remove_entry(unsafe { front_cursor.element().key.hash() }, |x| {
                    Ok::<_, pyo3::PyErr>(std::ptr::eq(front_cursor.as_ptr(), x.as_ptr()))
                })?
                .expect("evict: item not found in table");
        }

        shared.generation_version().increment();

        let handle = self.heap.pop_front().unwrap();

        self.currsize = self.currsize.saturating_sub(handle.size);
        Ok(handle)
    }

    fn clear(&mut self, shared: &Self::Shared) {
        if self.heap.is_empty() {
            return;
        }

        shared.generation_version().increment();
        self.table.clear_no_drop();
        self.heap.clear();
        self.currsize = 0;
    }

    fn shrink_to_fit(&mut self, shared: &Self::Shared) {
        shared.generation_version().increment();

        self.table
            .shrink_to(0, |x| unsafe { x.element().key.hash() });

        self.heap.shrink_to_fit();
    }

    fn py_eq(
        &self,
        py: pyo3::Python,
        shared: &Self::Shared,
        other: &Self,
        other_shared: &Self::Shared,
    ) -> pyo3::PyResult<bool> {
        if shared.maxsize() != other_shared.maxsize() || self.table.len() != other.table.len() {
            return Ok(false);
        }

        let mut error = None;

        let result = unsafe {
            self.table.iter().all(|x| {
                let handle = x.as_ref().element();

                let key = handle.key();

                match other
                    .table
                    .get(key.hash(), |c| key.py_eq(py, c.element().key()))
                {
                    Err(e) => {
                        error = Some(e);
                        false
                    }
                    Ok(None) => false,
                    Ok(Some(cursor)) => {
                        match utils::pyobject_equal(
                            py,
                            handle.value.as_ptr(),
                            cursor.element().value.as_ptr(),
                        ) {
                            Ok(eq) => eq,
                            Err(e) => {
                                error = Some(e);
                                false
                            }
                        }
                    }
                }
            })
        };

        error.map_or(Ok(result), Err)
    }

    fn clone_ref(&mut self, py: pyo3::Python) -> Self {
        let mut table = hashbrown::raw::RawTable::with_capacity(self.table.len());
        let mut heap = lazyheap::LazyHeap::new();

        unsafe {
            for cursor in self.heap.iter() {
                let cloned_handle = cursor.element().clone_ref(py);
                let new_cursor = heap.push(cloned_handle);
                table.insert_no_grow(new_cursor.element().key().hash(), new_cursor);
            }
        }

        Self {
            table,
            heap,
            currsize: self.currsize,
        }
    }

    fn build_pickle(
        &self,
        tuple: &mut crate::internal::pickle::TupleBuilder<
            '_,
            crate::internal::pickle::PickleBuilder,
        >,
    ) -> pyo3::PyResult<()> {
        let mut list = tuple.begin_list()?;

        for cursor in unsafe { self.table.iter() } {
            let handle = unsafe { cursor.as_ref().element() };

            let mut tuple = list.begin_tuple(3)?;
            tuple.push(handle.key.as_ref())?;
            tuple.push(handle.value())?;
            tuple.push(handle.frequency.0 as u128)?;
            tuple.end()?;
        }

        list.end()
    }

    fn from_pickle(
        maxsize: usize,
        getsizeof: Option<alias::PyObject>,
        _global_ttl: Option<std::time::Duration>,
        built: pyo3::Bound<'_, pyo3::types::PyTuple>,
    ) -> pyo3::PyResult<(Self::Shared, Self)> {
        use pyo3::types::PyAnyMethods;
        use pyo3::types::PyListMethods;
        use pyo3::types::PyTupleMethods;

        let list = built.get_item(0)?.cast_into::<pyo3::types::PyList>()?;
        let list_length = list.len();

        if list_length > maxsize {
            return Err(new_py_error!(
                PyValueError,
                "list size is incompatible with maxsize"
            ));
        }

        let shared = Shared::new(maxsize, getsizeof);
        let mut slf = Self::new(list.len());

        for bound in list.iter() {
            let (key, value, frequency) =
                bound.extract::<(alias::PyObject, alias::PyObject, u128)>()?;

            let handle =
                FrequencyHandle::new(bound.py(), shared.getsizeof(), key, value, frequency)?;

            slf.currsize = slf.currsize.saturating_add(handle.size());

            let hash = handle.key().hash();
            let cursor = slf.heap.push(handle);
            unsafe {
                slf.table.insert_no_grow(hash, cursor);
            }
        }

        slf.heap.sort_by();
        Ok((shared, slf))
    }
}
