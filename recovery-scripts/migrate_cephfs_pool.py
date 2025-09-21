#!/usr/bin/env python3
"""
CephFS Pool Migration Script

This script recursively sets directory layouts to use a new pool,
ensuring newly created files will be stored in the target pool.
Existing files remain in their current pool.

Usage: python3 migrate_cephfs_pool.py /media/cephfs/bulk cephfs_data_bulk_reed
"""

import os
import sys
import subprocess
import json
import shlex
from pathlib import Path

def run_command(cmd):
    """Run a command and return its output"""
    try:
        result = subprocess.run(cmd, shell=True, capture_output=True, text=True, check=True)
        return result.stdout.strip()
    except subprocess.CalledProcessError as e:
        print(f"Error running command '{cmd}': {e}")
        print(f"stderr: {e.stderr}")
        return None

def get_pool_id(pool_name):
    """Get the pool ID for a given pool name"""
    output = run_command("ceph osd pool ls detail --format json")
    if not output:
        return None
    
    try:
        pools = json.loads(output)
        for pool in pools:
            if pool['pool_name'] == pool_name:
                return pool['pool_id']
    except json.JSONDecodeError:
        print(f"Error parsing pool list JSON")
    
    return None

def get_directory_layout(path):
    """Get the current layout of a directory"""
    cmd = f"getfattr -n ceph.dir.layout {shlex.quote(path)} --only-values 2>/dev/null || echo 'none'"
    output = run_command(cmd)
    if not output or output == 'none':
        return None
    
    # Parse the layout string - format is typically like:
    # stripe_unit=4194304 stripe_count=4 object_size=4194304 pool=cephfs_data_bulk
    layout = {}
    for item in output.split():
        if '=' in item:
            key, value = item.split('=', 1)
            layout[key] = value
    
    return layout

def has_explicit_layout(path):
    """Check if a directory has an explicit layout set (not inheriting)"""
    cmd = f"getfattr -n ceph.dir.layout {shlex.quote(path)} 2>/dev/null"
    try:
        result = subprocess.run(cmd, shell=True, capture_output=True, text=True)
        return result.returncode == 0
    except Exception:
        return False

def get_directory_layout_pool_id(path):
    """Get the pool ID from directory layout using ceph.dir.layout.pool_id"""
    cmd = f"getfattr -n ceph.dir.layout.pool_id {shlex.quote(path)} --only-values 2>/dev/null || echo 'none'"
    output = run_command(cmd)
    if not output or output == 'none':
        return None
    
    try:
        return int(output)
    except ValueError:
        return None

def set_directory_layout_pool(path, pool_name):
    """Set the pool for a directory's layout"""
    cmd = f"setfattr -n ceph.dir.layout.pool -v {shlex.quote(pool_name)} {shlex.quote(path)}"
    result = run_command(cmd)
    return result is not None

def main():
    if len(sys.argv) != 3:
        print("Usage: python3 migrate_cephfs_pool.py <base_path> <target_pool>")
        print("Example: python3 migrate_cephfs_pool.py /media/cephfs/bulk cephfs_data_bulk_reed")
        sys.exit(1)
    
    base_path = sys.argv[1]
    target_pool = sys.argv[2]
    
    # Expected pools
    old_pool = "cephfs_data_bulk"
    
    # Validate inputs
    if not os.path.exists(base_path):
        print(f"Error: Base path '{base_path}' does not exist")
        sys.exit(1)
    
    if not os.path.isdir(base_path):
        print(f"Error: Base path '{base_path}' is not a directory")
        sys.exit(1)
    
    # Get pool IDs
    old_pool_id = get_pool_id(old_pool)
    target_pool_id = get_pool_id(target_pool)
    
    if old_pool_id is None:
        print(f"Error: Could not find pool '{old_pool}'")
        sys.exit(1)
    
    if target_pool_id is None:
        print(f"Error: Could not find pool '{target_pool}'")
        sys.exit(1)
    
    print(f"Pool IDs: {old_pool}={old_pool_id}, {target_pool}={target_pool_id}")
    print(f"Starting migration from {base_path} to pool {target_pool}")
    print()
    
    # Statistics
    stats = {
        'total_dirs': 0,
        'migrated_dirs': 0,
        'already_target': 0,
        'unexpected_pool': 0,
        'no_layout': 0,
        'errors': 0
    }
    
    unexpected_pools = set()
    
    def process_directory(dir_path):
        """Process a single directory"""
        stats['total_dirs'] += 1
        
        # Handle printing paths with potentially invalid UTF-8
        def safe_print_path(message, path):
            try:
                print(f"{message}: {path}")
            except UnicodeEncodeError:
                # Convert path to bytes and repr it to show the actual bytes
                path_bytes = os.fsencode(path)
                print(f"{message}: {path_bytes!r}")
        
        # Check if directory has an explicit layout set
        if not has_explicit_layout(dir_path):
            safe_print_path("No explicit layout (inherits from parent)", dir_path)
            stats['no_layout'] += 1
            # Don't set layout - let it inherit from parent
            return
        
        # Get current layout pool ID (only if explicit layout exists)
        current_pool_id = get_directory_layout_pool_id(dir_path)
        
        if current_pool_id is None:
            safe_print_path("ERROR: Has layout but no pool ID", dir_path)
            stats['errors'] += 1
            return
                
        if current_pool_id == target_pool_id:
            safe_print_path("Already target pool", dir_path)
            stats['already_target'] += 1
            
        elif current_pool_id == old_pool_id:
            safe_print_path("Migrating", dir_path)
            
            # Set layout to target pool
            if set_directory_layout_pool(dir_path, target_pool):
                print(f"  -> Migrated to {target_pool}")
                stats['migrated_dirs'] += 1
            else:
                print(f"  -> ERROR: Failed to migrate")
                stats['errors'] += 1
                
        else:
            # Unexpected pool
            unexpected_pools.add(current_pool_id)
            safe_print_path(f"UNEXPECTED POOL: pool ID {current_pool_id}", dir_path)
            stats['unexpected_pool'] += 1

    # Process the base directory first
    process_directory(base_path)
    
    # Walk through all subdirectories
    for root, dirs, files in os.walk(base_path, onerror=None):
        # Sort directory names for predictable order
        dirs.sort()
        for dirname in dirs:
            try:
                dir_path = os.path.join(root, dirname)
                process_directory(dir_path)
            except UnicodeEncodeError:
                # Handle directories with invalid UTF-8 names
                stats['total_dirs'] += 1
                stats['errors'] += 1
                print(f"ERROR: Cannot process directory with invalid UTF-8 name in {root}")
                continue
    
    # Print summary
    print("\n" + "="*50)
    print("MIGRATION SUMMARY")
    print("="*50)
    print(f"Total directories processed: {stats['total_dirs']}")
    print(f"Migrated to {target_pool}: {stats['migrated_dirs']}")
    print(f"Already using {target_pool}: {stats['already_target']}")
    print(f"No layout set (inheriting from parent): {stats['no_layout']}")
    print(f"Unexpected pools: {stats['unexpected_pool']}")
    print(f"Errors: {stats['errors']}")
    
    if unexpected_pools:
        print(f"\nUnexpected pool IDs found: {sorted(unexpected_pools)}")
        print("You may want to investigate these directories manually.")
    
    if stats['errors'] > 0:
        print(f"\n{stats['errors']} errors occurred during migration.")
        sys.exit(1)
    
    print(f"\nMigration completed successfully!")
    print(f"New files created under {base_path} will now be stored in {target_pool}")
    print(f"Existing files remain in their current pools")

if __name__ == "__main__":
    main()