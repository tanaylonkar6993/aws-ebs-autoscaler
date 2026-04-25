#!/usr/bin/env python3
"""
disk_autoscaler.py

Mini disk autoscaler with Prometheus exporter.
Monitors disk utilization via psutil (statvfs under the hood),
enforces a cooldown between resizes, and exposes metrics on :8000/metrics.

Usage:
    python disk_autoscaler.py
    python disk_autoscaler.py --mounts / /data --threshold 80 --interval 30 --port 8000

Simulates the AWS resize call — replace _do_resize() with real ModifyVolume
calls when deploying against actual EBS volumes.
"""

import os
import time
import logging
import argparse
import threading
from dataclasses import dataclass, field
from typing import Optional

import psutil
from prometheus_client import start_http_server, Gauge, Counter, Histogram

# ── Logging ────────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("autoscaler")


# ── Prometheus metrics ─────────────────────────────────────────────────────────
#
# All metrics are labelled by mount_point so a single Grafana panel
# can show every filesystem on one graph.

DISK_UTIL_PCT = Gauge(
    "disk_utilization_percent",
    "Current disk utilization as a percentage",
    ["mount_point"],
)
DISK_TOTAL_BYTES = Gauge(
    "disk_total_bytes",
    "Total disk size in bytes",
    ["mount_point"],
)
DISK_USED_BYTES = Gauge(
    "disk_used_bytes",
    "Used disk space in bytes",
    ["mount_point"],
)
DISK_AVAIL_BYTES = Gauge(
    "disk_available_bytes",
    "Available disk space in bytes (excludes root-reserved)",
    ["mount_point"],
)
INODE_UTIL_PCT = Gauge(
    "inode_utilization_percent",
    "Current inode utilization as a percentage",
    ["mount_point"],
)
RESIZE_TOTAL = Counter(
    "disk_resize_total",
    "Number of resize operations triggered (simulated or real)",
    ["mount_point", "reason"],
)
RESIZE_SKIPPED_TOTAL = Counter(
    "disk_resize_skipped_total",
    "Number of resize operations skipped due to cooldown or policy",
    ["mount_point", "reason"],
)
LAST_RESIZE_TIMESTAMP = Gauge(
    "disk_last_resize_timestamp_seconds",
    "Unix timestamp of the last resize for this mount point",
    ["mount_point"],
)
POLL_DURATION = Histogram(
    "disk_poll_duration_seconds",
    "Time taken for one full poll cycle across all mount points",
)


# ── Data classes ───────────────────────────────────────────────────────────────

@dataclass
class DiskSnapshot:
    """
    Parsed result of one statvfs() call on a mount point.

    psutil.disk_usage() wraps os.statvfs() and does the byte math.
    We call os.statvfs() directly so we can also read inode counts,
    which psutil.disk_usage() doesn't expose.

    Key distinction:
      f_bfree  = all free blocks including root-reserved 5%
      f_bavail = free blocks available to non-root processes  ← use this
    """
    mount_point: str
    fs_type: str
    total_bytes: int
    used_bytes: int
    avail_bytes: int          # f_bavail * f_frsize — what non-root can use
    utilization_pct: float    # used / total * 100
    total_inodes: int
    free_inodes: int
    inode_util_pct: float
    timestamp: float = field(default_factory=time.time)

    @classmethod
    def capture(cls, mount_point: str) -> "DiskSnapshot":
        """
        Calls os.statvfs() directly to show the raw kernel data,
        then uses psutil.disk_usage() for the byte values (same result,
        less arithmetic).
        """
        # --- raw statvfs so we can log it ---
        sv = os.statvfs(mount_point)
        # sv.f_frsize = fundamental block size (use for byte math)
        # sv.f_blocks = total blocks
        # sv.f_bfree  = free blocks (includes root-reserved)
        # sv.f_bavail = free blocks for non-root users
        total_inodes = sv.f_files
        free_inodes  = sv.f_ffree
        inode_util   = (
            (total_inodes - free_inodes) / total_inodes * 100
            if total_inodes > 0 else 0.0
        )

        # --- psutil for byte values (wraps the same call) ---
        usage = psutil.disk_usage(mount_point)

        # --- filesystem type ---
        fs_type = "unknown"
        for part in psutil.disk_partitions(all=False):
            if part.mountpoint == mount_point:
                fs_type = part.fstype
                break

        return cls(
            mount_point=mount_point,
            fs_type=fs_type,
            total_bytes=usage.total,
            used_bytes=usage.used,
            avail_bytes=usage.free,   # psutil.free = f_bavail-based
            utilization_pct=usage.percent,
            total_inodes=total_inodes,
            free_inodes=free_inodes,
            inode_util_pct=inode_util,
        )

    def recommended_size_bytes(self, target_util_pct: float = 70.0) -> int:
        """
        Target size that puts current usage at target_util_pct%.
        Ceiling to the next full GB — AWS rounds to GB anyway.

        Formula:  new_size = used_bytes / (target_util / 100)
        """
        GB = 1024 ** 3
        raw = self.used_bytes / (target_util_pct / 100)
        return int((raw // GB + 1) * GB)   # ceil to next GB

    #Perform string formatting here
    def __str__(self) -> str:
        def fmt(b):
            for u in ("B","KB","MB","GB","TB"):
                if b < 1024: return f"{b:.1f}{u}"
                b /= 1024
        return (
            f"{self.mount_point} ({self.fs_type}) | "
            f"{fmt(self.used_bytes)} / {fmt(self.total_bytes)} "
            f"= {self.utilization_pct:.1f}%  "
            f"inodes: {self.inode_util_pct:.1f}%"
        )


@dataclass
class ResizeRecord:
    """Tracks the last resize for a mount point."""
    mount_point: str
    resized_at: float
    from_bytes: int
    to_bytes: int


# ── Cooldown store ─────────────────────────────────────────────────────────────

class CooldownStore:
    """
    In-memory cooldown tracker.
    In production: back this with DynamoDB or Redis so it's shared
    across orchestrator shards and survives restarts.
    """

    def __init__(self, cooldown_seconds: int):
        self._records: dict[str, ResizeRecord] = {}
        self.cooldown_seconds = cooldown_seconds

    def is_cooling_down(self, mount: str) -> bool:
        rec = self._records.get(mount)
        if rec is None:
            return False
        return (time.time() - rec.resized_at) < self.cooldown_seconds

    def remaining_seconds(self, mount: str) -> float:
        rec = self._records.get(mount)
        if rec is None:
            return 0.0
        return max(0.0, self.cooldown_seconds - (time.time() - rec.resized_at))

    def record(self, mount: str, from_bytes: int, to_bytes: int):
        self._records[mount] = ResizeRecord(
            mount_point=mount,
            resized_at=time.time(),
            from_bytes=from_bytes,
            to_bytes=to_bytes,
        )
        LAST_RESIZE_TIMESTAMP.labels(mount_point=mount).set(time.time())

    def last_record(self, mount: str) -> Optional[ResizeRecord]:
        return self._records.get(mount)


# ── Resize action ──────────────────────────────────────────────────────────────

def _do_resize(snapshot: DiskSnapshot, new_size_bytes: int, dry_run: bool = True):
    """
    This is where you'd call:
        boto3.client('ec2').modify_volume(VolumeId=vol_id, Size=new_size_gb)
    followed by:
        subprocess.run(['growpart', device, '1'])
        subprocess.run(['resize2fs', device])   # or xfs_growfs for XFS

    For now it simulates the operation and logs what it would do.
    """
    GB = 1024 ** 3
    current_gb = snapshot.total_bytes / GB
    target_gb  = new_size_bytes / GB
    delta_gb   = target_gb - current_gb

    if dry_run:
        log.info(
            f"[SIMULATED RESIZE] {snapshot.mount_point} | "
            f"{current_gb:.0f} GB → {target_gb:.0f} GB (+{delta_gb:.0f} GB) | "
            f"Would call: aws ec2 modify-volume --size {target_gb:.0f} | "
            f"Then: growpart + resize2fs"
        )
    else:
        # Real implementation would go here:
        # vol_id = get_volume_id_for_mount(snapshot.mount_point)
        # ec2.modify_volume(VolumeId=vol_id, Size=int(target_gb))
        # wait_for_modification(vol_id)
        # run_os_commands(snapshot.mount_point, snapshot.fs_type)
        raise NotImplementedError("Real resize not implemented in mini version")

""" 
Actual production sequence
# 1. AWS expands the block device (boto3 call)
aws ec2 modify-volume --volume-id vol-xxx --size 200

# 2. Wait for modification to complete (takes 1-10 min)
aws ec2 describe-volumes-modifications --volume-id vol-xxx

# 3. Confirm kernel sees the new size
lsblk

# 4. Expand the partition
sudo growpart /dev/xvda 1

# 5a. If ext4
sudo resize2fs /dev/xvda1

# 5b. If XFS
sudo xfs_growfs /

# 6. Verify
df -h /
"""

# ── Core autoscaler ────────────────────────────────────────────────────────────

class DiskAutoscaler:
    """
    Polls mount points, evaluates policy, triggers resizes.

    Sustained threshold: only fires a resize after `sustained_polls`
    consecutive polls above threshold — prevents false alarms from
    transient log bursts.
    """

    def __init__(
        self,
        mount_points: list[str],
        threshold_pct: float      = 75.0,
        target_util_pct: float    = 70.0,
        poll_interval_secs: int   = 30,
        sustained_polls: int      = 3,
        cooldown_seconds: int     = 21600,   # 6 hours (AWS limit)
        dry_run: bool             = True,
    ):
        self.mount_points      = mount_points
        self.threshold_pct     = threshold_pct
        self.target_util_pct   = target_util_pct
        self.poll_interval     = poll_interval_secs
        self.sustained_polls   = sustained_polls
        self.dry_run           = dry_run

        self.cooldown = CooldownStore(cooldown_seconds)

        # Consecutive polls above threshold per mount — for sustained check
        self._above_count: dict[str, int] = {m: 0 for m in mount_points}

    def poll_once(self) -> list[DiskSnapshot]:
        """Single poll cycle. Returns snapshots that triggered a resize."""
        triggered = []

        with POLL_DURATION.time():
            for mount in self.mount_points:
                try:
                    snap = DiskSnapshot.capture(mount)
                    self._update_metrics(snap)
                    log.debug(str(snap))

                    if snap.utilization_pct >= self.threshold_pct:
                        self._above_count[mount] += 1
                        log.info(
                            f"{mount}: {snap.utilization_pct:.1f}% ≥ threshold {self.threshold_pct}% "
                            f"[{self._above_count[mount]}/{self.sustained_polls} sustained polls]"
                        )

                        if self._above_count[mount] >= self.sustained_polls:
                            fired = self._evaluate_and_resize(snap)
                            if fired:
                                triggered.append(snap)
                            self._above_count[mount] = 0   # reset after evaluation
                    else:
                        if self._above_count[mount] > 0:
                            log.info(f"{mount}: dropped below threshold, resetting counter")
                        self._above_count[mount] = 0

                except (PermissionError, FileNotFoundError, OSError) as e:
                    log.error(f"Cannot stat {mount}: {e}")

        return triggered

    def _evaluate_and_resize(self, snap: DiskSnapshot) -> bool:
        """Policy checks then resize. Returns True if resize was triggered."""
        mount = snap.mount_point

        # ── Policy check 1: cooldown ──────────────────────────────────────
        if self.cooldown.is_cooling_down(mount):
            remaining_h = self.cooldown.remaining_seconds(mount) / 3600
            log.info(
                f"[SKIP] {mount}: cooldown active, "
                f"{remaining_h:.1f}h remaining before next resize"
            )
            RESIZE_SKIPPED_TOTAL.labels(mount_point=mount, reason="cooldown").inc()
            return False

        # ── Policy check 2: is the target meaningfully larger? ────────────
        new_size = snap.recommended_size_bytes(self.target_util_pct)
        GB = 1024 ** 3
        if (new_size - snap.total_bytes) < GB:
            log.info(
                f"[SKIP] {mount}: recommended size {new_size/GB:.1f} GB is less "
                f"than 1 GB larger than current {snap.total_bytes/GB:.1f} GB"
            )
            RESIZE_SKIPPED_TOTAL.labels(mount_point=mount, reason="insufficient_delta").inc()
            return False

        # ── Resize approved ───────────────────────────────────────────────
        log.warning(
            f"[RESIZE] {mount}: {snap.utilization_pct:.1f}% utilization | "
            f"{snap.total_bytes/GB:.1f} GB → {new_size/GB:.1f} GB"
        )
        _do_resize(snap, new_size, dry_run=self.dry_run)
        self.cooldown.record(mount, snap.total_bytes, new_size)

        reason = "threshold_exceeded"
        RESIZE_TOTAL.labels(mount_point=mount, reason=reason).inc()
        return True

    def _update_metrics(self, snap: DiskSnapshot):
        """Push latest snapshot values into Prometheus gauges."""
        m = snap.mount_point
        DISK_UTIL_PCT.labels(mount_point=m).set(snap.utilization_pct)
        DISK_TOTAL_BYTES.labels(mount_point=m).set(snap.total_bytes)
        DISK_USED_BYTES.labels(mount_point=m).set(snap.used_bytes)
        DISK_AVAIL_BYTES.labels(mount_point=m).set(snap.avail_bytes)
        INODE_UTIL_PCT.labels(mount_point=m).set(snap.inode_util_pct)

    def run(self):
        """Blocking poll loop — runs until KeyboardInterrupt."""
        log.info(
            f"DiskAutoscaler started | mounts={self.mount_points} | "
            f"threshold={self.threshold_pct}% | target={self.target_util_pct}% | "
            f"interval={self.poll_interval}s | sustained={self.sustained_polls} polls | "
            f"dry_run={self.dry_run}"
        )
        try:
            while True:
                self.poll_once()
                time.sleep(self.poll_interval)
        except KeyboardInterrupt:
            log.info("Shutting down.")


# ── CLI entrypoint ─────────────────────────────────────────────────────────────

def parse_args():
    p = argparse.ArgumentParser(description="Mini disk autoscaler with Prometheus exporter")
    p.add_argument(
        "--mounts", nargs="+", default=["/"],
        help="Mount points to monitor (default: /)",
    )
    p.add_argument(
        "--threshold", type=float, default=75.0,
        help="Utilization %% that triggers resize evaluation (default: 75)",
    )
    p.add_argument(
        "--target", type=float, default=70.0,
        help="Target utilization %% after resize (default: 70)",
    )
    p.add_argument(
        "--interval", type=int, default=30,
        help="Poll interval in seconds (default: 30)",
    )
    p.add_argument(
        "--sustained", type=int, default=3,
        help="Consecutive polls above threshold before acting (default: 3)",
    )
    p.add_argument(
        "--cooldown", type=int, default=21600,
        help="Seconds between resizes on same mount (default: 21600 = 6h)",
    )
    p.add_argument(
        "--port", type=int, default=8000,
        help="Prometheus metrics port (default: 8000)",
    )
    p.add_argument(
        "--dry-run", action="store_true", default=True,
        help="Simulate resizes without calling AWS (default: True)",
    )
    p.add_argument(
        "--debug", action="store_true",
        help="Enable debug logging",
    )
    return p.parse_args()


def main():
    args = parse_args()

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    logging.getLogger("botocore").setLevel(logging.WARNING)
    logging.getLogger("boto3").setLevel(logging.WARNING)    

    # Validate mount points exist before starting
    for m in args.mounts:
        if not os.path.isdir(m):
            log.error(f"Mount point does not exist: {m}")
            raise SystemExit(1)

    # Start Prometheus HTTP server in background thread
    start_http_server(args.port)
    log.info(f"Prometheus metrics available at http://localhost:{args.port}/metrics")

    autoscaler = DiskAutoscaler(
        mount_points=args.mounts,
        threshold_pct=args.threshold,
        target_util_pct=args.target,
        poll_interval_secs=args.interval,
        sustained_polls=args.sustained,
        cooldown_seconds=args.cooldown,
        dry_run=args.dry_run,
    )

    autoscaler.run()


if __name__ == "__main__":
    main()
