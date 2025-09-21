#!/usr/bin/env python3
"""
CephFS File Pool Migration Script

This script recursively finds files in an old pool and migrates them to a new pool
by creating temporary files with the new pool layout and atomically replacing the originals.

Usage: python3 migrate_cephfs_files.py <base_path> <old_pool> <new_pool> [--dry-run] [--test-file path]
"""

import os
import sys
import argparse
import subprocess
import json
import shutil
import hashlib
import shlex
import signal
import time
import threading
import queue
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from cephfs_pool_utils import create_cephfs_pool_helper

class ThreadSafeStats:
    """Thread-safe statistics tracking"""
    def __init__(self):
        self._lock = threading.Lock()
        self._stats = {
            'total_files': 0,
            'files_in_old_pool': 0,
            'files_in_new_pool': 0,
            'files_other_pool': 0,
            'migrated_files': 0,
            'total_bytes_migrated': 0
        }
    
    def increment(self, key, value=1):
        with self._lock:
            self._stats[key] += value
    
    def get_snapshot(self):
        with self._lock:
            return self._stats.copy()
    
    def update_from_dict(self, stats_dict):
        with self._lock:
            self._stats.update(stats_dict)

class ProgressTracker:
    """Tracks currently processing files and manages checkpoint updates"""
    def __init__(self, checkpoint_file=None, checkpoint_interval=60):
        self._lock = threading.Lock()
        self._processing = set()
        self._checkpoint_file = checkpoint_file
        self._checkpoint_interval = checkpoint_interval
        self._last_checkpoint_time = 0
        self._pending_checkpoint_path = None
    
    def start_processing(self, filepath):
        with self._lock:
            self._processing.add(filepath)
    
    def finish_processing(self, filepath, stats):
        with self._lock:
            self._processing.discard(filepath)
            # Check if this file can be a checkpoint candidate
            if not self._processing or filepath < min(self._processing):
                self._pending_checkpoint_path = filepath
    
    def force_checkpoint(self, stats):
        """Force a checkpoint save if we have a pending safe checkpoint"""
        with self._lock:
            if self._checkpoint_file and self._pending_checkpoint_path:
                save_checkpoint(self._checkpoint_file, self._pending_checkpoint_path, stats.get_snapshot())
                self._last_checkpoint_time = time.time()
                return True
            return False
    
    def get_processing_count(self):
        with self._lock:
            return len(self._processing)

def parse_size_string(size_str):
    """Parse size string with units (e.g., '1GB', '100MB') to bytes"""
    size_str = size_str.upper().strip()
    
    # Extract number and unit
    import re
    match = re.match(r'^(\d+(?:\.\d+)?)\s*([KMGT]?B?)$', size_str)
    if not match:
        raise ValueError(f"Invalid size format: {size_str}")
    
    number, unit = match.groups()
    number = float(number)
    
    # Convert to bytes
    units = {
        'B': 1,
        'KB': 1024,
        'MB': 1024**2,
        'GB': 1024**3,
        'TB': 1024**4,
        'K': 1024,
        'M': 1024**2,
        'G': 1024**3,
        'T': 1024**4,
        '': 1  # Default to bytes if no unit
    }
    
    if unit not in units:
        raise ValueError(f"Unknown unit: {unit}")
    
    return int(number * units[unit])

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

# Use the efficient pool helper for the entire script
pool_helper = None

def get_file_pool_id(filepath):
    """Get the pool ID that a file is stored in"""
    global pool_helper
    return pool_helper.get_file_pool_id(filepath)

def get_file_inode(filepath):
    """Get the inode number of a file"""
    try:
        stat = os.stat(filepath)
        return stat.st_ino
    except OSError:
        return None

def set_file_layout_pool(filepath, pool_name):
    """Set the pool for a file's layout"""
    cmd = f"setfattr -n ceph.file.layout.pool -v {shlex.quote(pool_name)} {shlex.quote(filepath)}"
    result = run_command(cmd)
    return result is not None

def calculate_file_hash(filepath):
    """Calculate SHA256 hash of a file"""
    hash_sha256 = hashlib.sha256()
    try:
        with open(filepath, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                hash_sha256.update(chunk)
        return hash_sha256.hexdigest()
    except Exception as e:
        print(f"Error calculating hash for {filepath}: {e}")
        return None

def copy_with_progress(src_filepath, dst_filepath, file_size, progress_interval=60):
    """
    Copy a file with progress reporting for long operations
    
    Args:
        src_filepath: Source file path
        dst_filepath: Destination file path  
        file_size: Total file size in bytes
        progress_interval: Report progress every N seconds for long operations
    
    Returns:
        bool: True if copy was successful, False otherwise
    """
    start_time = time.time()
    last_progress_time = start_time
    bytes_copied = 0
    
    try:
        with open(src_filepath, 'rb') as src, open(dst_filepath, 'wb') as dst:
            buffer_size = 4 * 1024 * 1024  # 4MB buffer
            
            while True:
                chunk = src.read(buffer_size)
                if not chunk:
                    break
                    
                dst.write(chunk)
                bytes_copied += len(chunk)
                
                current_time = time.time()
                elapsed = current_time - start_time
                
                # Report progress if more than progress_interval has elapsed and it's been at least progress_interval since last report
                if elapsed > progress_interval and (current_time - last_progress_time) >= progress_interval:
                    progress_pct = (bytes_copied / file_size) * 100
                    rate_mbps = (bytes_copied / (1024 * 1024)) / elapsed
                    
                    if bytes_copied < file_size:
                        # Calculate ETA
                        remaining_bytes = file_size - bytes_copied
                        eta_seconds = remaining_bytes / (bytes_copied / elapsed) if bytes_copied > 0 else 0
                        eta_str = f", ETA: {int(eta_seconds // 60)}m{int(eta_seconds % 60)}s"
                    else:
                        eta_str = ""
                    
                    print(f"    Progress: {progress_pct:.1f}% ({bytes_copied:,}/{file_size:,} bytes, {rate_mbps:.1f} MB/s{eta_str})")
                    last_progress_time = current_time
        
        return True
        
    except Exception as e:
        print(f"  ERROR: Failed to copy data: {e}")
        return False

def copy_file_chunk(src_filepath, dst_filepath, start_offset, chunk_size, chunk_id):
    """Copy a specific chunk of a file from source to destination"""
    try:
        with open(src_filepath, 'rb') as src, open(dst_filepath, 'r+b') as dst:
            # Seek to the start position in both files
            src.seek(start_offset)
            dst.seek(start_offset)
            
            # Copy data in smaller blocks to avoid memory issues
            remaining = chunk_size
            block_size = min(4 * 1024 * 1024, remaining)  # 4MB blocks max
            
            while remaining > 0:
                read_size = min(block_size, remaining)
                data = src.read(read_size)
                if not data:
                    break
                dst.write(data)
                remaining -= len(data)
            
            dst.flush()
            os.fsync(dst.fileno())  # Ensure data is written to disk
            
        return True
    except Exception as e:
        print(f"  ERROR: Failed to copy chunk {chunk_id} (offset {start_offset}): {e}")
        return False

def migrate_large_file(filepath, old_pool_id, new_pool_name, chunk_size, dry_run=False, skip_verification=False, skip_size_check=False, skip_pool_check=False):
    """
    Migrate a large file using parallel chunk processing
    
    Args:
        filepath: Path to the file to migrate
        old_pool_id: Expected old pool ID (for verification)
        new_pool_name: Name of the new pool
        chunk_size: Size of each chunk in bytes
        dry_run: If True, only show what would be done
    
    Returns:
        bool: True if migration was successful, False otherwise
    """
    
    # Get file info
    try:
        file_stat = os.stat(filepath)
        file_size = file_stat.st_size
        inode = file_stat.st_ino
    except OSError as e:
        print(f"  ERROR: Cannot stat file: {e}")
        return False
    
    # Calculate number of chunks
    num_chunks = (file_size + chunk_size - 1) // chunk_size  # Ceiling division
    
    # Create temporary file name
    dir_path = os.path.dirname(filepath)
    temp_filename = f".ceph_pool_migration-{inode}"
    temp_filepath = os.path.join(dir_path, temp_filename)
    
    if dry_run:
        print(f"  DRY RUN: {file_size:,} bytes ({num_chunks} chunks of {chunk_size:,} bytes)")
        return True
    
    print(f"  Processing {file_size:,} bytes in {num_chunks} chunks of {chunk_size:,} bytes")
    
    try:
        # Step 1: Create temporary file with new pool layout and allocate space
        with open(temp_filepath, 'wb') as f:
            f.seek(file_size - 1)
            f.write(b'\0')  # Create sparse file of correct size
        
        # Step 2: Verify the temporary file inherits the correct pool from directory (unless skipping pool checks)
        if not skip_pool_check:
            temp_pool_id = get_file_pool_id(temp_filepath)
            if temp_pool_id is None:
                print(f"  ERROR: Could not get pool layout for temporary file")
                os.unlink(temp_filepath)
                return False
        else:
            temp_pool_id = None
        
        # Step 3: Copy file data using parallel chunks
        start_time = time.time()
        
        # Use ThreadPoolExecutor for parallel chunk copying
        max_chunk_threads = min(8, num_chunks)  # Limit concurrent chunks to avoid overwhelming I/O
        
        with ThreadPoolExecutor(max_workers=max_chunk_threads) as executor:
            # Submit all chunk copy tasks
            futures = {}
            for chunk_id in range(num_chunks):
                start_offset = chunk_id * chunk_size
                actual_chunk_size = min(chunk_size, file_size - start_offset)
                
                future = executor.submit(
                    copy_file_chunk, 
                    filepath, 
                    temp_filepath, 
                    start_offset, 
                    actual_chunk_size, 
                    chunk_id
                )
                futures[future] = chunk_id
            
            # Wait for all chunks to complete and check results
            completed_chunks = 0
            for future in as_completed(futures):
                chunk_id = futures[future]
                try:
                    success = future.result()
                    if not success:
                        print(f"  ERROR: Chunk {chunk_id} failed")
                        executor.shutdown(wait=False)
                        os.unlink(temp_filepath)
                        return False
                    
                    completed_chunks += 1
                    if completed_chunks % max(1, num_chunks // 10) == 0:  # Report progress every 10%
                        progress = (completed_chunks / num_chunks) * 100
                        elapsed = time.time() - start_time
                        rate = (completed_chunks * chunk_size) / (1024 * 1024 * elapsed) if elapsed > 0 else 0
                        print(f"    Progress: {progress:.1f}% ({completed_chunks}/{num_chunks} chunks, {rate:.1f} MB/s)")
                        
                except Exception as e:
                    print(f"  ERROR: Exception in chunk {chunk_id}: {e}")
                    executor.shutdown(wait=False)
                    os.unlink(temp_filepath)
                    return False
        
        elapsed = time.time() - start_time
        total_rate = (file_size) / (1024 * 1024 * elapsed) if elapsed > 0 else 0
        print(f"  Copy completed in {elapsed:.1f}s at {total_rate:.1f} MB/s")
        
        # Step 4: Verify the copy size (unless skipping verification)
        if not skip_size_check and not skip_verification:
            temp_stat = os.stat(temp_filepath)
            if temp_stat.st_size != file_size:
                print(f"  ERROR: Size mismatch - original: {file_size}, copy: {temp_stat.st_size}")
                os.unlink(temp_filepath)
                return False
        
        if not skip_verification:
            # Calculate hashes for verification after file is completely written
            print(f"  Verifying large file integrity...")
            hash_start_time = time.time()
            original_hash = calculate_file_hash(filepath)
            temp_hash = calculate_file_hash(temp_filepath)
            hash_elapsed = time.time() - hash_start_time
            
            if original_hash != temp_hash:
                print(f"  ERROR: Hash mismatch - original: {original_hash}, copy: {temp_hash}")
                os.unlink(temp_filepath)
                return False
            
            print(f"  Hash verification completed in {hash_elapsed:.1f}s")
        
        # Step 5: Preserve file permissions, timestamps, ownership, and extended attributes
        try:
            # Copy basic file metadata (permissions, timestamps, extended attributes)
            shutil.copystat(filepath, temp_filepath)
            
            # Preserve ownership (user and group)
            shutil.chown(temp_filepath, user=file_stat.st_uid, group=file_stat.st_gid)
                
        except Exception as e:
            print(f"  ERROR: Failed to preserve file metadata: {e}")
            os.unlink(temp_filepath)
            return False
        
        # Step 6: Atomically replace the original file
        os.rename(temp_filepath, filepath)
        
        # Step 7: Verify the final result (unless skipping pool checks)
        if not skip_pool_check:
            final_pool_id = get_file_pool_id(filepath)
            if final_pool_id != temp_pool_id:
                print(f"  ERROR: Final verification failed - expected pool {temp_pool_id}, got {final_pool_id}")
                return False
        
        return True
        
    except Exception as e:
        print(f"  ERROR: Large file migration failed: {e}")
        # Clean up temporary file if it exists
        if os.path.exists(temp_filepath):
            os.unlink(temp_filepath)
        return False

def migrate_file(filepath, old_pool_id, new_pool_name, large_file_threshold=0, chunk_size=0, dry_run=False, skip_verification=False, skip_size_check=False, skip_pool_check=False):
    """
    Migrate a single file from old pool to new pool
    
    Args:
        filepath: Path to the file to migrate
        old_pool_id: Expected old pool ID (for verification)
        new_pool_name: Name of the new pool
        large_file_threshold: Size threshold for using parallel processing (0 = disabled)
        chunk_size: Chunk size for parallel processing
        dry_run: If True, only show what would be done
    
    Returns:
        bool: True if migration was successful, False otherwise
    """
    
    # Get file info
    try:
        file_stat = os.stat(filepath)
        file_size = file_stat.st_size
        inode = file_stat.st_ino
    except OSError as e:
        print(f"  ERROR: Cannot stat file: {e}")
        return False
    
    # Check if this is a large file that should use parallel processing
    if large_file_threshold > 0 and file_size >= large_file_threshold:
        return migrate_large_file(filepath, old_pool_id, new_pool_name, chunk_size, dry_run, skip_verification, skip_size_check, skip_pool_check)
    
    # Create temporary file name
    dir_path = os.path.dirname(filepath)
    temp_filename = f".ceph_pool_migration-{inode}"
    temp_filepath = os.path.join(dir_path, temp_filename)
    
    if dry_run:
        print(f"  DRY RUN: {file_size:,} bytes")
        return True
    
    try:
        # Step 1: Create temporary file with new pool layout
        with open(temp_filepath, 'w') as f:
            pass  # Create empty file
        
        # Step 2: Verify the temporary file inherits the correct pool from directory (unless skipping pool checks)
        if not skip_pool_check:
            temp_pool_id = get_file_pool_id(temp_filepath)
            if temp_pool_id is None:
                print(f"  ERROR: Could not get pool layout for temporary file")
                os.unlink(temp_filepath)
                return False
            pass  # Temp file created successfully
        else:
            temp_pool_id = None  # We'll skip the final verification too
        
        # Step 3: Copy the original file's data to the temporary file with progress reporting
        if not copy_with_progress(filepath, temp_filepath, file_size):
            os.unlink(temp_filepath)
            return False
        
        # Step 4: Verify the copy (unless skipping verification)
        if not skip_size_check and not skip_verification:
            temp_stat = os.stat(temp_filepath)
            if temp_stat.st_size != file_size:
                print(f"  ERROR: Size mismatch - original: {file_size}, copy: {temp_stat.st_size}")
                os.unlink(temp_filepath)
                return False
        
        if not skip_verification:
            # Calculate hashes for verification
            original_hash = calculate_file_hash(filepath)
            temp_hash = calculate_file_hash(temp_filepath)
            
            if original_hash != temp_hash:
                print(f"  ERROR: Hash mismatch - original: {original_hash}, copy: {temp_hash}")
                os.unlink(temp_filepath)
                return False
            
            pass  # Data verified successfully
        # Data copied successfully
        
        # Step 5: Preserve file permissions, timestamps, ownership, and extended attributes
        try:
            # Copy basic file metadata (permissions, timestamps, extended attributes)
            shutil.copystat(filepath, temp_filepath)
            
            # Preserve ownership (user and group)
            shutil.chown(temp_filepath, user=file_stat.st_uid, group=file_stat.st_gid)
                
        except Exception as e:
            print(f"  ERROR: Failed to preserve file metadata: {e}")
            os.unlink(temp_filepath)
            return False
        
        # Step 6: Atomically replace the original file
        os.rename(temp_filepath, filepath)
        
        # Step 7: Verify the final result (unless skipping pool checks)
        if not skip_pool_check:
            final_pool_id = get_file_pool_id(filepath)
            if final_pool_id != temp_pool_id:
                print(f"  ERROR: Final verification failed - expected pool {temp_pool_id}, got {final_pool_id}")
                return False
            pass  # Migration verified successfully
        # Migration completed
        
        return True
        
    except Exception as e:
        print(f"  ERROR: Migration failed: {e}")
        # Clean up temporary file if it exists
        if os.path.exists(temp_filepath):
            os.unlink(temp_filepath)
        return False

def save_checkpoint(checkpoint_file, current_path, stats):
    """Save checkpoint data to JSON file"""
    try:
        checkpoint_data = {
            'current_path': current_path,
            'timestamp': time.time(),
            'stats': stats
        }
        with open(checkpoint_file, 'w') as f:
            json.dump(checkpoint_data, f, indent=2)
        return True
    except Exception as e:
        print(f"Warning: Could not save checkpoint: {e}")
        return False

def load_checkpoint(checkpoint_file):
    """Load checkpoint data from JSON file"""
    try:
        with open(checkpoint_file, 'r') as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except Exception as e:
        print(f"Warning: Could not load checkpoint: {e}")
        return None

def get_checkpoint_filename(base_path, old_pool, new_pool, start_path=None, stop_path=None):
    """Generate checkpoint filename based on migration parameters"""
    # Create a safe filename from the path and pools
    safe_path = base_path.replace('/', '_').replace(' ', '_')
    
    # Add start and stop path information to make checkpoint files unique
    range_suffix = ""
    if start_path or stop_path:
        if start_path:
            safe_start = start_path.replace('/', '_').replace(' ', '_')
            range_suffix += f"_start_{safe_start}"
        if stop_path:
            safe_stop = stop_path.replace('/', '_').replace(' ', '_')
            range_suffix += f"_stop_{safe_stop}"
    
    return f".ceph_migration_checkpoint_{safe_path}_{old_pool}_{new_pool}{range_suffix}.json"

def should_scan_directory_range(dir_path, start_path=None, stop_path=None):
    """Check if we should scan a directory based on path range - optimized for early directory skipping"""
    # If we have a stop_path and this directory is at or beyond it, skip
    if stop_path and dir_path >= stop_path:
        return False
    
    # If we have a start_path, check if this directory or its contents might be relevant
    if start_path:
        # If the start_path is within this directory, we need to scan it
        if start_path.startswith(dir_path + os.sep):
            return True
        # If this directory comes before the start_path, skip it
        if dir_path < start_path:
            return False
    
    return True

def should_process_path(path, resume_from_path):
    """Check if we should process this path based on resume point"""
    if resume_from_path is None:
        return True
    return path >= resume_from_path

def should_scan_directory(dir_path, resume_from_path):
    """Check if we should scan a directory based on resume point - optimized for early directory skipping"""
    if resume_from_path is None:
        return True
    
    # A directory should be scanned if:
    # 1. The resume file path starts with this directory (we need to go deeper)
    # 2. The directory path is >= resume directory (could contain later files)
    
    # If resume file path starts with this directory, we need to scan it
    if resume_from_path.startswith(dir_path + os.sep):
        return True
    
    # If this directory comes after the resume directory, scan it
    resume_dir = os.path.dirname(resume_from_path)
    if dir_path >= resume_dir:
        return True
    
    # Otherwise, skip this directory entirely
    return False

def safe_print_path(filepath):
    """Safely convert filepath to string for printing, handling encoding issues"""
    try:
        if isinstance(filepath, bytes):
            return filepath.decode('utf-8', errors='replace')
        else:
            # For string paths, try encoding then decoding to catch surrogates
            return str(filepath).encode('utf-8', errors='replace').decode('utf-8')
    except Exception:
        return repr(filepath)  # Fall back to repr if all else fails

def process_single_file(filepath, old_pool_id, new_pool_id, new_pool, stats, dry_run, large_file_threshold=0, chunk_size=0, skip_verification=False, skip_size_check=False, skip_pool_check=False):
    """Process a single file with thread-safe statistics"""
    stats.increment('total_files')
    
    # Get file pool
    file_pool_id = get_file_pool_id(filepath)
    
    if file_pool_id is None:
        pass  # Skip file with no pool info
        return
    
    if file_pool_id == new_pool_id:
        pass  # Skip file already in new pool
        stats.increment('files_in_new_pool')
        return
    
    if file_pool_id == old_pool_id:
        # Get file size for stats and display
        try:
            file_size = os.path.getsize(filepath)
        except OSError:
            file_size = 0
        
        print(f"Migrating {file_size:,} bytes: {safe_print_path(filepath)}")
        stats.increment('files_in_old_pool')
        
        if not migrate_file(filepath, old_pool_id, new_pool, large_file_threshold, chunk_size, dry_run, skip_verification, skip_size_check, skip_pool_check):
            print(f"FATAL ERROR: Migration failed for {safe_print_path(filepath)}")
            print("Exiting immediately to allow investigation of the error.")
            sys.exit(1)
        
        stats.increment('migrated_files')
        stats.increment('total_bytes_migrated', file_size)
    else:
        pass  # Skip file in different pool
        stats.increment('files_other_pool')

def progress_thread(stats, progress_tracker, work_queue, shutdown_event, checkpoint_interval):
    """Progress reporting thread"""
    while not shutdown_event.is_set():
        try:
            shutdown_event.wait(timeout=checkpoint_interval)
            if shutdown_event.is_set():
                break
                
            snapshot = stats.get_snapshot()
            processing_count = progress_tracker.get_processing_count()
            queue_size = work_queue.qsize()
            print(f"Progress: {snapshot['migrated_files']} files migrated, {snapshot['total_bytes_migrated']:,} bytes")
            print(f"  Queue: {queue_size} waiting, {processing_count} in progress")
            
            # Try to save a checkpoint if we have a safe point
            if progress_tracker.force_checkpoint(stats):
                print("  Checkpoint saved")
            
        except Exception as e:
            print(f"Progress thread error: {e}")
            break

def worker_thread(work_queue, old_pool_id, new_pool_id, new_pool, stats, progress_tracker, dry_run, large_file_threshold, chunk_size, skip_verification, skip_size_check, skip_pool_check, shutdown_event):
    """Worker thread function for processing files"""
    while not shutdown_event.is_set():
        try:
            # Get work item with timeout to allow checking shutdown
            try:
                filepath = work_queue.get(timeout=1.0)
            except queue.Empty:
                continue
            
            if filepath is None:  # Sentinel value to signal shutdown
                work_queue.task_done()  # Must call task_done for the sentinel
                break
            
            try:
                # Mark as in progress
                progress_tracker.start_processing(filepath)
                
                # Process the file
                process_single_file(filepath, old_pool_id, new_pool_id, new_pool, stats, dry_run, large_file_threshold, chunk_size, skip_verification, skip_size_check, skip_pool_check)
                
                # Mark as completed (may update checkpoint)
                progress_tracker.finish_processing(filepath, stats)
                
            except Exception as e:
                print(f"FATAL ERROR: Worker thread failed for {safe_print_path(filepath)}: {e}")
                shutdown_event.set()
                break
            finally:
                work_queue.task_done()
                
        except Exception as e:
            print(f"FATAL ERROR: Worker thread exception: {e}")
            shutdown_event.set()
            break

def main():
    global pool_helper
    
    parser = argparse.ArgumentParser(description='Migrate CephFS files between pools')
    parser.add_argument('base_path', help='Base path to scan for files')
    parser.add_argument('old_pool', help='Old pool name')
    parser.add_argument('new_pool', help='New pool name')
    parser.add_argument('--dry-run', action='store_true', help='Show what would be done without actually migrating')
    parser.add_argument('--test-file', help='Test migration on a single file only')
    parser.add_argument('--no-resume', action='store_true', help='Start from beginning, ignoring any existing checkpoint')
    parser.add_argument('--checkpoint-interval', type=int, default=60, help='Save checkpoint every N seconds (default: 60)')
    parser.add_argument('--skip-verification', action='store_true', help='Skip hash verification and pool checks for faster migration (use once confident)')
    parser.add_argument('--skip-size-check', action='store_true', help='Skip file size verification (implied by --skip-verification)')
    parser.add_argument('--skip-pool-check', action='store_true', help='Skip initial and final pool verification (implied by --skip-verification)')
    parser.add_argument('--threads', type=int, help='Number of worker threads for parallel processing (default: min(32, cpu_count))')
    parser.add_argument('--large-file-threshold', type=str, default='0', help='Files larger than this threshold will use parallel chunk processing (default: 0 = disabled, accepts units like MB/GB)')
    parser.add_argument('--chunk-size', type=str, default='100MB', help='Chunk size for parallel processing of large files (default: 100MB, accepts units like MB/GB)')
    parser.add_argument('--start-path', help='Start processing from this path (inclusive). Useful for distributing work across multiple instances.')
    parser.add_argument('--stop-path', help='Stop processing before this path (exclusive). Useful for distributing work across multiple instances.')
    
    args = parser.parse_args()
    
    base_path = args.base_path
    old_pool = args.old_pool
    new_pool = args.new_pool
    
    # Set up skip flags - --skip-verification implies the other skip flags
    skip_verification = args.skip_verification
    skip_size_check = args.skip_size_check or skip_verification
    skip_pool_check = args.skip_pool_check or skip_verification
    
    # Set up thread count
    if args.threads:
        thread_count = args.threads
    else:
        import multiprocessing
        thread_count = min(32, multiprocessing.cpu_count())
    
    # Parse size parameters
    try:
        large_file_threshold = parse_size_string(args.large_file_threshold)
        chunk_size = parse_size_string(args.chunk_size)
    except ValueError as e:
        print(f"Error parsing size parameters: {e}")
        sys.exit(1)
    
    # Validate and normalize path range parameters
    start_path = args.start_path
    stop_path = args.stop_path
    
    if start_path:
        start_path = os.path.abspath(start_path)
        if not start_path.startswith(os.path.abspath(base_path)):
            print(f"Error: Start path '{start_path}' must be within base path '{base_path}'")
            sys.exit(1)
    
    if stop_path:
        stop_path = os.path.abspath(stop_path)
        if not stop_path.startswith(os.path.abspath(base_path)):
            print(f"Error: Stop path '{stop_path}' must be within base path '{base_path}'")
            sys.exit(1)
    
    if start_path and stop_path and start_path >= stop_path:
        print(f"Error: Start path '{start_path}' must be less than stop path '{stop_path}'")
        sys.exit(1)
    
    print(f"Using {thread_count} worker threads")
    print(f"Large file threshold: {large_file_threshold:,} bytes ({args.large_file_threshold})")
    print(f"Chunk size for large files: {chunk_size:,} bytes ({args.chunk_size})")
    if start_path:
        print(f"Start path: {start_path}")
    if stop_path:
        print(f"Stop path: {stop_path} (exclusive)")
    
    # Initialize efficient pool helper
    pool_helper = create_cephfs_pool_helper()
    
    # Validate inputs
    if not os.path.exists(base_path):
        print(f"Error: Base path '{base_path}' does not exist")
        sys.exit(1)
    
    # Get pool IDs
    old_pool_id = get_pool_id(old_pool)
    new_pool_id = get_pool_id(new_pool)
    
    if old_pool_id is None:
        print(f"Error: Could not find pool '{old_pool}'")
        sys.exit(1)
    
    if new_pool_id is None:
        print(f"Error: Could not find pool '{new_pool}'")
        sys.exit(1)
    
    print(f"CephFS File Pool Migration")
    print(f"Base path: {base_path}")
    print(f"Old pool: {old_pool} (ID: {old_pool_id})")
    print(f"New pool: {new_pool} (ID: {new_pool_id})")
    print(f"Worker threads: {thread_count}")
    if args.dry_run:
        print("MODE: DRY RUN")
    if args.test_file:
        print(f"Test file: {args.test_file}")
    if skip_verification:
        print("MODE: FAST (skipping hash verification and pool checks)")
    elif skip_size_check or skip_pool_check:
        print("MODE: PARTIAL VERIFICATION (some checks skipped)")
    print()
    
    # Set up checkpoint handling
    checkpoint_file = None
    resume_from_path = None
    
    if not args.test_file:
        checkpoint_file = get_checkpoint_filename(base_path, old_pool, new_pool, start_path, stop_path)
        
        if args.no_resume:
            # Remove old checkpoint if explicitly not resuming
            if os.path.exists(checkpoint_file):
                os.remove(checkpoint_file)
                print("Existing checkpoint removed, starting from beginning")
        else:
            # Try to resume by default
            checkpoint = load_checkpoint(checkpoint_file)
            if checkpoint:
                resume_from_path = checkpoint.get('current_path')
                print(f"Resuming from: {resume_from_path}")
            else:
                print("No checkpoint found, starting from beginning")
    
    # Thread-safe statistics
    stats = ThreadSafeStats()
    
    # Progress tracker for smart checkpointing
    progress_tracker = ProgressTracker(checkpoint_file, args.checkpoint_interval)
    
    # Load previous stats if resuming
    if resume_from_path and checkpoint_file:
        checkpoint = load_checkpoint(checkpoint_file)
        if checkpoint and 'stats' in checkpoint:
            stats.update_from_dict(checkpoint['stats'])
            snapshot = stats.get_snapshot()
            print(f"Resuming with previous stats: {snapshot['migrated_files']} files already migrated")
    
    # Set up signal handler for graceful interruption
    interrupted = False
    def signal_handler(signum, frame):
        nonlocal interrupted
        interrupted = True
        print("\nInterrupted.")
        sys.exit(1)
    
    old_handler = signal.signal(signal.SIGINT, signal_handler)
    
    try:
        # Process files
        if args.test_file:
            # Test single file (single-threaded)
            if not os.path.exists(args.test_file):
                print(f"Error: Test file '{args.test_file}' does not exist")
                sys.exit(1)
            
            if not os.path.isfile(args.test_file):
                print(f"Error: Test file '{args.test_file}' is not a regular file")
                sys.exit(1)
            
            process_single_file(args.test_file, old_pool_id, new_pool_id, new_pool, stats, args.dry_run, large_file_threshold, chunk_size, skip_verification, skip_size_check, skip_pool_check)
        else:
            # Parallel processing setup
            work_queue = queue.Queue(maxsize=thread_count * 2048)  # Bounded queue
            shutdown_event = threading.Event()
            
            # Start progress reporting thread
            progress_t = threading.Thread(
                target=progress_thread,
                args=(stats, progress_tracker, work_queue, shutdown_event, args.checkpoint_interval)
            )
            progress_t.daemon = True
            progress_t.start()
            
            # Start worker threads
            threads = []
            for i in range(thread_count):
                t = threading.Thread(
                    target=worker_thread,
                    args=(work_queue, old_pool_id, new_pool_id, new_pool, stats, progress_tracker, 
                          args.dry_run, large_file_threshold, chunk_size, skip_verification, skip_size_check, skip_pool_check, shutdown_event)
                )
                t.daemon = True
                t.start()
                threads.append(t)
            
            # File discovery and queueing (single-threaded) - using fast os.scandir()
            files_queued = 0
            
            def scan_and_queue_files(path):
                """Recursively scan directory using os.scandir() and queue files"""
                nonlocal files_queued
                
                files = []
                dirs = []
                
                try:
                    with os.scandir(path) as entries:
                        for entry in entries:
                            if interrupted or shutdown_event.is_set():
                                return
                            
                            # Skip our own temporary files
                            if entry.name.startswith('.ceph_pool_migration-'):
                                continue
                                
                            if entry.is_file(follow_symlinks=False):
                                files.append(entry.path)
                            elif entry.is_dir(follow_symlinks=False):
                                dirs.append(entry.path)
                except (OSError, PermissionError):
                    pass
                
                # Sort for predictable order
                files.sort()
                dirs.sort()
                
                # Queue files from this directory
                for filepath in files:
                    if interrupted or shutdown_event.is_set():
                        break
                    
                    # Skip files that come before our resume point
                    if not should_process_path(filepath, resume_from_path):
                        continue
                    
                    # Queue the file for processing (blocks if queue is full)
                    work_queue.put(filepath)  # Blocks until space available
                    files_queued += 1
                
                # Recursively scan subdirectories (skip directories based on resume point and path range)
                for dir_path in dirs:
                    if interrupted or shutdown_event.is_set():
                        break
                    
                    # Skip directories that come before our resume point
                    if not should_scan_directory(dir_path, resume_from_path):
                        continue
                    
                    # Skip directories outside our path range
                    if not should_scan_directory_range(dir_path, start_path, stop_path):
                        continue
                        
                    scan_and_queue_files(dir_path)
            
            try:
                scan_and_queue_files(base_path)
                
                print(f"File discovery completed. Queued {files_queued} files for processing.")
                
                # Signal workers to shutdown
                print(f"Sending shutdown signals to {thread_count} worker threads...")
                for _ in range(thread_count):
                    work_queue.put(None)  # Sentinel values
                
                # Wait for all work to complete
                print("Waiting for worker threads to finish...")
                work_queue.join()
                
                # Signal shutdown and wait for threads to finish
                shutdown_event.set()
                
                # Wait for worker threads to finish
                for t in threads:
                    t.join()
                
                # Progress thread will stop automatically due to shutdown_event
                progress_t.join()
                    
            except KeyboardInterrupt:
                print("\nShutdown signal received, waiting for workers to finish...")
                shutdown_event.set()
                
                # Wait for graceful shutdown
                for t in threads:
                    t.join()
                progress_t.join()
    
    finally:
        signal.signal(signal.SIGINT, old_handler)
    
    final_stats = stats.get_snapshot()
    
    if interrupted:
        print(f"Migration interrupted after processing {final_stats['migrated_files']} files")
        sys.exit(1)
    
    # Save final checkpoint for combined progress calculations
    if checkpoint_file:
        save_checkpoint(checkpoint_file, "COMPLETED", final_stats)
        print("Final checkpoint saved for combined progress calculations")
    
    # Print summary
    print("\n" + "="*50)
    print("MIGRATION SUMMARY")
    print("="*50)
    print(f"Total files processed: {final_stats['total_files']}")
    print(f"Files in old pool ({old_pool}): {final_stats['files_in_old_pool']}")
    print(f"Files already in new pool ({new_pool}): {final_stats['files_in_new_pool']}")
    print(f"Files in other pools: {final_stats['files_other_pool']}")
    print(f"Successfully migrated: {final_stats['migrated_files']}")
    print(f"Total bytes migrated: {final_stats['total_bytes_migrated']:,}")
    
    if args.dry_run:
        print(f"\nDry run completed. Re-run without --dry-run to perform actual migration.")
    else:
        print(f"\nMigration completed successfully!")

if __name__ == "__main__":
    main()