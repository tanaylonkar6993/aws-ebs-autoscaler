#!/usr/bin/env python3
"""
disk_autoscaler_v2.py

Upgraded disk autoscaler with:
  - Real boto3 ModifyVolume call (DryRun=True by default — costs $0)
  - DynamoDB-backed cooldown store (survives restarts, shared across shards)
  - get_volume_id_for_mount() maps mount → EBS volume ID

Local development:
    docker run -p 8001:8000 amazon/dynamodb-local   # free, offline DynamoDB
    python disk_autoscaler_v2.py --mounts / --threshold 1 --sustained 1 --debug

Against real AWS (one-time test):
    python disk_autoscaler_v2.py --mounts / --threshold 1 --sustained 1 \
        --no-dry-run --dynamodb-endpoint ""  --debug
"""

import os
import time
import json
import logging
import argparse
import subprocess
from dataclasses import dataclass, field
from typing import Optional

import psutil
import boto3
import botocore.exceptions
from prometheus_client import start_http_server, Gauge, Counter, Histogram

# ── Logging ────────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("autoscaler")


# ── Prometheus metrics ─────────────────────────────────────────────────────────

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

    Key distinction:
      f_bfree  = all free blocks including root-reserved 5%
      f_bavail = free blocks available to non-root processes  ← use this
    """
    mount_point: str
    fs_type: str
    total_bytes: int
    used_bytes: int
    avail_bytes: int
    utilization_pct: float
    total_inodes: int
    free_inodes: int
    inode_util_pct: float
    timestamp: float = field(default_factory=time.time)

    @classmethod
    def capture(cls, mount_point: str) -> "DiskSnapshot":
        sv = os.statvfs(mount_point)
        total_inodes = sv.f_files
        free_inodes  = sv.f_ffree
        inode_util   = (
            (total_inodes - free_inodes) / total_inodes * 100
            if total_inodes > 0 else 0.0
        )
        usage   = psutil.disk_usage(mount_point)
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
            avail_bytes=usage.free,
            utilization_pct=usage.percent,
            total_inodes=total_inodes,
            free_inodes=free_inodes,
            inode_util_pct=inode_util,
        )

    def recommended_size_bytes(self, target_util_pct: float = 70.0) -> int:
        GB  = 1024 ** 3
        raw = self.used_bytes / (target_util_pct / 100)
        return int((raw // GB + 1) * GB)

    def __str__(self) -> str:
        def fmt(b):
            for u in ("B", "KB", "MB", "GB", "TB"):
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
    mount_point: str
    resized_at: float
    from_bytes: int
    to_bytes: int


# ── NEW: DynamoDB-backed cooldown store ────────────────────────────────────────

class DynamoDBCooldownStore:
    """
    Cooldown state persisted in DynamoDB.

    Survives process restarts. Safe across multiple orchestrator replicas
    because DynamoDB is the single source of truth — no in-memory race.

    Table schema:
        PK  mount_point  (String)   — e.g. "/"
        resized_at       (Number)   — unix timestamp
        from_bytes       (Number)
        to_bytes         (Number)

    For local dev:  point endpoint_url at DynamoDB Local (localhost:8001).
    For production: remove endpoint_url entirely — boto3 uses real AWS.
    """

    TABLE_NAME = "disk_autoscaler_cooldowns"

    def __init__(self, cooldown_seconds: int, endpoint_url: Optional[str] = None,
                 region: str = "ap-south-1"):
        self.cooldown_seconds = cooldown_seconds

        # endpoint_url=None → real AWS
        # endpoint_url="http://localhost:8001" → DynamoDB Local
        kwargs = dict(region_name=region)
        if endpoint_url:
            kwargs["endpoint_url"] = endpoint_url

        self._ddb = boto3.resource("dynamodb", **kwargs)
        self._table = self._ensure_table()

    def _ensure_table(self):
        """
        Create the table if it doesn't exist.
        In production you'd provision this via Terraform instead.
        """
        try:
            table = self._ddb.create_table(
                TableName=self.TABLE_NAME,
                KeySchema=[
                    {"AttributeName": "mount_point", "KeyType": "HASH"},
                ],
                AttributeDefinitions=[
                    {"AttributeName": "mount_point", "AttributeType": "S"},
                ],
                BillingMode="PAY_PER_REQUEST",   # no capacity planning needed
            )
            table.wait_until_exists()
            log.info(f"DynamoDB table '{self.TABLE_NAME}' created")
        except self._ddb.meta.client.exceptions.ResourceInUseException:
            # Table already exists — that's fine
            table = self._ddb.Table(self.TABLE_NAME)
            log.info(f"DynamoDB table '{self.TABLE_NAME}' already exists, reusing")
        return table

    def is_cooling_down(self, mount: str) -> bool:
        rec = self._get(mount)
        if rec is None:
            return False
        return (time.time() - rec.resized_at) < self.cooldown_seconds

    def remaining_seconds(self, mount: str) -> float:
        rec = self._get(mount)
        if rec is None:
            return 0.0
        return max(0.0, self.cooldown_seconds - (time.time() - rec.resized_at))

    def record(self, mount: str, from_bytes: int, to_bytes: int):
        now = time.time()
        # DynamoDB stores numbers as Decimal — use int/float directly with boto3
        self._table.put_item(Item={
            "mount_point": mount,
            "resized_at":  int(now),
            "from_bytes":  from_bytes,
            "to_bytes":    to_bytes,
        })
        LAST_RESIZE_TIMESTAMP.labels(mount_point=mount).set(now)
        log.info(f"[DYNAMODB] Recorded cooldown for {mount}")

    def _get(self, mount: str) -> Optional[ResizeRecord]:
        resp = self._table.get_item(Key={"mount_point": mount})
        item = resp.get("Item")
        if item is None:
            return None
        return ResizeRecord(
            mount_point=item["mount_point"],
            resized_at=float(item["resized_at"]),
            from_bytes=int(item["from_bytes"]),
            to_bytes=int(item["to_bytes"]),
        )

    def last_record(self, mount: str) -> Optional[ResizeRecord]:
        return self._get(mount)


# ── NEW: map mount point → EBS volume ID ──────────────────────────────────────

def get_volume_id_for_mount(mount_point: str, region: str = "ap-south-1") -> str:
    """
    Resolves a mount point like '/' to an EBS volume ID like 'vol-0abc123def456'.

    How it works (three steps):
      1. lsblk -J  → finds which block device backs this mount point (e.g. /dev/xvda1)
      2. Strip partition suffix  → /dev/xvda1 → xvda
      3. EC2 instance metadata → maps device name to EBS volume ID

    Requires the EC2 instance to have the IMDSv2 metadata service reachable,
    which is standard on all AWS EC2 instances.

    Raises:
        RuntimeError  if mount is not found, device is not EBS, or metadata unavailable
    """

    # ── Step 1: find block device for this mount via lsblk ────────────────
    try:
        out = subprocess.check_output(
            ["lsblk", "--json", "--output", "NAME,MOUNTPOINT"],
            text=True,
        )
        tree = json.loads(out)
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        raise RuntimeError(f"lsblk failed: {e}")

    device_name = None

    def _search(nodes):
        for node in nodes:
            if node.get("mountpoint") == mount_point:
                return node["name"]
            children = node.get("children", [])
            found = _search(children)
            if found:
                return found
        return None

    device_name = _search(tree.get("blockdevices", []))
    if not device_name:
        raise RuntimeError(f"No block device found for mount point: {mount_point}")

    # device_name is e.g. "xvda1" — strip partition digit to get disk name
    disk_name = device_name.rstrip("0123456789")   # xvda1 → xvda
    log.debug(f"Mount {mount_point} → device /dev/{disk_name}")

    # ── Step 2: EC2 instance metadata → volume ID ─────────────────────────
    # IMDSv2 requires a session token first (security best practice since 2020)
    import urllib.request

    def _metadata(path: str) -> str:
        token_req = urllib.request.Request(
            "http://169.254.169.254/latest/api/token",
            headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"},
            method="PUT",
        )
        token = urllib.request.urlopen(token_req, timeout=2).read().decode()

        req = urllib.request.Request(
            f"http://169.254.169.254/latest/meta-data/{path}",
            headers={"X-aws-ec2-metadata-token": token},
        )
        return urllib.request.urlopen(req, timeout=2).read().decode()

    try:
        # The metadata path maps device name → volume ID
        # e.g. /dev/xvda → vol-0abc123
        volume_id = _metadata(f"block-device-mapping/ebs/{disk_name}")
        return volume_id.strip()
    except Exception as e:
        raise RuntimeError(
            f"EC2 metadata unreachable — are you running on an EC2 instance? ({e})"
        )


# ── NEW: real boto3 resize ─────────────────────────────────────────────────────

def _do_resize(
    snapshot: DiskSnapshot,
    new_size_bytes: int,
    dry_run: bool = True,
    region: str = "ap-south-1",
):
    """
    Calls AWS ModifyVolume to expand an EBS volume, then runs OS-level commands
    to make the filesystem aware of the new space.

    With dry_run=True:
        boto3 sends the request with DryRun=True — AWS validates your IAM
        permissions and the API call, then returns a DryRunOperation error.
        We catch that and treat it as success. Costs $0.

    With dry_run=False (real EC2 only):
        Actually expands the volume. Runs growpart + resize2fs/xfs_growfs.
    """
    GB          = 1024 ** 3
    current_gb  = snapshot.total_bytes / GB
    target_gb   = int(new_size_bytes / GB)   # AWS requires integer GB

    ec2 = boto3.client("ec2", region_name=region)

    try:
        volume_id = get_volume_id_for_mount(snapshot.mount_point, region)
    except RuntimeError as e:
        log.error(f"Cannot resolve volume ID for {snapshot.mount_point}: {e}")
        log.error("Are you running on an EC2 instance with an attached EBS volume?")
        return

    log.info(
        f"[RESIZE] {snapshot.mount_point} | volume={volume_id} | "
        f"{current_gb:.0f} GB → {target_gb} GB"
    )

    try:
        ec2.modify_volume(
            VolumeId=volume_id,
            Size=target_gb,
            DryRun=dry_run,   # True = validate only, no actual change
        )
        # If dry_run=False, we reach here — modification in progress
        log.warning(
            f"[AWS] ModifyVolume submitted for {volume_id}. "
            f"Waiting for modification to complete (may take several minutes)..."
        )
        _wait_for_modification(ec2, volume_id)
        _run_os_resize(snapshot.mount_point, snapshot.fs_type)

    except ec2.exceptions.ClientError as e:
        error_code = e.response["Error"]["Code"]

        if error_code == "DryRunOperation":
            # This is the EXPECTED response when dry_run=True
            # It means: "your IAM permissions are correct, call would have succeeded"
            log.info(
                f"[DRY RUN OK] boto3 validated — IAM permissions correct. "
                f"ModifyVolume would resize {volume_id} to {target_gb} GB. "
                f"Run with --no-dry-run on a real EC2 instance to execute."
            )
        elif error_code == "UnauthorizedOperation":
            log.error(
                f"[IAM ERROR] Missing ec2:ModifyVolume permission. "
                f"Attach the correct IAM policy to this instance's role."
            )
        else:
            log.error(f"[AWS ERROR] Unexpected error: {e}")


def _wait_for_modification(ec2_client, volume_id: str, timeout_secs: int = 600):
    """
    Polls DescribeVolumesModifications until the modification state is 'completed'.
    AWS typically takes 1–10 minutes depending on volume size.
    """
    deadline = time.time() + timeout_secs
    while time.time() < deadline:
        resp  = ec2_client.describe_volumes_modifications(VolumeIds=[volume_id])
        mods  = resp.get("VolumesModifications", [])
        if not mods:
            log.warning("No modification found — may have completed instantly")
            return
        state = mods[0]["ModificationState"]
        log.info(f"[AWS] Volume {volume_id} modification state: {state}")
        if state == "completed":
            return
        if state == "failed":
            raise RuntimeError(f"ModifyVolume failed for {volume_id}")
        time.sleep(15)
    raise TimeoutError(f"ModifyVolume did not complete within {timeout_secs}s")


def _run_os_resize(mount_point: str, fs_type: str):
    """
    After AWS expands the block device, the OS filesystem needs to be told
    to use the new space. Two steps:
      1. growpart  — expands the partition table entry
      2. resize2fs (ext4) or xfs_growfs (XFS) — expands the filesystem

    Both commands are idempotent — safe to re-run on already-expanded filesystem.
    """
    log.info(f"[OS] Expanding filesystem at {mount_point} (type: {fs_type})")

    # Expand the partition — growpart needs the disk and partition number separately
    # e.g. growpart /dev/xvda 1
    # We derive these from lsblk again
    try:
        out = subprocess.check_output(
            ["lsblk", "--json", "--output", "NAME,MOUNTPOINT,PKNAME"],
            text=True,
        )
        tree = json.loads(out)

        device = part_num = None
        for bd in tree.get("blockdevices", []):
            for child in bd.get("children", []):
                if child.get("mountpoint") == mount_point:
                    device  = f"/dev/{bd['name']}"    # e.g. /dev/xvda
                    part_num = child["name"][-1]       # e.g. "1" from xvda1
                    break

        if device and part_num:
            subprocess.run(["growpart", device, part_num], check=True)
            log.info(f"[OS] growpart done: {device} partition {part_num}")

    except subprocess.CalledProcessError as e:
        log.warning(f"[OS] growpart returned non-zero (may already be expanded): {e}")

    # Expand the filesystem
    try:
        if "xfs" in fs_type.lower():
            subprocess.run(["xfs_growfs", mount_point], check=True)
            log.info(f"[OS] xfs_growfs done on {mount_point}")
        else:
            # Default to resize2fs for ext2/ext3/ext4
            subprocess.run(["resize2fs", f"/dev/{mount_point}"], check=True)
            log.info(f"[OS] resize2fs done on {mount_point}")
    except subprocess.CalledProcessError as e:
        log.error(f"[OS] Filesystem resize failed: {e}")


# ── Core autoscaler ────────────────────────────────────────────────────────────

class DiskAutoscaler:
    """
    Polls mount points, evaluates policy, triggers resizes.
    Now uses DynamoDBCooldownStore instead of in-memory CooldownStore.
    """

    def __init__(
        self,
        mount_points: list,
        threshold_pct: float    = 75.0,
        target_util_pct: float  = 70.0,
        poll_interval_secs: int = 30,
        sustained_polls: int    = 3,
        cooldown_seconds: int   = 21600,
        dry_run: bool           = True,
        dynamodb_endpoint: str  = "http://localhost:8001",  # None = real AWS
        region: str             = "ap-south-1",
    ):
        self.mount_points    = mount_points
        self.threshold_pct   = threshold_pct
        self.target_util_pct = target_util_pct
        self.poll_interval   = poll_interval_secs
        self.sustained_polls = sustained_polls
        self.dry_run         = dry_run
        self.region          = region

        # DynamoDB-backed cooldown — survives restarts
        self.cooldown = DynamoDBCooldownStore(
            cooldown_seconds=cooldown_seconds,
            endpoint_url=dynamodb_endpoint,
            region=region,
        )

        self._above_count: dict = {m: 0 for m in mount_points}

    def poll_once(self) -> list:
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
                            f"{mount}: {snap.utilization_pct:.1f}% ≥ threshold "
                            f"{self.threshold_pct}% "
                            f"[{self._above_count[mount]}/{self.sustained_polls} sustained]"
                        )
                        if self._above_count[mount] >= self.sustained_polls:
                            fired = self._evaluate_and_resize(snap)
                            if fired:
                                triggered.append(snap)
                            self._above_count[mount] = 0
                    else:
                        if self._above_count[mount] > 0:
                            log.info(f"{mount}: dropped below threshold, resetting counter")
                        self._above_count[mount] = 0

                except (PermissionError, FileNotFoundError, OSError) as e:
                    log.error(f"Cannot stat {mount}: {e}")
        return triggered

    def _evaluate_and_resize(self, snap: DiskSnapshot) -> bool:
        mount = snap.mount_point

        if self.cooldown.is_cooling_down(mount):
            remaining_h = self.cooldown.remaining_seconds(mount) / 3600
            log.info(
                f"[SKIP] {mount}: cooldown active, "
                f"{remaining_h:.1f}h remaining"
            )
            RESIZE_SKIPPED_TOTAL.labels(mount_point=mount, reason="cooldown").inc()
            return False

        new_size = snap.recommended_size_bytes(self.target_util_pct)
        GB = 1024 ** 3
        if (new_size - snap.total_bytes) < GB:
            log.info(
                f"[SKIP] {mount}: delta < 1 GB, not worth resizing "
                f"({snap.total_bytes/GB:.1f} → {new_size/GB:.1f} GB)"
            )
            RESIZE_SKIPPED_TOTAL.labels(mount_point=mount, reason="insufficient_delta").inc()
            return False

        log.warning(
            f"[RESIZE] {mount}: {snap.utilization_pct:.1f}% | "
            f"{snap.total_bytes/GB:.1f} GB → {new_size/GB:.1f} GB"
        )
        _do_resize(snap, new_size, dry_run=self.dry_run, region=self.region)
        self.cooldown.record(mount, snap.total_bytes, new_size)
        RESIZE_TOTAL.labels(mount_point=mount, reason="threshold_exceeded").inc()
        return True

    def _update_metrics(self, snap: DiskSnapshot):
        m = snap.mount_point
        DISK_UTIL_PCT.labels(mount_point=m).set(snap.utilization_pct)
        DISK_TOTAL_BYTES.labels(mount_point=m).set(snap.total_bytes)
        DISK_USED_BYTES.labels(mount_point=m).set(snap.used_bytes)
        DISK_AVAIL_BYTES.labels(mount_point=m).set(snap.avail_bytes)
        INODE_UTIL_PCT.labels(mount_point=m).set(snap.inode_util_pct)

    def run(self):
        log.info(
            f"DiskAutoscaler v2 started | mounts={self.mount_points} | "
            f"threshold={self.threshold_pct}% | dry_run={self.dry_run} | "
            f"cooldown_store=dynamodb"
        )
        try:
            while True:
                self.poll_once()
                time.sleep(self.poll_interval)
        except KeyboardInterrupt:
            log.info("Shutting down.")


# ── CLI ────────────────────────────────────────────────────────────────────────

def parse_args():
    p = argparse.ArgumentParser(description="Disk autoscaler v2 — boto3 + DynamoDB")
    p.add_argument("--mounts",    nargs="+", default=["/"])
    p.add_argument("--threshold", type=float, default=75.0)
    p.add_argument("--target",    type=float, default=70.0)
    p.add_argument("--interval",  type=int,   default=30)
    p.add_argument("--sustained", type=int,   default=3)
    p.add_argument("--cooldown",  type=int,   default=21600)
    p.add_argument("--port",      type=int,   default=8000)
    p.add_argument("--region",    type=str,   default="ap-south-1")
    p.add_argument(
        "--dynamodb-endpoint", type=str, default="http://localhost:8001",
        help="DynamoDB endpoint URL. Use 'http://localhost:8001' for local, "
             "empty string for real AWS (default: local)",
    )
    p.add_argument(
        "--no-dry-run", action="store_true", default=False,
        help="Actually call AWS ModifyVolume (only on real EC2). Default is dry-run.",
    )
    p.add_argument("--debug", action="store_true")
    return p.parse_args()


def main():
    args = parse_args()

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    for m in args.mounts:
        if not os.path.isdir(m):
            log.error(f"Mount point does not exist: {m}")
            raise SystemExit(1)

    start_http_server(args.port)
    log.info(f"Prometheus metrics → http://localhost:{args.port}/metrics")

    autoscaler = DiskAutoscaler(
        mount_points=args.mounts,
        threshold_pct=args.threshold,
        target_util_pct=args.target,
        poll_interval_secs=args.interval,
        sustained_polls=args.sustained,
        cooldown_seconds=args.cooldown,
        dry_run=not args.no_dry_run,
        dynamodb_endpoint=args.dynamodb_endpoint or None,
        region=args.region,
    )

    autoscaler.run()


if __name__ == "__main__":
    main()
