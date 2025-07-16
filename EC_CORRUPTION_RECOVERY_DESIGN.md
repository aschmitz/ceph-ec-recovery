# Erasure Coded Object Corruption Recovery - Design Document

## Project Overview

This document outlines a comprehensive approach to recover from incorrectly calculated erasure coded (EC) shards in Ceph. The issue manifests as read failures when checksums don't match after assembling shards, despite individual shards being stored correctly and passing scrub checks.

## Problem Statement

- EC shards were calculated incorrectly at some point and stored on OSDs
- Each shard was *stored* correctly (so scrub passes)
- Occasionally results in read failures when checksum doesn't match after assembly
- Need to identify correct data and migrate to new pool with different EC parameters

## Solution Architecture

### Three-Phase Approach

1. **Phase 1**: Enhanced Object Validation (OSD modifications)
2. **Phase 2**: Specialized Recovery Client (librados-based tool)
3. **Phase 3**: Data Migration and Pool Transition

---

## Phase 1: Enhanced Object Validation

### Objective
Modify ECBackend to support reading all available shards and attempting multiple reconstruction combinations to identify correct data.

### Implementation Location
**Primary Files to Modify:**
- `src/osd/ECBackend.cc`
- `src/osd/ECBackend.h`
- `src/osd/ECUtil.cc`
- `src/osd/ECUtil.h`

### Detailed Implementation Plan

#### 1.1 Enhanced Shard Reading Function

**File:** `src/osd/ECBackend.cc`

**New Function:**
```cpp
// Add after line 2505
int ECBackend::read_all_available_shards_for_validation(
  const hobject_t &hoid,
  map<int, bufferlist> &all_shards,
  map<int, int> &shard_errors)
{
  // 1. Get all available shards (including non-acting)
  set<int> all_available;
  map<shard_id_t, pg_shard_t> shard_map;
  get_all_avail_shards(hoid, set<pg_shard_t>(), all_available, shard_map, true);
  
  // 2. Force read from ALL available shards
  map<pg_shard_t, vector<pair<int, int>>> to_read;
  for (auto& shard_id : all_available) {
    auto pg_shard = shard_map[shard_id_t(shard_id)];
    // Read entire shard
    to_read[pg_shard].push_back({0, -1}); // -1 = read entire shard
  }
  
  // 3. Execute reads synchronously
  // Implementation details follow existing read patterns
  return perform_sync_reads(to_read, all_shards, shard_errors);
}
```

#### 1.2 Multi-Combination Reconstruction

**File:** `src/osd/ECUtil.cc`

**New Function:**
```cpp
// Add to ECUtil namespace
struct ReconstructionResult {
  bufferlist data;
  set<int> shards_used;
  bool success;
  string validation_info;
};

int ECUtil::validate_with_all_combinations(
  const stripe_info_t &sinfo,
  ErasureCodeInterfaceRef &ec_impl,
  const map<int, bufferlist> &all_shards,
  vector<ReconstructionResult> &results)
{
  int k = ec_impl->get_data_chunk_count();
  int n = ec_impl->get_chunk_count();
  
  // Generate all possible k-combinations from available shards
  vector<set<int>> combinations = generate_k_combinations(all_shards, k);
  
  for (const auto& combo : combinations) {
    ReconstructionResult result;
    result.shards_used = combo;
    
    // Attempt reconstruction with this combination
    map<int, bufferlist> subset;
    for (int shard : combo) {
      subset[shard] = all_shards.at(shard);
    }
    
    // Try decode
    result.success = (decode(sinfo, ec_impl, subset, &result.data) == 0);
    if (result.success) {
      result.validation_info = calculate_validation_metrics(result.data);
    }
    
    results.push_back(result);
  }
  
  return 0;
}
```

#### 1.3 Data Validation Logic

**File:** `src/osd/ECUtil.cc`

**New Function:**
```cpp
struct ValidationMetrics {
  uint32_t crc32;
  uint64_t content_hash;
  bool has_valid_structure;
  string structure_type;
  double entropy;
};

ValidationMetrics ECUtil::calculate_validation_metrics(const bufferlist &data) {
  ValidationMetrics metrics;
  
  // 1. Calculate checksums
  metrics.crc32 = data.crc32c(0);
  metrics.content_hash = data.to_str().hash();
  
  // 2. Entropy analysis (detect random/corrupted data)
  metrics.entropy = calculate_shannon_entropy(data);
  
  // 3. Structure validation for known formats
  metrics.structure_type = detect_content_type(data);
  metrics.has_valid_structure = validate_content_structure(data, metrics.structure_type);
  
  return metrics;
}

ReconstructionResult ECUtil::select_best_reconstruction(
  const vector<ReconstructionResult> &results) {
  
  // Scoring algorithm:
  // 1. Prefer reconstructions with valid structure
  // 2. Prefer lower entropy (less random data)
  // 3. Use majority consensus on checksums
  // 4. Prefer data chunks over parity chunks
  
  map<uint32_t, int> crc_counts;
  vector<ReconstructionResult> valid_structure;
  
  for (const auto& result : results) {
    if (!result.success) continue;
    
    ValidationMetrics metrics = calculate_validation_metrics(result.data);
    
    if (metrics.has_valid_structure) {
      valid_structure.push_back(result);
    }
    
    crc_counts[metrics.crc32]++;
  }
  
  // Return best candidate based on scoring
  return select_highest_score(results, valid_structure, crc_counts);
}
```

#### 1.4 Enhanced Read Interface

**File:** `src/osd/ECBackend.h`

**Add to ECBackend class:**
```cpp
public:
  // Enhanced validation interface
  int validate_object_with_all_shards(
    const hobject_t &hoid,
    bufferlist *validated_data,
    string *validation_report);
    
private:
  // Internal validation helpers
  int read_all_available_shards_for_validation(
    const hobject_t &hoid,
    map<int, bufferlist> &all_shards,
    map<int, int> &shard_errors);
    
  struct ValidationConfig {
    bool enable_structure_validation = true;
    bool prefer_data_chunks = true;
    double min_entropy_threshold = 6.0;
    bool require_majority_consensus = true;
  } validation_config;
```

### 1.5 Integration Point

**File:** `src/osd/ECBackend.cc`

**Modify existing function around line 2413:**
```cpp
void ECBackend::objects_read_and_reconstruct(...) {
  // Add validation mode check
  bool validation_mode = get_osdmap()->test_flag(CEPH_OSDMAP_EC_VALIDATION_MODE);
  
  if (validation_mode) {
    // Use enhanced validation path
    return objects_read_and_reconstruct_with_validation(...);
  }
  
  // Existing implementation for normal operation
  // ... existing code ...
}
```

### Configuration
Add new configuration options to `src/common/config_opts.h`:
```cpp
OPTION("osd_ec_validation_mode", OPT_BOOL, false)
OPTION("osd_ec_validation_require_consensus", OPT_BOOL, true)
OPTION("osd_ec_validation_entropy_threshold", OPT_DOUBLE, 6.0)
```

---

## Phase 2: Specialized Recovery Client

### Objective
Create a standalone tool that uses the enhanced OSD validation capabilities to identify and recover corrupted objects.

### Implementation Plan

#### 2.1 Tool Architecture

**New File:** `src/tools/ec_recovery_tool.cc`

```cpp
class ECRecoveryTool {
private:
  librados::Rados cluster;
  librados::IoCtx ioctx;
  string pool_name;
  string target_osd_address;
  
  struct RecoveryStats {
    uint64_t objects_checked = 0;
    uint64_t objects_corrupted = 0;
    uint64_t objects_recovered = 0;
    uint64_t objects_failed = 0;
    map<string, uint64_t> error_counts;
  };
  
public:
  int initialize(const string &pool, const string &osd_addr);
  int scan_and_recover_pool();
  int recover_single_object(const string &object_name);
  int validate_object(const string &object_name, bufferlist *data);
  
private:
  int connect_to_validation_osd();
  int perform_enhanced_read(const string &object_name, bufferlist *data);
  int write_to_new_pool(const string &object_name, const bufferlist &data);
  void generate_recovery_report();
};
```

#### 2.2 Enhanced RADOS Client

**File:** `src/tools/ec_recovery_tool.cc`

```cpp
int ECRecoveryTool::perform_enhanced_read(const string &object_name, bufferlist *data) {
  // 1. Force connection to specific OSD with validation capability
  librados::ObjectReadOperation op;
  
  // 2. Set special read flags to trigger validation mode
  op.set_flags(LIBRADOS_OP_FLAG_EC_VALIDATE_ALL_SHARDS);
  
  // 3. Perform read with extended timeout
  int ret = ioctx.operate(object_name, &op, data);
  
  if (ret < 0) {
    // 4. Log detailed error information
    dout(1) << "Enhanced read failed for " << object_name 
            << " error: " << cpp_strerror(ret) << dendl;
    return ret;
  }
  
  // 5. Verify data integrity
  return validate_recovered_data(*data);
}

int ECRecoveryTool::validate_recovered_data(const bufferlist &data) {
  // Additional client-side validation
  // 1. Check for null bytes patterns (common in corruption)
  // 2. Validate file headers for known types
  // 3. Calculate and log checksums
  // 4. Check data size consistency
  
  if (data.length() == 0) {
    return -ENODATA;
  }
  
  // Look for corruption patterns
  if (has_corruption_patterns(data)) {
    return -EILSEQ;
  }
  
  return 0;
}
```

#### 2.3 Pool Migration Logic

**File:** `src/tools/ec_recovery_tool.cc`

```cpp
class PoolMigrationManager {
private:
  string source_pool;
  string dest_pool;
  librados::IoCtx source_ioctx;
  librados::IoCtx dest_ioctx;
  
public:
  int migrate_pool_with_validation();
  int migrate_object_with_validation(const string &object_name);
  
private:
  int copy_object_metadata(const string &object_name);
  int verify_migration_success(const string &object_name);
  int handle_migration_failure(const string &object_name, int error);
};

int PoolMigrationManager::migrate_object_with_validation(const string &object_name) {
  bufferlist validated_data;
  
  // 1. Read with enhanced validation
  int ret = recovery_tool.perform_enhanced_read(object_name, &validated_data);
  if (ret < 0) {
    return handle_migration_failure(object_name, ret);
  }
  
  // 2. Write to destination pool
  ret = dest_ioctx.write_full(object_name, validated_data);
  if (ret < 0) {
    dout(1) << "Failed to write " << object_name << " to dest pool" << dendl;
    return ret;
  }
  
  // 3. Copy metadata and attributes
  ret = copy_object_metadata(object_name);
  if (ret < 0) {
    dout(1) << "Failed to copy metadata for " << object_name << dendl;
    return ret;
  }
  
  // 4. Verify migration
  return verify_migration_success(object_name);
}
```

#### 2.4 Command Line Interface

**File:** `src/tools/ec_recovery_tool.cc`

```cpp
void usage() {
  cout << "Usage: ceph-ec-recovery [options] <command>" << endl;
  cout << "Commands:" << endl;
  cout << "  scan-pool <pool>              - Scan pool for corrupted objects" << endl;
  cout << "  recover-object <pool> <obj>   - Recover specific object" << endl;
  cout << "  migrate-pool <src> <dest>     - Migrate entire pool with validation" << endl;
  cout << "  validate-object <pool> <obj>  - Validate single object" << endl;
  cout << endl;
  cout << "Options:" << endl;
  cout << "  --validation-osd <addr>       - Target specific OSD for validation" << endl;
  cout << "  --parallel <n>                - Parallel operations (default: 4)" << endl;
  cout << "  --dry-run                     - Show what would be done" << endl;
  cout << "  --report-file <file>          - Write detailed report" << endl;
}

int main(int argc, char **argv) {
  vector<const char*> args;
  argv_to_vec(argc, argv, args);
  
  global_init(NULL, args, CEPH_ENTITY_TYPE_CLIENT, CODE_ENVIRONMENT_UTILITY);
  common_init_finish(g_ceph_context);
  
  ECRecoveryTool tool;
  
  // Parse command line arguments
  string command = args[0];
  
  if (command == "scan-pool") {
    return tool.scan_and_recover_pool();
  } else if (command == "migrate-pool") {
    PoolMigrationManager migrator;
    return migrator.migrate_pool_with_validation();
  }
  // ... handle other commands
  
  return 0;
}
```

---

## Phase 3: Data Migration and Pool Transition

### Objective
Orchestrate the complete migration from corrupted pool to new clean pool.

### Implementation Plan

#### 3.1 Pre-Migration Validation

**Script:** `scripts/validate_ec_pool.sh`

```bash
#!/bin/bash
# Comprehensive pre-migration validation

POOL_NAME=$1
VALIDATION_OSD=$2

# 1. Create snapshot for rollback
ceph osd pool mksnap $POOL_NAME pre_migration_$(date +%Y%m%d_%H%M%S)

# 2. Run corruption scan
ceph-ec-recovery scan-pool $POOL_NAME --validation-osd $VALIDATION_OSD \
  --report-file corruption_scan_$(date +%Y%m%d_%H%M%S).json

# 3. Analyze scan results
python3 analyze_corruption_report.py corruption_scan_*.json

# 4. Generate migration plan
echo "Migration plan:"
echo "  Objects to recover: $(grep 'corrupted.*true' corruption_scan_*.json | wc -l)"
echo "  Estimated time: $(calculate_migration_time.py corruption_scan_*.json)"
echo "  Storage required: $(calculate_storage_requirements.py corruption_scan_*.json)"
```

#### 3.2 New Pool Creation

**Script:** `scripts/create_migration_pool.sh`

```bash
#!/bin/bash
# Create new pool with different EC parameters

SOURCE_POOL=$1
DEST_POOL="${SOURCE_POOL}_migrated"

# 1. Get source pool parameters
SOURCE_K=$(ceph osd pool get $SOURCE_POOL ec_k | awk '{print $2}')
SOURCE_M=$(ceph osd pool get $SOURCE_POOL ec_m | awk '{print $2}')

echo "Source pool parameters: k=$SOURCE_K, m=$SOURCE_M"

# 2. Create new EC profile (different parameters to avoid same corruption)
NEW_K=$((SOURCE_K + 1))  # Change parameters to avoid same issues
NEW_M=$SOURCE_M
PROFILE_NAME="${DEST_POOL}_profile"

ceph osd erasure-code-profile set $PROFILE_NAME \
  plugin=jerasure \
  k=$NEW_K \
  m=$NEW_M \
  technique=reed_sol_van

# 3. Create destination pool
ceph osd pool create $DEST_POOL erasure $PROFILE_NAME

# 4. Set pool properties
ceph osd pool set $DEST_POOL size $((NEW_K + NEW_M))
ceph osd pool set $DEST_POOL min_size $NEW_K

echo "Created destination pool: $DEST_POOL (k=$NEW_K, m=$NEW_M)"
```

#### 3.3 Migration Orchestration

**Script:** `scripts/orchestrate_migration.sh`

```bash
#!/bin/bash
# Main migration orchestration script

SOURCE_POOL=$1
DEST_POOL=$2
VALIDATION_OSD=$3

set -e

# 1. Pre-migration checks
echo "Starting pre-migration validation..."
./validate_ec_pool.sh $SOURCE_POOL $VALIDATION_OSD

# 2. Create destination pool
echo "Creating destination pool..."
./create_migration_pool.sh $SOURCE_POOL

# 3. Start migration with progress tracking
echo "Starting object migration..."
ceph-ec-recovery migrate-pool $SOURCE_POOL $DEST_POOL \
  --validation-osd $VALIDATION_OSD \
  --parallel 8 \
  --report-file migration_$(date +%Y%m%d_%H%M%S).json \
  --progress-interval 100

# 4. Post-migration validation
echo "Validating migration results..."
./validate_migration.sh $SOURCE_POOL $DEST_POOL

# 5. Update CephFS to use new pool (if applicable)
if ceph fs ls | grep -q $SOURCE_POOL; then
  echo "Updating CephFS to use new pool..."
  ./update_cephfs_pool.sh $SOURCE_POOL $DEST_POOL
fi

echo "Migration completed successfully!"
```

#### 3.4 CephFS Pool Transition

**Script:** `scripts/update_cephfs_pool.sh`

```bash
#!/bin/bash
# Update CephFS to use new pool

OLD_POOL=$1
NEW_POOL=$2

# 1. Get filesystem name
FS_NAME=$(ceph fs ls | grep $OLD_POOL | awk '{print $1}')

if [ -z "$FS_NAME" ]; then
  echo "No filesystem found using pool $OLD_POOL"
  exit 1
fi

# 2. Add new pool to filesystem
ceph fs add_data_pool $FS_NAME $NEW_POOL

# 3. Set new pool as default for new files
ceph fs set $FS_NAME default_pool $NEW_POOL

# 4. Optional: Migrate existing file layouts
echo "To migrate existing files, run:"
echo "find /mnt/cephfs -type f -exec setfattr -n ceph.file.layout.pool -v $NEW_POOL {} \;"

# 5. After migration complete, remove old pool
echo "After verifying all data is accessible, remove old pool with:"
echo "ceph fs rm_data_pool $FS_NAME $OLD_POOL"
echo "ceph osd pool delete $OLD_POOL $OLD_POOL --yes-i-really-really-mean-it"
```

### 3.5 Monitoring and Rollback

**Script:** `scripts/monitor_migration.py`

```python
#!/usr/bin/env python3
import json
import time
import subprocess
from datetime import datetime

class MigrationMonitor:
    def __init__(self, source_pool, dest_pool):
        self.source_pool = source_pool
        self.dest_pool = dest_pool
        self.start_time = datetime.now()
        
    def monitor_progress(self):
        while True:
            stats = self.get_migration_stats()
            self.print_progress(stats)
            
            if stats['completed']:
                break
                
            time.sleep(30)
    
    def get_migration_stats(self):
        # Parse migration report files
        # Return progress statistics
        pass
    
    def print_progress(self, stats):
        elapsed = datetime.now() - self.start_time
        print(f"Migration Progress: {stats['percent']:.1f}% "
              f"({stats['migrated']}/{stats['total']} objects) "
              f"Elapsed: {elapsed}")
              
    def check_rollback_needed(self):
        # Monitor error rates and determine if rollback needed
        pass

if __name__ == "__main__":
    monitor = MigrationMonitor(sys.argv[1], sys.argv[2])
    monitor.monitor_progress()
```

---

## Testing Strategy

### Unit Testing
1. **ECUtil validation functions**: Test with known good/bad data
2. **Combination generation**: Verify all k-combinations are generated correctly
3. **Content validation**: Test with various file types and corruption patterns

### Integration Testing
1. **Controlled corruption**: Create pools with known bad shards
2. **Recovery validation**: Verify tool correctly identifies and recovers data
3. **Migration testing**: Full end-to-end migration with verification

### Performance Testing
1. **Overhead measurement**: Compare normal vs validation reads
2. **Scalability testing**: Test with large pools and parallel operations
3. **Network impact**: Measure increased network traffic

---

## Operational Procedures

### Deployment Checklist

#### Phase 1 Deployment
- [ ] Build modified OSD binary with validation code
- [ ] Test on non-production cluster
- [ ] Deploy to single validation OSD
- [ ] Verify normal operations unaffected
- [ ] Enable validation mode flag

#### Phase 2 Deployment  
- [ ] Build ec-recovery-tool
- [ ] Test on sample objects
- [ ] Validate against known good data
- [ ] Test error handling paths
- [ ] Prepare migration scripts

#### Phase 3 Execution
- [ ] Create pool snapshots
- [ ] Run pre-migration validation
- [ ] Create destination pool
- [ ] Execute migration with monitoring
- [ ] Verify migration results
- [ ] Update client configurations
- [ ] Clean up old pool

### Rollback Procedures

1. **Phase 1 Rollback**: Disable validation flag, restart OSD with original binary
2. **Phase 2 Rollback**: Stop migration tool, verify no partial writes
3. **Phase 3 Rollback**: Restore from snapshots, revert client configurations

### Monitoring Points

1. **OSD Performance**: Monitor read latency and CPU usage on validation OSD
2. **Network Traffic**: Track bandwidth usage during all-shard reads
3. **Error Rates**: Monitor validation failures and false positives
4. **Migration Progress**: Track objects migrated and any failures

---

## Risk Assessment

### High Risks
1. **Data Loss**: Incorrect validation could select wrong reconstruction
2. **Performance Impact**: All-shard reads increase cluster load
3. **Operational Complexity**: Complex migration procedure

### Mitigation Strategies
1. **Extensive Testing**: Validate on non-critical data first
2. **Snapshots**: Create recovery points before operations
3. **Monitoring**: Comprehensive logging and alerting
4. **Staged Rollout**: Gradual deployment with rollback capability

### Success Criteria
1. All corrupted objects successfully identified and recovered
2. Migration completes without data loss
3. Performance impact acceptable during migration
4. CephFS clients successfully use new pool
5. Old pool can be safely removed after verification period

---

## Configuration Management

### Required Configuration Changes

#### OSD Configuration
```
[osd]
osd_ec_validation_mode = false  # Enable only on validation OSD
osd_ec_validation_require_consensus = true
osd_ec_validation_entropy_threshold = 6.0
osd_ec_validation_max_combinations = 1000
```

#### Client Configuration
```
[client]
librados_read_timeout = 300  # Increased timeout for validation reads
```

### Environment Variables
```bash
export CEPH_EC_VALIDATION_OSD="osd.123"
export CEPH_MIGRATION_PARALLEL=8
export CEPH_MIGRATION_REPORT_DIR="/var/log/ceph/migration"
```

---

## Documentation and Training

### Required Documentation
1. **Operator Guide**: Step-by-step migration procedures
2. **Troubleshooting Guide**: Common issues and solutions
3. **Monitoring Guide**: Key metrics and alerts
4. **Rollback Procedures**: Emergency recovery steps

### Training Requirements
1. **Operations Team**: Migration procedures and monitoring
2. **Engineering Team**: Code changes and debugging
3. **Support Team**: Issue escalation and troubleshooting

---

This design document provides a comprehensive roadmap for implementing the EC corruption recovery solution. Each phase can be implemented and tested independently, with clear rollback procedures at each stage.