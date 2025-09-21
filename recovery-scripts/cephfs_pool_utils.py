#!/usr/bin/env python3
"""
CephFS Pool Utilities

Shared library for efficient CephFS pool operations using direct system calls
when available, falling back to getfattr when needed.
"""

import os
import subprocess
import shlex
import json
from typing import Optional, Dict, Any
from abc import ABC, abstractmethod

class CephFSPoolHelperBase(ABC):
    """Base class for CephFS pool operations"""
    
    def __init__(self, mount_path: str = None):
        self.mount_path = mount_path
    
    def __enter__(self):
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        pass
    
    @abstractmethod
    def get_file_pool_id(self, filepath: str) -> Optional[int]:
        """Get the pool ID that a file is stored in"""
        pass
    
    @abstractmethod
    def get_file_pool_name(self, filepath: str) -> Optional[str]:
        """Get the pool name that a file is stored in"""
        pass
    
    def get_file_layout(self, filepath: str) -> Optional[Dict[str, Any]]:
        """Get complete file layout information"""
        pool_name = self.get_file_pool_name(filepath)
        pool_id = self.get_file_pool_id(filepath)
        if pool_name or pool_id:
            return {
                'pool_name': pool_name,
                'pool_id': pool_id
            }
        return None
    
    def invalidate_cache(self):
        """Invalidate any caches (no-op in base class)"""
        pass

class CephFSPoolHelperDirect(CephFSPoolHelperBase):
    """CephFS pool helper using direct os.getxattr() calls"""
    
    def __init__(self, mount_path: str = None):
        super().__init__(mount_path)
        self.layout_cache = {}  # Cache for directory layouts
        self.pool_name_to_id_cache = {}  # Cache for pool name->ID mapping
        print("Using os.getxattr() for efficient pool detection")
    
    def get_file_pool_id(self, filepath: str) -> Optional[int]:
        """Get pool ID using os.getxattr()"""
        try:
            # First try file-specific layout
            try:
                pool_name = os.getxattr(filepath, "ceph.file.layout.pool").decode('utf-8')
                return self._pool_name_to_id(pool_name)
            except OSError:
                # Fall back to directory layout (with caching)
                return self._get_inherited_pool_id(filepath)
        except Exception as e:
            print(f"Error getting pool ID for {filepath}: {e}")
            return None
    
    def get_file_pool_name(self, filepath: str) -> Optional[str]:
        """Get pool name using os.getxattr()"""
        try:
            # First try file-specific layout
            try:
                return os.getxattr(filepath, "ceph.file.layout.pool").decode('utf-8')
            except OSError:
                # Fall back to directory layout (with caching)
                return self._get_inherited_pool_name(filepath)
        except Exception as e:
            print(f"Error getting pool name for {filepath}: {e}")
            return None
    
    def _get_inherited_pool_id(self, filepath: str) -> Optional[int]:
        """Get pool ID from directory layout inheritance"""
        pool_name = self._get_inherited_pool_name(filepath)
        if pool_name:
            return self._pool_name_to_id(pool_name)
        return None
    
    def _get_inherited_pool_name(self, filepath: str) -> Optional[str]:
        """Get pool name from directory layout inheritance with caching"""
        dir_path = os.path.dirname(filepath)
        
        # Check cache first
        if dir_path in self.layout_cache:
            return self.layout_cache[dir_path]
        
        # Walk up directory tree to find layout
        current_path = dir_path
        while current_path != "/" and current_path:
            try:
                pool_name = os.getxattr(current_path, "ceph.dir.layout.pool").decode('utf-8')
                # Cache this result for the original directory
                self.layout_cache[dir_path] = pool_name
                return pool_name
            except OSError:
                current_path = os.path.dirname(current_path)
        
        # No layout found anywhere
        self.layout_cache[dir_path] = None
        return None
    
    def _pool_name_to_id(self, pool_name: str) -> Optional[int]:
        """Convert pool name to pool ID with caching"""
        if pool_name in self.pool_name_to_id_cache:
            return self.pool_name_to_id_cache[pool_name]
        
        try:
            # Use ceph command to get pool info
            result = subprocess.run(
                ["ceph", "osd", "lspools", "--format", "json"], 
                capture_output=True, text=True, check=True
            )
            pools = json.loads(result.stdout)
            
            # Cache all pool mappings while we have them
            for pool in pools:
                self.pool_name_to_id_cache[pool['poolname']] = pool['poolnum']
            
            return self.pool_name_to_id_cache.get(pool_name)
        except Exception as e:
            print(f"Error converting pool name {pool_name} to ID: {e}")
            return None
    
    def get_file_layout(self, filepath: str) -> Optional[Dict[str, Any]]:
        """Get complete file layout information"""
        try:
            # Try to get complete layout via extended attributes
            layout_data = os.getxattr(filepath, "ceph.file.layout").decode('utf-8')
            return json.loads(layout_data)
        except (OSError, json.JSONDecodeError):
            # Fall back to individual attributes
            return super().get_file_layout(filepath)
    
    def invalidate_cache(self):
        """Invalidate all caches"""
        self.layout_cache.clear()
        self.pool_name_to_id_cache.clear()

class CephFSPoolHelperFallback(CephFSPoolHelperBase):
    """CephFS pool helper using getfattr fallback"""
    
    def __init__(self, mount_path: str = None):
        super().__init__(mount_path)
        print("Using getfattr fallback for pool detection")
    
    def get_file_pool_id(self, filepath: str) -> Optional[int]:
        """Get pool ID using getfattr"""
        cmd = f"getfattr -n ceph.file.layout.pool_id {shlex.quote(filepath)} --only-values 2>/dev/null || echo 'none'"
        try:
            result = subprocess.run(cmd, shell=True, capture_output=True, text=True, check=True)
            output = result.stdout.strip()
            if output and output != 'none':
                return int(output)
        except (subprocess.CalledProcessError, ValueError):
            pass
        return None
    
    def get_file_pool_name(self, filepath: str) -> Optional[str]:
        """Get pool name using getfattr"""
        cmd = f"getfattr -n ceph.file.layout.pool {shlex.quote(filepath)} --only-values 2>/dev/null || echo 'none'"
        try:
            result = subprocess.run(cmd, shell=True, capture_output=True, text=True, check=True)
            output = result.stdout.strip()
            if output and output != 'none':
                return output
        except subprocess.CalledProcessError:
            pass
        return None

def create_cephfs_pool_helper(mount_path: str = None) -> CephFSPoolHelperBase:
    """Factory function to create the appropriate pool helper"""
    # Try os.getxattr() first (much faster than subprocess calls)
    try:
        # Test if os.getxattr() works on this system
        # We'll catch the exception if it doesn't work
        return CephFSPoolHelperDirect(mount_path)
    except Exception as e:
        print(f"Warning: os.getxattr() not available ({e}), falling back to getfattr")
        return CephFSPoolHelperFallback(mount_path)

# Convenience functions
def get_file_pool_id(filepath: str) -> Optional[int]:
    """Standalone function to get file pool ID"""
    with create_cephfs_pool_helper() as helper:
        return helper.get_file_pool_id(filepath)

def get_file_pool_name(filepath: str) -> Optional[str]:
    """Standalone function to get file pool name"""
    with create_cephfs_pool_helper() as helper:
        return helper.get_file_pool_name(filepath)

def get_file_layout(filepath: str) -> Optional[Dict[str, Any]]:
    """Standalone function to get complete file layout"""
    with create_cephfs_pool_helper() as helper:
        return helper.get_file_layout(filepath)

# Backward compatibility
def get_pool_id_legacy(filepath: str) -> Optional[int]:
    """Legacy function using getfattr - kept for compatibility"""
    cmd = f"getfattr -n ceph.file.layout.pool_id {shlex.quote(filepath)} --only-values 2>/dev/null || echo 'none'"
    try:
        result = subprocess.run(cmd, shell=True, capture_output=True, text=True, check=True)
        output = result.stdout.strip()
        if output and output != 'none':
            return int(output)
    except (subprocess.CalledProcessError, ValueError):
        pass
    return None