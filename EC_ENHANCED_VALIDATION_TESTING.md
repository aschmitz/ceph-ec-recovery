# Enhanced EC Validation Testing Guide

This document provides detailed instructions for enabling, configuring, and testing the enhanced EC validation functionality implemented in ECBackend.

## Overview

The enhanced EC validation feature allows OSDs to read all available shards and test multiple reconstruction combinations to identify and recover from incorrectly calculated EC shards. This functionality is designed to handle scenarios where historical bugs in erasure code calculation resulted in corrupted shards that pass individual scrub checks but fail when assembled.

## Configuration Options

### Primary Configuration
```bash
# Enable enhanced validation mode
osd_ec_enhanced_validation = true

# Timeout for enhanced validation operations (seconds)
osd_ec_validation_timeout = 30

# Maximum number of shard combinations to test
osd_ec_validation_max_combinations = 100
```

### Configuration Methods

#### Method 1: Configuration File
Add to your `ceph.conf` file:
```ini
[osd]
osd_ec_enhanced_validation = true
osd_ec_validation_timeout = 30
osd_ec_validation_max_combinations = 100
```

#### Method 2: Runtime Configuration
```bash
# Enable for all OSDs
ceph config set osd osd_ec_enhanced_validation true
ceph config set osd osd_ec_validation_timeout 30
ceph config set osd osd_ec_validation_max_combinations 100

# Enable for specific OSD
ceph config set osd.X osd_ec_enhanced_validation true
```

#### Method 3: Tell Command (Temporary)
```bash
# Enable for specific OSD (temporary until restart)
ceph tell osd.X config set osd_ec_enhanced_validation true
```

## Debug Logging Configuration

### Enable Debug Logging

To see enhanced validation debugging information, you need to enable OSD subsystem logging:

#### Method 1: Configuration File
Add to `ceph.conf`:
```ini
[osd]
debug_osd = 10/10
debug_ms = 1/1
```

#### Method 2: Runtime Configuration
```bash
# Enable debug logging for all OSDs
ceph config set osd debug_osd 10/10

# Enable debug logging for specific OSD
ceph config set osd.X debug_osd 10/10
```

#### Method 3: Tell Command (Immediate Effect)
```bash
# Enable debug logging immediately for specific OSD
ceph tell osd.X config set debug_osd 10/10
```

### Debug Log Levels
- `debug_osd = 5/5` - Basic enhanced validation messages
- `debug_osd = 10/10` - Detailed validation process information
- `debug_osd = 15/15` - Verbose combination testing details

### Log Location
OSD logs are typically located at:
- `/var/log/ceph/ceph-osd.X.log` (where X is the OSD number)
- Or check with: `ceph config get osd.X log_file`

## Testing Procedures

### Prerequisites

1. **Cluster Setup**: Ensure you have a test cluster with EC pools
2. **Backup**: Always test on non-production data
3. **Monitoring**: Enable debug logging before testing

### Test 1: Basic Functionality Verification

#### Step 1: Create Test Pool
```bash
# Create EC profile
ceph osd erasure-code-profile set test-profile k=2 m=1 plugin=jerasure

# Create test pool
ceph osd pool create test-ec-pool 32 32 erasure test-profile

# Enable application
ceph osd pool application enable test-ec-pool rbd
```

#### Step 2: Enable Enhanced Validation
```bash
# Enable for OSDs hosting the test pool
ceph config set osd osd_ec_enhanced_validation true
ceph config set osd debug_osd 10/10
```

#### Step 3: Write Test Data
```bash
# Create test object
echo "test data for enhanced validation" | rados -p test-ec-pool put test-object -

# Verify data
rados -p test-ec-pool get test-object - | hexdump -C
```

#### Step 4: Monitor Logs
```bash
# Watch OSD logs for enhanced validation messages
tail -f /var/log/ceph/ceph-osd.*.log | grep -E "(enhanced validation|try_all_combinations)"
```

### Test 2: Force Enhanced Validation

#### Step 1: Create Multiple Objects
```bash
# Create several test objects to increase validation opportunities
for i in {1..10}; do
    echo "test data object $i with some content" | rados -p test-ec-pool put test-object-$i -
done
```

#### Step 2: Force Reads with Enhanced Validation
```bash
# Read objects multiple times to trigger validation
for i in {1..10}; do
    for j in {1..5}; do
        rados -p test-ec-pool get test-object-$i /dev/null
    done
done
```

#### Step 3: Check Validation Logs
Look for these log patterns:
```bash
grep "enhanced validation" /var/log/ceph/ceph-osd.*.log
grep "try_all_combinations_validation" /var/log/ceph/ceph-osd.*.log
grep "tested.*combinations" /var/log/ceph/ceph-osd.*.log
```

### Test 3: Simulated Corruption Testing

**WARNING**: This test involves deliberately corrupting data. Only perform on test clusters.

#### Step 1: Identify Shard Locations
```bash
# Find object shards
ceph osd map test-ec-pool test-object
```

#### Step 2: Enable Enhanced Validation with Verbose Logging
```bash
ceph config set osd debug_osd 15/15
ceph config set osd osd_ec_enhanced_validation true
ceph config set osd osd_ec_validation_max_combinations 50
```

#### Step 3: Monitor During Recovery
```bash
# Watch for enhanced validation messages during reads
tail -f /var/log/ceph/ceph-osd.*.log | grep -E "(enhanced.*validation|combination.*succeeded|fallback.*normal)"
```

## Expected Log Messages

### Successful Enhanced Validation
```
debug_osd: try_all_combinations_validation: tested 15 combinations, found 2 unique data patterns
debug_osd: try_all_combinations_validation: selected result with primary_checksum=0x12345678 verify_checksum=0x87654321 frequency=8 expected_match=0
```

### Enhanced Validation Enabled
```
debug_osd: get_min_avail_to_read_shards: enhanced validation enabled, reading all 4 available shards
```

### Validation Failure with Fallback
```
debug_osd: enhanced validation failed, falling back to normal decode
```

### Combination Testing Details (debug_osd >= 15)
```
debug_osd: combination succeeded, primary_checksum=0xaabbccdd verify_checksum=0x11223344
debug_osd: combination failed reconstruction
```

## Performance Monitoring

### Key Metrics to Monitor

1. **Read Latency**: Enhanced validation may increase read latency
2. **Network Traffic**: More shards are read when validation is enabled
3. **CPU Usage**: Combination testing uses additional CPU cycles

### Monitoring Commands
```bash
# Check OSD performance
ceph osd perf

# Monitor cluster health
ceph health detail

# Check pool statistics
ceph osd pool stats test-ec-pool
```

## Troubleshooting

### Common Issues

#### 1. Enhanced Validation Not Triggered
**Symptoms**: No validation log messages
**Solutions**:
- Verify `osd_ec_enhanced_validation = true`
- Check debug logging is enabled (`debug_osd >= 5`)
- Ensure you're reading from EC pools, not replicated pools

#### 2. High CPU Usage
**Symptoms**: OSD CPU usage increases significantly
**Solutions**:
- Reduce `osd_ec_validation_max_combinations`
- Temporarily disable validation: `osd_ec_enhanced_validation = false`
- Monitor with `top -p $(pgrep ceph-osd)`

#### 3. Increased Read Latency
**Symptoms**: Slow client reads
**Solutions**:
- Reduce `osd_ec_validation_timeout`
- Use validation only during maintenance windows
- Consider selective enablement per OSD

### Debug Commands
```bash
# Check current configuration
ceph config show osd.X | grep validation

# Verify OSD is running with new config
ceph tell osd.X config show | grep osd_ec_enhanced_validation

# Check OSD status
ceph osd status

# Monitor OSD logs in real-time
journalctl -f -u ceph-osd@X.service
```

## Production Deployment Considerations

### Recommended Approach
1. **Test Environment**: Thoroughly test in non-production environment
2. **Gradual Rollout**: Enable on single OSD first, then expand
3. **Monitoring**: Implement comprehensive monitoring before deployment
4. **Performance Baseline**: Establish baseline metrics before enabling
5. **Rollback Plan**: Prepare quick rollback procedure

### Safety Measures
```bash
# Conservative configuration for production
ceph config set osd osd_ec_enhanced_validation true
ceph config set osd osd_ec_validation_timeout 10
ceph config set osd osd_ec_validation_max_combinations 25
ceph config set osd debug_osd 5/5  # Minimal logging for production
```

### Monitoring Scripts
```bash
#!/bin/bash
# Monitor enhanced validation activity
while true; do
    echo "=== $(date) ==="
    grep -c "enhanced validation" /var/log/ceph/ceph-osd.*.log | grep -v ":0$"
    sleep 60
done
```

## Integration with Recovery Tools

This enhanced validation feature is designed to integrate with specialized recovery tools as described in the EC_CORRUPTION_RECOVERY_PROCEDURE.md. The validation logic can be triggered by:

1. **Client Tools**: Tools that perform targeted reads with validation enabled
2. **Administrative Commands**: Scripts that enable validation for specific objects
3. **Recovery Workflows**: Automated recovery processes that use validation results

## Next Steps

Once basic functionality is verified:
1. Develop specialized recovery tools that leverage this validation
2. Create automated corruption detection scripts
3. Implement data migration procedures for corrupted pools
4. Establish operational procedures for managing validation in production

## Support Information

For issues or questions:
- Check OSD logs first: `/var/log/ceph/ceph-osd.*.log`
- Verify configuration: `ceph config show osd.X`
- Review cluster health: `ceph health detail`
- Monitor performance: `ceph osd perf`