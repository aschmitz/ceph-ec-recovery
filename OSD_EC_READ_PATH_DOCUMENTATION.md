# Ceph OSD Erasure Coded Object Read Path - Complete Documentation

This document provides comprehensive documentation of the complete path an erasure coded object read request takes through the Ceph OSD subsystem, with detailed function signatures, line numbers, and recovery logic.

## Table of Contents
1. [Request Entry Points](#request-entry-points)
2. [PG-Level Request Processing](#pg-level-request-processing)
3. [ECBackend Read Pipeline](#ecbackend-read-pipeline)
4. [Shard Discovery and Selection](#shard-discovery-and-selection)
5. [Recovery and Error Handling](#recovery-and-error-handling)
6. [Stripe Calculation and Chunk Management](#stripe-calculation-and-chunk-management)
7. [OSD Communication](#osd-communication)
8. [Object Reconstruction](#object-reconstruction)
9. [Complete Read Flow Example](#complete-read-flow-example)

---

## Request Entry Points

### OSD Message Handling
**File:** `src/osd/OSD.cc`

#### Primary Entry Points
```cpp
// Line 7415
void OSD::ms_fast_dispatch(Message *m)
// Fast path for latency-sensitive operations

// Line 7580  
void OSD::_dispatch(Message *m)
// Regular message dispatch path

// Line 9904
void OSD::enqueue_op(spg_t pg, OpRequestRef&& op, epoch_t epoch)
// Enqueues operations to specific PG
```

### Operation Scheduling
**File:** `src/osd/scheduler/OpScheduler.h`

Operations are scheduled through priority queues with QoS controls before being delivered to PGs.

---

## PG-Level Request Processing

### Primary PG Interface
**File:** `src/osd/PG.h`

```cpp
// Line 746
virtual void do_request(OpRequestRef& op, ThreadPool::TPHandle &handle) = 0;
// Pure virtual function implemented by concrete PG types
```

### PrimaryLogPG Implementation
**File:** `src/osd/PrimaryLogPG.cc`

#### Main Request Flow
```cpp
// Line 1797
void PrimaryLogPG::do_request(OpRequestRef& op, ThreadPool::TPHandle &handle)
// Main entry point for all PG requests

// Line 1979
void PrimaryLogPG::do_op(OpRequestRef& op)
// Handles CEPH_MSG_OSD_OP messages (client read/write operations)

// Line 4135  
void PrimaryLogPG::execute_ctx(OpContext *ctx)
// Main execution context handler - coordinates backend operations

// Line 8867
int PrimaryLogPG::prepare_transaction(OpContext *ctx)
// Processes individual operations within a transaction
```

### Backend Architecture
**File:** `src/osd/PrimaryLogPG.h`

```cpp
// Line 293
boost::scoped_ptr<PGBackend> pgbackend;
// Either ReplicatedBackend or ECBackend based on pool type
```

Both replicated and erasure coded pools use `PrimaryLogPG` but with different backends that handle pool-specific logic.

---

## ECBackend Read Pipeline

### Main Read Entry Points
**File:** `src/osd/ECBackend.h`

```cpp
// Line 171
void objects_read_async(
  const hobject_t &hoid,
  const list<pair<boost::tuple<uint64_t, uint64_t, uint32_t>,
             pair<bufferlist*, Context*> > > &to_read,
  Context *on_complete,
  bool fast_read = false);

// Line 139  
void objects_read_and_reconstruct(
  const map<hobject_t, std::list<boost::tuple<uint64_t, uint64_t, uint32_t> > > &reads,
  bool fast_read,
  GenContextURef<map<hobject_t,pair<int, extent_map> > &&> &&func);
```

### Core Read Functions
**File:** `src/osd/ECBackend.cc`

```cpp
// Line 2413
void ECBackend::objects_read_and_reconstruct(...)
// Primary orchestration function for erasure coded reads

// Line 1739
void ECBackend::start_read_op(ReadOp &op)
// Initiates a read operation, determines which shards to read

// Line 1767
void ECBackend::do_read_op(ReadOp &op)
// Sends read requests to selected OSDs

// Line 1193
void ECBackend::handle_sub_read_reply(pg_shard_t from, ECSubReadReply &op, ...)
// Processes responses from other OSDs, handles reconstruction
```

---

## Shard Discovery and Selection

### Core Shard Discovery
**File:** `src/osd/ECBackend.cc`

#### get_all_avail_shards (Lines 1589-1652)
```cpp
void ECBackend::get_all_avail_shards(
  const hobject_t &hoid,
  const set<pg_shard_t> &error_shards,
  set<int> &have,                    // OUT: available shard indices
  map<shard_id_t, pg_shard_t> &shards, // OUT: shard_id -> OSD mapping
  bool for_recovery)
```

**Logic Flow:**
1. **Acting Shards (Lines 1596-1610)**: Checks primary acting set
   - Uses `get_parent()->get_acting_shards()` to get primary sources
   - Verifies objects aren't missing via `get_parent()->get_shard_missing(*i)`

2. **Recovery Mode (Lines 1612-1651)**: If `for_recovery=true`, expands search
   - **Backfill Shards**: OSDs with object copies not in acting set
   - **Missing Location Map**: Alternative locations from recovery tracking

#### get_min_avail_to_read_shards (Lines 1654-1691)
```cpp
int ECBackend::get_min_avail_to_read_shards(
  const hobject_t &hoid,
  const set<int> &want,              // desired shard indices
  bool for_recovery,                 // use non-acting replicas
  bool do_redundant_reads,          // read extra shards for performance
  map<pg_shard_t, vector<pair<int, int>>> *to_read) // OUT: OSD -> subchunks
```

**Algorithm:**
1. Calls `get_all_avail_shards()` to discover available shards
2. Uses `ec_impl->minimum_to_decode(want, have, &need)` to determine minimum requirements
3. **Redundant Reads (Lines 1675-1681)**: If enabled, reads from ALL available shards for lower latency
4. Returns mapping of `pg_shard_t → vector<pair<int,int>>` (OSD → subchunk ranges to read)

#### Shard Selection Strategy
```cpp
// Line 344-354 in ECBackend.cc
void ECBackend::get_want_to_read_shards(std::set<int> *want_to_read) const {
  const std::vector<int> &chunk_mapping = ec_impl->get_chunk_mapping();
  for (int i = 0; i < (int)ec_impl->get_data_chunk_count(); ++i) {
    int chunk = (int)chunk_mapping.size() > i ? chunk_mapping[i] : i;
    want_to_read->insert(chunk);
  }
}
```

Prioritizes data chunks over parity chunks for optimal performance.

---

## Recovery and Error Handling

### Failure Detection and Retry
**File:** `src/osd/ECBackend.cc`

#### get_remaining_shards (Lines 1693-1737)
```cpp
int ECBackend::get_remaining_shards(
  const hobject_t &hoid,
  const set<int> &avail,           // already attempted shards
  const set<int> &want,            // desired shards  
  const read_result_t &result,     // previous read results
  map<pg_shard_t, vector<pair<int, int>>> *to_read,
  bool for_recovery)
```

**Failure Recovery Logic:**
- Excludes shards that returned errors (`result.errors`)
- Recalculates minimum decode requirements using available shards
- Returns additional shard sources for retry attempts

#### OSD Map Change Handling (Lines 1458-1479)
```cpp
void ECBackend::check_recovery_sources(const OSDMapRef& osdmap)
```

**Process:**
1. Monitors OSD map updates for down OSDs
2. Cancels reads from failed OSDs using `get_parent()->cancel_pull(*i)`
3. Triggers automatic retry via `filter_read_op()`

#### Mid-Flight Error Handling (Lines 1380-1456)
```cpp
void ECBackend::filter_read_op(const OSDMapRef& osdmap, ReadOp &op)
```

Handles OSD failures during active read operations by:
- Canceling reads from down OSDs
- Maintaining read operation state consistency
- Scheduling retries with remaining OSDs

### Read Response Error Processing
**File:** `src/osd/ECBackend.cc` (Lines 1193-1339)

```cpp
void ECBackend::handle_sub_read_reply(pg_shard_t from, ECSubReadReply &op, ...)
```

**Error Handling Flow:**
1. **Per-Shard Error Tracking (Lines 1247-1255)**: Records errors in `rop.complete[hoid].errors`
2. **Minimum Decode Verification (Line 1284)**: Uses `ec_impl->minimum_to_decode()` to check if enough shards remain
3. **Automatic Retry (Lines 1291-1296)**: Calls `send_all_remaining_reads()` if insufficient good shards
4. **Error Tolerance (Lines 1309-1321)**: Proceeds if minimum decode threshold is met despite some failures

---

## Stripe Calculation and Chunk Management

### Stripe Information Class
**File:** `src/osd/ECUtil.h` (Lines 27-80)

```cpp
class stripe_info_t {
  const uint64_t stripe_width;     // Total stripe size across all shards
  const uint64_t chunk_size;       // Size per individual shard
  
  // Key alignment functions
  uint64_t logical_to_prev_chunk_offset(uint64_t offset) const;
  uint64_t logical_to_next_chunk_offset(uint64_t offset) const;
  std::pair<uint64_t, uint64_t> aligned_offset_len_to_chunk(
    std::pair<uint64_t, uint64_t> in) const;
  std::pair<uint64_t, uint64_t> offset_len_to_stripe_bounds(
    std::pair<uint64_t, uint64_t> in) const;
}
```

### Alignment Processing
**File:** `src/osd/ECBackend.cc` (Lines 1795-1804)

```cpp
// Convert logical I/O request to chunk-aligned boundaries
pair<uint64_t, uint64_t> chunk_off_len =
  sinfo.aligned_offset_len_to_chunk(make_pair(j->get<0>(), j->get<1>()));
```

All read requests are converted to stripe-aligned boundaries before being sent to OSDs to ensure proper reconstruction.

---

## OSD Communication

### Message Types
**File:** `src/osd/ECMsgTypes.h`

```cpp
class MOSDECSubOpRead : public MessageSubOp {
  // Request message sent to other OSDs for shard data
  hobject_t hoid;
  map<int, vector<pair<int, int>>> to_read;  // shard_id -> chunk ranges
};

class MOSDECSubOpReadReply : public MessageSubOp {
  // Response message containing shard data or error
  map<int, bufferlist> buffers;              // shard_id -> data
  map<int, int> errors;                      // shard_id -> error code
};
```

### Message Handling
**File:** `src/osd/ECBackend.cc`

```cpp
// Line 1045
void ECBackend::handle_sub_read(
  pg_shard_t from,
  const ECSubRead &op,
  ECSubReadReply *reply,
  const ZTracer::Trace &trace)
// Processes incoming read requests from primary OSD
```

---

## Object Reconstruction

### Reconstruction Algorithm
**File:** `src/osd/ECUtil.cc` (Lines 12-47)

```cpp
int ECUtil::decode(
  const stripe_info_t &sinfo,
  ErasureCodeInterfaceRef &ec_impl,
  map<int, bufferlist> &to_decode,    // shard_id -> shard data
  bufferlist *out)                    // reconstructed output
```

**Process:**
1. Iterates through each stripe of the object
2. Collects available chunks for each stripe position
3. Uses `ec_impl->decode_concat()` to reconstruct missing data
4. Assembles final object from reconstructed stripes

### Erasure Code Plugin Interface
**File:** `src/erasure-code/ErasureCodeInterface.h`

```cpp
virtual int minimum_to_decode(
  const std::set<int> &want_to_read,
  const std::set<int> &available,
  std::map<int, std::vector<std::pair<int, int>>> *minimum) = 0;

virtual int decode_concat(
  const std::map<int, bufferlist> &chunks,
  bufferlist *decoded) = 0;
```

Different erasure code algorithms (Reed-Solomon, LRC, etc.) implement these interfaces.

---

## Complete Read Flow Example

### Full Function Call Chain

1. **Client Request Entry**
   ```
   OSD::ms_fast_dispatch(Message *m)
   → OSD::enqueue_op(spg_t pg, OpRequestRef&& op, epoch_t epoch)
   ```

2. **PG Processing**
   ```
   PrimaryLogPG::do_request(OpRequestRef& op, ThreadPool::TPHandle &handle)
   → PrimaryLogPG::do_op(OpRequestRef& op)
   → PrimaryLogPG::execute_ctx(OpContext *ctx)
   → PrimaryLogPG::prepare_transaction(OpContext *ctx)
   ```

3. **Backend Dispatch to ECBackend**
   ```
   ECBackend::objects_read_async(...)
   → ECBackend::objects_read_and_reconstruct(...)
   ```

4. **Shard Selection**
   ```
   ECBackend::get_want_to_read_shards(std::set<int> *want_to_read)
   → ECBackend::get_min_avail_to_read_shards(...)
   → ECBackend::get_all_avail_shards(...)
   ```

5. **Read Operation Execution**
   ```
   ECBackend::start_read_op(ReadOp &op)
   → ECBackend::do_read_op(ReadOp &op)
   [Messages sent to other OSDs]
   ```

6. **Response Processing and Recovery**
   ```
   ECBackend::handle_sub_read_reply(...)
   → [If insufficient shards] ECBackend::send_all_remaining_reads(...)
   → [If sufficient shards] ECBackend::complete_read_op(...)
   ```

7. **Reconstruction and Client Response**
   ```
   CallClientContexts::finish()
   → ECUtil::decode(...)
   → [Client callback with reconstructed data]
   ```

### Key Data Structures

```cpp
struct ReadOp {
  ceph_tid_t tid;                                    // Transaction ID
  map<hobject_t, read_request_t> to_read;           // Objects to read
  map<hobject_t, read_result_t> complete;           // Completed reads
  map<hobject_t, set<int>> want_to_read;            // Desired shards per object
  map<hobject_t, set<pg_shard_t>> obj_to_source;    // Object → OSD mapping
  map<pg_shard_t, set<hobject_t>> source_to_obj;    // OSD → Objects mapping
  set<pg_shard_t> in_progress;                      // OSDs with pending reads
};

struct read_result_t {
  map<int, bufferlist> returned;                    // shard_id → data
  map<int, int> errors;                            // shard_id → error_code
  bool attrs_read;
  map<string, bufferlist> attrs;
};
```

---

## Summary

The Ceph OSD erasure coded read path is a sophisticated system that:

1. **Automatically discovers available shards** across the cluster using CRUSH map and recovery state
2. **Optimally selects minimum required shards** based on erasure code requirements  
3. **Handles failures gracefully** with automatic retry from alternative sources
4. **Performs efficient reconstruction** using pluggable erasure code algorithms
5. **Maintains consistency** across OSD map changes and failures

This architecture provides robust, self-healing erasure coded storage with transparent failure handling and optimal performance characteristics.