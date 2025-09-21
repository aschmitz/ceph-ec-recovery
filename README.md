# Extended Ceph EC Recovery

This is a source release of code I used to recover from a misconfiguration leading to corrupted EC shards on a decently-sized (~250 TB raw) Ceph pool. It is forked from Ceph 17.2.7, which was the version I was running at the time I realized what the issue was. This code may not be particularly useful to anyone else, and certainly not as-is, but it documents one possible way of recovering from this situation.

If you find yourself in a similar situation, I would strongly recommend *not* running this code as-is, but instead looking through the commits after the fork and seeing what they are doing. It is plausible these changes (or equivalent ones) can be applied to the current version of Ceph you are running, which may let you (carefully!) recover data successfully.

***Under no circumstances* should you run this modified version of Ceph on your production Ceph OSDs.** Running any of this code is absolutely at your own risk. This code was designed to have deliberately modified behavior, and was only evaluated for reads, not for writes. A very small amount of attention was paid to not corrupting write behavior, but you should not assume it is safe.

Significant portions of this modification were created using Anthropic's Claude system in July 2025. It created several documentation files describing the intended behavior, but you should not consider those authoritative. Additionally, because this was an isolated read-only environment, I did not pay close attention to the correctness of any read-write checks: again, you use any of this code at your own risk, and should not use it on production OSDs backed by real data.

This repository was created to be archived, as I have no intention of maintaining this as a patchset against Ceph: it is provided only in the hope that it may be useful to someone else if they run into the same (or very similar) issues, but there is absolutely no support for it.

## The issue I experienced

I had configured Ceph to use Blaum-Roth coding for an erasure coded pool, and did not explicitly set the value of `w`. Blaum-Roth coding requires that the value of `w+1` must be a prime (see page 29 of the [Jerasure manual](https://github.com/ceph/jerasure/blob/de1739cc8483696506829b52e7fda4f6bb195e6a/Manual.pdf)). Although at one point Ceph developers [added a check for this](https://tracker.ceph.com/issues/6754), for [somewhat obscure backwards-compatibility reasons](https://github.com/ceph/ceph/pull/2556), Ceph has a default value for `w` of 7. (Notably, 7+1 = 8, which is not prime.)

Because I did not change the value of `w` from the default value, this resulted in problems in Blaum-Roth's encoding where some erasure coding shards were created that did not properly decode to the expected value, with moderately low probability. (I have not carefully studied the Blaum-Roth encoding to determine why this is true, but my impression is that using a non-prime `w+1` value can result in multiple possible solutions when decoding data.) While this error was uncommon (and therefore likely was not noticed [in some tests](https://tracker.ceph.com/issues/9572)), in a large enough dataset measuring in the dozens of terabytes, I experienced it thousands of times, corrupting separate checksums.

For completeness, the affected EC profile was:

~~~
# ceph osd erasure-code-profile get erasure_k4_m2
crush-device-class=hdd
crush-failure-domain=host
crush-root=default
k=4
m=2
packetsize=2048
plugin=jerasure
technique=blaum_roth
w=7
~~~

### Symptoms

Oddly enough, reading affected files using the Linux CephFS *kernel module* returned files with chunks of (apparently) garbage data without alerting the reading program to issues. However, using the CephFS *FUSE* client returned errors when attempting to read affected files. I have not dug into why the kernel module suppressed errors while CephFS surfaced them, but this caused some confusion because I did not immediately notice the corruption when copying some affected files.

The corruption in files was primarily apparent in large files (as they had a higher probability of containing an affected RADOS object), and checksumming sufficiently large files routinely failed. The failures were consistent: I would receive the same checksum each time, even though the data inside was incorrect. When I had files that were known to be good to compare to, chunks of data were apparently random, generally matching up with kilobyte boundaries. I did not investigate whether this occurred only on EC "packet" sizes, RADOS object sizes, or otherwise.

I found that by taking certain OSDs offline, I was able to trigger *different* read responses, often resulting in correct data. I suspect this happened by effectively taking offline incorrect EC shards. However, some sufficiently large files had objects that appeared to be affected by different sets of OSDs, meaning I couldn't read them directly. (In my CephFS use case, this meant that I had to recover the files by reading back all individual objects that could be read back without errors, turning off different sets of OSDs, retrying previously-failed objects, and repeating until all objects had been read successfully, then concatenating them into the targeted file. While I made scripts to do so, those scripts are not part of this repository because the work was significantly more manual.)

# The solution contained here

Because combining the data from different OSDs appeared to be working, and there were checksums within Ceph that appeared to detect corruption (at least when read via FUSE!), I decided that the best way to handle potentially-inconsistent reads was to:

1. Read all of the (available) EC shards for a given stripe of data.
2. Reassemble the object in each possible way (in my case, this meant "6 choose 4" = 15 possible arrangements), taking a checksum of each arrangement.
3. For the possible decodings that matched the stored checksum (if available), choose the most common decoding, and return it as the "real" value.

I had initially attempted to do this via `ceph-fuse`, but it turns out that the OSDs actually do EC reassembly, and clients do not (easily?) have the ability to read individual EC shards, so instead I decided I would create a modified OSD, not part of any CRUSH map or pool (so no "normal" reads or writes would be directed to it), but part of the Ceph cluster, and use it to read the shards and perform the algorithm above.

In my case, I had pools using `nvme` and `hdd` classes, so I created an OSD using an `ssd` class, which prevented it from being used by any pools.

This also required modifications to `ceph-fuse` and client libraries to allow directing reads at a specific OSD, so I could read exclusively from the modified OSD. After that, it was a "simple" matter of reading all files from the old pool and copying them to a newly-created pool using a different encoding method (Ceph does not appear to have built-in tooling for doing this, although it is likely a fairly rare operation and is subject to race conditions under normal operation). For CephFS, I set the new erasure coding pool on a "high-level" directory and verified any subdirectories had not been explicitly set to the old erasure coding pool, ensuring that any newly-created files would end up on the new pool.

# Compilation and running

As my Ceph installation was running on Debian 12, I installed a separate Debian 12 VM for compiling the modified version of Ceph. In the process of doing this, I ran into some issues with Boost refusing to compile. You may need to apply the patches in `boost-1.73-py310.txt` to the downloaded copy of Boost when compiling.

Besides that, the usual "install_deps.sh", "do_cmake.sh", and ninja commands built a copy of Ceph that ran successfully. Copying the `build` directory to the host for my modified OSD under `/opt/ceph-test/build`, I ran the OSD as `LD_LIBRARY_PATH=/opt/ceph-test/build/lib:${LD_LIBRARY_PATH} CEPH_LIB=/opt/ceph-test/build/lib ./build/bin/ceph-osd --foreground --cluster ceph --id 4 --setuser ceph --setgroup ceph --conf /opt/ceph-test/ceph-debug.conf` (where my modified Ceph OSD used ID 4).

(My `ceph-debug.conf` simply specified the fsid, mon_host values, and then `osd_ec_enhanced_validation = true` .)

The FUSE client was then run using `LD_LIBRARY_PATH=/opt/ceph-test/build/lib:${LD_LIBRARY_PATH} ./ceph-fuse --target-osd 4 /mnt/test` (again, where my modified Ceph OSD used ID 4).

After that, I ran `python3 recovery-scripts/migrate_cephfs_files.py --threads=8 --skip-verification /mnt/test/bulk cephfs_data_bulk cephfs_data_bulk_reed` to migrate data from the `cephfs_data_bulk` pool (the broken Blaum-Roth pool) to `cephfs_data_bulk_reed` (a newly-created Reed-Solomon pool).

# Migration scripts

As described above, there is a script, `recovery-scripts/migrate_cephfs_pool.py` that recursively verifies which pools (if any) are set for a given CephFS mountpoint, and changes any pools from the old pool to the new pool (while not touching other existing pools if they are specified, or any unset pool settings). This was primarily used to verify that I had not explicitly set the old pool on any directories I had forgotten about. While changing the pool specified for a directory affects *newly-created* files, it does not move existing files, so that must be done separately.

The `recovery-scripts/migrate_cephfs_files.py` script uses multiple threads to read files from the old pool under the specified directory, and recreate them (presumably on the new pool, assuming you've specified it as the default for new files). In my case, I found eight threads to be roughly optimal for total throughput, although you may wish to modify this number. By default, the script will read back both written files and ensure they have the same checksums: after you have convinced yourself that the script is operating successfully, it is obviously faster to disable this verification.

Because the file migration script simply reads back existing files while writing them to new files in the same directory and then atomically swaps the new file over the old one, it should not result in any time during which the file can't be *read*. However, for the same reason, if another process attempts to write to the file while it is being migrated, the script will not detect this, and will instead overwrite any changes that have been made. As a result, I stopped various processes that might be working with data and migrated those directories individually (using the same script) and restarted those processes, rather than stopping all work using the CephFS mountpoint on that pool.

The file migration script is "smart" enough to only migrate files that are on the old pool, so it is safe to re-run it, or run it on higher-level directories after some subdirectories have been migrated separately. (However, because it must check each file, it may still take a very long time to run if there are many small files.)

Both migration scripts report their progress on a regular basis, and include a number of configuration options. Run them with `--help` or read their code to see what they do. Please note that these scripts were created via LLM, and therefore may have misleading or untested behavior: their core behavior was tested and works, but the code is not necessarily clean or a good building point for more complex behavior.
