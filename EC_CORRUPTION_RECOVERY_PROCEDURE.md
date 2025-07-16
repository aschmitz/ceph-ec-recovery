# Erasure Coded Object Corruption Recovery - Procedure Guide

## Project Overview

This document outlines the procedural steps for recovering from incorrectly calculated erasure coded (EC) shards in Ceph. The issue manifests as read failures when checksums don't match after assembling shards, despite individual shards being stored correctly and passing scrub checks.

## Problem Description

### Symptoms
- EC shards were calculated incorrectly at some point and stored on OSDs
- Each shard was stored correctly in its calculated form (so scrub passes)
- Occasionally results in read failures when checksum doesn't match after assembly
- Standard repair mechanisms don't detect the issue

### Root Cause
- Historical bug in erasure code calculation
- Multiple valid shard combinations exist, but only one produces correct data
- Need to identify which combination is correct and recover the proper data

## Solution Strategy

### Three-Phase Approach
1. **Enhanced Object Validation**: Modify OSD to support reading all shards and testing combinations
2. **Specialized Recovery Tool**: Create client tool that leverages enhanced validation
3. **Data Migration**: Move validated data to new pool with different EC parameters

---

## Phase 1: Enhanced Object Validation

### Objective
Modify ECBackend to support comprehensive shard validation and recovery attempts.

### Key Modifications Required

#### OSD Backend Enhancements
1. **All-Shard Reading Capability**
   - Modify shard selection logic to read all available shards instead of minimum required
   - Include non-acting shards and recovery sources in read operations
   - Handle increased network traffic and storage I/O

2. **Multi-Combination Reconstruction**
   - Generate all possible k-combinations from available shards
   - Attempt reconstruction with each valid combination
   - Collect results from all successful reconstructions

3. **Data Validation Logic**
   - Implement content-based validation methods
   - Calculate multiple validation metrics (checksums, entropy, structure)
   - Develop scoring algorithm to select best reconstruction

4. **Enhanced Error Handling**
   - Track which shard combinations fail vs succeed
   - Provide detailed reporting on validation attempts
   - Maintain fallback to standard behavior for normal operations

### Validation Methods

#### Content Analysis
- **Checksum Validation**: Compare CRC32, SHA, and other hash values
- **Entropy Analysis**: Detect corrupted data through randomness measurement
- **Structure Validation**: Verify file format headers and internal consistency
- **Majority Consensus**: Use agreement across multiple valid reconstructions

#### Scoring Algorithm
- Prioritize reconstructions with valid internal structure
- Prefer lower entropy (less random data patterns)
- Weight data chunks higher than parity chunks in selection
- Use consensus across multiple validation metrics

### Configuration Options
- Enable/disable validation mode per OSD
- Configure validation thresholds and parameters
- Set timeouts for extended read operations
- Control which validation methods to apply

### Integration Points
- Hook into existing ECBackend read pipeline
- Preserve normal operation mode for production use
- Add monitoring and logging for validation attempts
- Provide administrative controls for validation behavior

---

## Phase 2: Specialized Recovery Tool

### Objective
Create standalone tool that uses enhanced OSD validation to identify and recover corrupted objects.

### Tool Architecture

#### Core Components
1. **RADOS Client Interface**
   - Connect to cluster with enhanced validation capabilities
   - Target specific validation-enabled OSD for reads
   - Handle extended timeouts and error conditions

2. **Object Scanning Engine**
   - Enumerate all objects in specified pools
   - Identify objects that may have corruption issues
   - Prioritize objects based on access patterns or known issues

3. **Validation Engine**
   - Trigger enhanced validation reads from modified OSD
   - Collect and analyze validation results
   - Make decisions on which reconstruction to trust

4. **Recovery Operations**
   - Extract validated data from successful reconstructions
   - Prepare data for migration to new storage location
   - Verify recovery success through independent validation

### Operation Modes

#### Scanning Mode
- Survey entire pool for potential corruption
- Generate reports on object health status
- Identify objects requiring recovery intervention
- Provide statistics on corruption prevalence

#### Single Object Recovery
- Perform detailed validation on specific object
- Attempt recovery using all available methods
- Provide detailed reporting on recovery process
- Verify recovered data integrity

#### Batch Recovery
- Process multiple objects efficiently
- Maintain progress tracking and resumption capability
- Handle failures gracefully with retry logic
- Generate comprehensive recovery reports

#### Migration Mode
- Combine validation with data migration
- Write validated data to new pool/location
- Preserve object metadata and attributes
- Verify migration success

### Error Handling

#### Validation Failures
- Document which combinations failed and why
- Provide detailed error reporting for investigation
- Implement fallback strategies for ambiguous cases
- Log sufficient detail for forensic analysis

#### Recovery Failures
- Identify objects that cannot be recovered
- Provide alternative recovery suggestions
- Document failure modes for pattern analysis
- Maintain list of unrecoverable objects

### Reporting and Monitoring

#### Progress Tracking
- Real-time progress updates during operations
- Estimated completion times and throughput metrics
- Success/failure statistics and trends
- Resource utilization monitoring

#### Detailed Reports
- Per-object validation results and decisions
- Summary statistics on corruption patterns
- Performance metrics and timing analysis
- Recommendations for pool management

---

## Phase 3: Data Migration and Pool Transition

### Objective
Orchestrate complete migration from corrupted pool to clean pool with different EC parameters.

### Pre-Migration Planning

#### Pool Analysis
- Assess scope of corruption across the pool
- Estimate migration time and resource requirements
- Plan new pool configuration to avoid similar issues
- Identify critical vs non-critical data for prioritization

#### Resource Planning
- Calculate storage requirements for new pool
- Plan network bandwidth usage during migration
- Schedule migration windows to minimize impact
- Prepare rollback procedures and checkpoints

#### Risk Assessment
- Identify potential failure points in migration process
- Plan mitigation strategies for each risk category
- Establish success criteria and validation checkpoints
- Prepare emergency procedures and contacts

### New Pool Creation

#### Parameter Selection
- Choose different EC parameters from original pool
- Ensure new parameters avoid known problematic configurations
- Balance protection level with performance requirements
- Consider future growth and access patterns

#### Pool Configuration
- Create erasure code profile with new parameters
- Set appropriate pool properties and limits
- Configure placement rules and failure domains
- Test pool functionality before migration

### Migration Execution Strategy

#### Phased Approach
- Start with non-critical data for validation
- Gradually expand to more critical datasets
- Maintain checkpoints for rollback capability
- Monitor system health throughout process

#### Parallel Processing
- Execute multiple recovery operations simultaneously
- Balance throughput with system resource limits
- Coordinate across multiple recovery tool instances
- Manage dependencies between related objects

#### Quality Assurance
- Validate each migrated object independently
- Compare source and destination data integrity
- Verify metadata and attribute preservation
- Test access patterns and performance

### Client Transition

#### CephFS Integration
- Plan filesystem pool transitions
- Update file layout policies for new pool
- Migrate existing file layouts as needed
- Verify client access after transition

#### Application Updates
- Identify applications directly accessing pools
- Update connection strings and configurations
- Test application functionality with new pool
- Coordinate timing with application teams

### Post-Migration Operations

#### Validation Phase
- Comprehensive testing of new pool functionality
- Performance comparison with original pool
- Verification of data integrity across all objects
- Client access testing and validation

#### Cleanup Phase
- Remove old pool after validation period
- Clean up temporary migration artifacts
- Update monitoring and backup configurations
- Document lessons learned and process improvements

---

## Testing Strategy

### Development Testing

#### Unit Testing
- Test individual validation functions with known data
- Verify combination generation algorithms
- Validate scoring and selection logic
- Test error handling for edge cases

#### Integration Testing
- Test tool integration with modified OSD
- Verify end-to-end recovery workflows
- Test various corruption scenarios
- Validate migration procedures

#### Performance Testing
- Measure overhead of enhanced validation
- Test scalability with large object counts
- Validate network impact and resource usage
- Compare performance with standard operations

### Pre-Production Testing

#### Controlled Environment
- Create test pools with known corruption patterns
- Validate tool behavior with various data types
- Test recovery accuracy and completeness
- Verify migration procedures and timing

#### Production Simulation
- Test with production-like data volumes
- Simulate various failure scenarios
- Validate monitoring and alerting systems
- Test rollback and emergency procedures

### Production Validation

#### Limited Scope Testing
- Start with non-critical pools or objects
- Validate procedures with minimal risk exposure
- Gather performance and accuracy metrics
- Refine procedures based on real-world results

#### Gradual Expansion
- Expand testing to larger datasets
- Include more critical data as confidence grows
- Monitor system impact and user experience
- Document and address any issues discovered

---

## Operational Procedures

### Deployment Planning

#### Environment Preparation
- Identify target OSD for validation modifications
- Plan deployment schedule and rollback procedures
- Prepare monitoring and logging infrastructure
- Coordinate with operations and user communities

#### Staged Deployment
- Deploy enhanced OSD code to single test system
- Validate normal operations remain unaffected
- Enable validation mode and test functionality
- Gradually expand to additional systems as needed

#### Tool Deployment
- Build and test recovery tool in development environment
- Deploy to operational systems with appropriate access
- Configure monitoring and alerting for tool operations
- Train operations staff on tool usage and procedures

### Operational Monitoring

#### System Health
- Monitor OSD performance during validation operations
- Track network utilization and storage I/O patterns
- Alert on unusual error rates or performance degradation
- Maintain baseline metrics for comparison

#### Migration Progress
- Track object migration rates and success percentages
- Monitor tool resource usage and performance
- Generate regular progress reports for stakeholders
- Identify and address bottlenecks or issues

#### Data Integrity
- Verify migrated data integrity through sampling
- Compare source and destination checksums
- Test client access patterns and performance
- Validate metadata and attribute preservation

### Emergency Procedures

#### Rollback Triggers
- Define clear criteria for migration rollback
- Establish decision-making authority and procedures
- Prepare rapid rollback scripts and procedures
- Test rollback procedures in advance

#### Incident Response
- Define escalation procedures for critical issues
- Prepare communication plans for stakeholders
- Establish expert contacts for complex problems
- Document lessons learned from any incidents

---

## Success Criteria

### Technical Success
- All corrupted objects successfully identified and recovered
- Migration completes without data loss or corruption
- New pool performs within acceptable parameters
- Client applications function normally with new pool

### Operational Success
- Migration completes within planned timeframe
- System performance remains within acceptable bounds
- No unplanned downtime or service interruptions
- Operations staff successfully execute procedures

### Quality Success
- Data integrity verified through independent validation
- Recovery accuracy meets defined thresholds
- Documentation complete and procedures validated
- Knowledge transfer completed to operations teams

---

## Risk Management

### Technical Risks
- **Data Loss**: Incorrect validation selects wrong reconstruction
- **Performance Impact**: Enhanced validation degrades system performance
- **Migration Failures**: Objects fail to migrate or become corrupted
- **Tool Defects**: Recovery tool contains bugs affecting data integrity

### Operational Risks
- **Downtime**: Migration procedures cause service interruptions
- **Resource Exhaustion**: Migration consumes excessive system resources
- **Coordination Failures**: Poor communication affects migration timing
- **Rollback Complexity**: Rollback procedures fail or cause additional issues

### Mitigation Strategies
- **Extensive Testing**: Validate all procedures in non-production environments
- **Gradual Deployment**: Staged rollout minimizes exposure to issues
- **Monitoring**: Comprehensive monitoring detects problems early
- **Rollback Planning**: Prepare and test rollback procedures in advance
- **Expert Support**: Ensure expert resources available during critical phases

---

## Communication Plan

### Stakeholder Groups
- **Operations Teams**: Execution procedures and monitoring
- **Development Teams**: Technical implementation and troubleshooting
- **User Communities**: Service impact and timeline communication
- **Management**: Progress reporting and issue escalation

### Communication Channels
- **Regular Updates**: Scheduled progress reports and status meetings
- **Issue Tracking**: Formal tracking for problems and resolutions
- **Emergency Contacts**: 24/7 contact procedures for critical issues
- **Documentation**: Centralized documentation repository

### Timeline Communication
- **Pre-Migration**: Schedule communication and preparation
- **During Migration**: Real-time progress and issue updates
- **Post-Migration**: Results summary and lessons learned
- **Long-term**: Ongoing monitoring and maintenance procedures

---

This procedural guide provides the framework for executing the EC corruption recovery project while maintaining flexibility for implementation details and specific technical approaches.