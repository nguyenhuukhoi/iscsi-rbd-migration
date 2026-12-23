"""Volume copy, cold path: destination volume, clone, brick attach, qemu-img convert + compare.

Ports create_dest_volume, copy_volume_props, attach_clone, drop_clone, copy_volume_cold and the
progress watcher of migrate-vm.sh.
"""
import os
import re
import sys
import threading
import time

from . import proc, progress
from .util import CommandFailed, Die, jq_alt, jqs, log
from .vmdef import dest_volume_name


# --- progress ---------------------------------------------------------------------------------
class Watcher:
    """Logs how far a long sequential read of a device has got, from the sectors-read counter in
    /sys/block/<dev>/stat (/dev/mapper names resolve to their dm-N). One line every 15 s."""

    def __init__(self, device, size_gb, label, volume=""):
        self.device, self.size, self.label = device, size_gb, label
        self.volume = volume  # 7.3: the source volume, named in the --progress-json events
        self.stop_ev = threading.Event()
        self.thread = None

    def start(self):
        if not re.fullmatch(r"[1-9][0-9]*", str(self.size)):
            return self
        stat = "/sys/block/%s/stat" % os.path.basename(os.path.realpath(self.device))
        start = self._read(stat)
        if start is None:
            return self
        self.thread = threading.Thread(target=self._loop, args=(stat, start), daemon=True)
        self.thread.start()
        return self

    @staticmethod
    def _read(stat):
        try:
            with open(stat) as f:
                v = f.read().split()[2]
        except (OSError, IndexError):
            return None
        return int(v) if v.isdigit() else None

    def _loop(self, stat, start):
        size = int(self.size)
        total = size * 1073741824
        last, t = start, time.monotonic()
        while not self.stop_ev.wait(15):
            cur = self._read(stat)
            if cur is None:
                continue
            now = time.monotonic()
            done_b = (cur - start) * 512
            pct = min(done_b * 100 // total, 99)
            gib10 = done_b * 10 // 1073741824
            secs = int(now - t)
            rate = (cur - last) * 512 // 1048576 // (secs if secs > 0 else 1)
            log("%s %d%% (%d.%d/%d GiB, %d MB/s)" % (self.label, pct, gib10 // 10, gib10 % 10, size, rate))
            progress.emit(self.label, volume=self.volume, pct=pct, mbps=rate)
            last, t = cur, now

    def stop(self):
        """Safe to call twice (bash stop_watch)."""
        self.stop_ev.set()
        if self.thread is not None:
            self.thread.join()
            self.thread = None


def stop_watch(r):
    if r.watcher is not None:
        r.watcher.stop()
        r.watcher = None


# --- brick ------------------------------------------------------------------------------------
# -I (isolated), as selector.CHILD: the installed package runs even when the current directory holds a
# migratetool/ source tree. The environment below still reaches it through env=; -I only stops the
# interpreter from reading PYTHON* variables and the user site-packages.
BRICK = [sys.executable, "-I", "-m", "migratetool.brick"]


def brick(r, action, volume_id, stderr):
    """python -I -m migratetool.brick attach|detach <id>, with the source openrc's environment."""
    env = r.src.env()
    env["MIG_ISCSI_IP"] = r.cfg.MIG_ISCSI_IP
    if r.cfg.multipath_set:
        env["MIG_MULTIPATH"] = r.cfg.MIG_MULTIPATH
    return proc.run([*BRICK, action, volume_id], env=env, capture=True, stderr=stderr)


def cleanup_attach(r):
    """bash cleanup_attach (the EXIT trap): stop the watcher, detach a clone still attached."""
    stop_watch(r)
    if r.attached:
        try:
            brick(r, "detach", r.attached, proc.INHERIT)
        except Exception:
            pass


# --- destination volume ----------------------------------------------------------------------
def record_volume(r, st, key, dvid, vtype, pool):
    """Right after 'volume create' returned its ID: volume-map '<key> <dvid>' (what rollback deletes) and, 1.2.0,
    volume-types '<key> <type|-> <pool>' (where the copy writes). r.dpool: the pool of that volume."""
    st.append("volume-map", "%s %s" % (key, dvid))
    st.append("volume-types", "%s %s %s" % (key, vtype or "-", pool))
    r.dpool = pool


def check_in_pool(r, dvid, vtype, pool):
    if not r.rbd("-p", pool, "info", "volume-" + dvid):
        raise Die("volume-%s not visible in pool %s: wrong RBD_POOL_MAP for type '%s', or %s lacks caps on that pool"
                  % (dvid, pool, vtype or "default", r.cfg.RBD_USER))


def dest_pool(r, st, key):
    """1.2.0: the RBD pool the destination volume of key was created in (volume-types), else the run's pool. Set as
    r.dpool for the copy: a cold VM creates all its volumes first and copies them after the source stopped, a live
    one copies each again at the cutover, so the pool is read back per volume, not kept from the last create."""
    r.dpool = st.volume_pool_of(key) or r.pool
    return r.dpool


def create_dest_volume(r, vid, st):
    """Sets r.dvid and appends to volume-map (and volume-types). 1.2.0: the type and pool are those of this volume
    (Options.type_for its source type: --volume-type typed, VOLUME_TYPE_MAP, else the run's type)."""
    from .options import source_type
    vj = r.src.json("volume", "show", vid, "-f", "json")
    vtype, pool, _frm = r.opts.target(source_type(vj), r.cfg)
    # Named after the instance, not the source volume: BFV volumes usually have no name, and the
    # device tells several volumes of one VM apart.
    name = dest_volume_name(vid, st)
    size = jqs(vj.get("size"))
    args = ["volume", "create", name, "--size", size]
    if vtype:
        args += ["--type", vtype]
    if r.opts.volume_az:
        args += ["--availability-zone", r.opts.volume_az]
    args += ["--description", "migrated from " + vid, "-f", "value", "-c", "id"]
    r.dvid = r.dst.value(*args)
    # Recorded before the wait and the pool check, so that rollback also removes a volume that dies there.
    record_volume(r, st, vid, r.dvid, vtype, pool)
    r.wait_volume(r.dst, r.dvid, "available")
    check_in_pool(r, r.dvid, vtype, pool)
    copy_volume_props(r, vj, r.dvid)


# The guest keys a destination Nova needs: hw_* and a short allowlist of os_* keys. Image metadata also carries
# Glance-managed fields (os_hash_value, os_hash_algo, os_hidden, stores): never copied, a Glance PATCH refuses
# them, and an image made from the copy later would carry the source image's hash (7.2, B6: volumes too).
GUEST_PROP_RE = re.compile(r"^(hw_|os_distro$|os_type$|os_secure_boot$|os_require_quiesce$|hypervisor_type$|architecture$|vm_mode$)")


def copy_volume_props(r, vj, dvid, cloud=None):
    """Boot and guest metadata the destination Nova needs.

    cloud: the destination by default, which is every migration path. 'migrate failback' passes the source,
    for a volume it is building there: without the bootable flag Nova refuses the volume as a root disk
    ("Block Device <id> is not bootable"), and the guest properties are what the hypervisor boots it with."""
    cloud = cloud or r.dst
    if jqs(vj.get("bootable")) in ("true", "True"):
        cloud.out("volume", "set", dvid, "--bootable")
    meta = jq_alt(vj.get("volume_image_metadata"), {})
    for k, v in (meta.items() if isinstance(meta, dict) else []):
        if GUEST_PROP_RE.search(k):
            cloud.out("volume", "set", dvid, "--image-property", "%s=%s" % (k, jqs(v)))


# --- clone ------------------------------------------------------------------------------------
def attach_clone(r, vid, st):
    """Sets r.clone, r.clone_time (UTC, clone request) and r.device."""
    r.clone_time = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    r.clone = r.src.value("volume", "create", "mig-clone-" + vid, "--source", vid, "-f", "value", "-c", "id")
    r.wait_volume(r.src, r.clone, "available")
    # stderr goes to a file, not /dev/null: brick's own guard messages (multipath, size/LUN
    # mismatch) are the whole point of having it. 7.2 (C4): the run's own state directory, so that two
    # runs on one host do not overwrite each other's message.
    err = st.p("brick-attach.err")
    res = brick(r, "attach", r.clone, err)
    r.device = res.stdout.rstrip("\n")
    if res.rc == 0:
        r.attached = r.clone
        wwn = clone_wwn(r.clone)
        if wwn:  # A17: the LUN read, to match with the array (kept in mig-attach/<clone>.detached.json too)
            log("clone %s attached at %s, WWN %s" % (r.clone, r.device, wwn))
    if res.rc != 0 or not _is_block(r.device):
        try:
            with open(err, errors="replace") as f:
                tail = " ".join(f.read().splitlines()[-2:])
        except OSError:
            tail = ""
        raise Die("no block device for clone %s: %s" % (r.clone, tail))


def clone_wwn(clone):
    """The SCSI WWN brick recorded for an attached clone ('' when none was reported)."""
    from . import config
    import json
    try:
        with open(os.path.join(config.ATTACH_DIR, clone + ".json"), encoding="utf-8") as f:
            got = json.load(f)
    except (OSError, ValueError):
        return ""
    wwn = got.get("scsi_wwn") or got.get("multipath_id") if isinstance(got, dict) else ""
    return wwn if isinstance(wwn, str) else ""


def _is_block(path):
    import stat
    try:
        return stat.S_ISBLK(os.stat(path).st_mode)
    except OSError:
        return False


def drop_clone(r):
    res = brick(r, "detach", r.clone, proc.DEVNULL)
    if res.rc != 0:
        raise CommandFailed("brick detach %s failed (exit %d)" % (r.clone, res.rc))
    r.attached = ""
    r.wait_volume(r.src, r.clone, "available")
    r.src.out("volume", "delete", r.clone)


def _qemu(r, *args):
    res = proc.run(["qemu-img", *args], env=r.env, capture=False)
    return res.rc


def copy_volume_cold(r, vid, dvid, size, st):
    pool = dest_pool(r, st, vid)
    attach_clone(r, vid, st)
    log("clone attached at " + r.device)
    img = "rbd:%s/volume-%s:id=%s:conf=%s" % (pool, dvid, r.cfg.RBD_USER, r.cfg.CEPH_CONF)

    log("copy %s -> %s/volume-%s" % (r.device, pool, dvid))
    t0 = time.monotonic()
    # The new RBD image is all zeros, so zero runs are skipped and stay unallocated.
    r.watcher = Watcher(r.device, size, "copy", vid).start()
    rc = _qemu(r, "convert", "-f", "raw", "-O", "raw", "-n", "--target-is-zero", "-m", r.cfg.COPY_STREAMS,
               "-W", r.device, img)
    stop_watch(r)
    r.t_copy += time.monotonic() - t0
    if rc != 0:
        raise CommandFailed("qemu-img convert failed for %s (exit %d)" % (vid, rc))
    took = int(time.monotonic() - t0)
    log("copy done in %ds (%d MB/s logical)" % (took, int(size) * 1024 // (took if took > 0 else 1)))
    progress.emit("copy", force=True, volume=vid, pct=100, mbps=int(size) * 1024 // (took if took > 0 else 1))

    if r.opts.verify != "none":
        log("verify byte-for-byte")
        progress.emit("phase", name="verify", volume=vid)
        t0 = time.monotonic()
        r.watcher = Watcher(r.device, size, "verify", vid).start()
        rc = _qemu(r, "compare", "-f", "raw", "-F", "raw", r.device, img)
        stop_watch(r)
        r.t_verify += time.monotonic() - t0
        if rc != 0:
            raise Die("verification failed for " + vid)
        log("verify OK in %ds" % int(time.monotonic() - t0))
        progress.emit("verify", force=True, volume=vid, pct=100)
    else:
        log("verify skipped (--verify none)")
    drop_clone(r)
