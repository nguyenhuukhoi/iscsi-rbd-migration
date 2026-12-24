"""Rebuilding the source VM after the source itself was deleted (DESIGN-RESTORE-SOURCE.md).

'rollback' deliberately refuses once the source VM is gone (A20): at that point the destination may be the only
remaining copy, and deleting it would lose the VM. These two commands are the way forward from there, and neither
touches the destination.

    restore-source   case A: every source volume is still there. The VM is built again from the state and those
                     volumes are attached to it. Not one byte is written to a volume.
    failback         case B: some or all source volumes are gone too. The missing ones are created again at the
                     source and filled from the destination, then the VM is built as in case A.

T-WRITE: failback writes only into volumes it created itself in this run, recorded in 'failback-volumes' before
the device is opened. A source volume that existed before the command started is never written to, which is what
keeps "overwrite a source that is still alive" out of reach rather than merely unimplemented.
"""
import time

from . import contract, proc
from .context import flavor_name
from .rollback import object_status, reassociate_floating_ips
from .server import USER_DATA, _reserve_port
from .util import Die, jq_alt, jqs, log, words


# --- reading what is left -----------------------------------------------------------------------
def source_gone(r, sid):
    """R2: the source VM is really not there. Anything but a clear "not found" stops the command: an endpoint
    missing from the catalog or an expired token must not look like a deleted VM."""
    status, why = object_status(r.src, "server", sid)
    if status is None:
        raise Die("cannot read the source VM %s (%s): nothing was done; check the source credentials/SRC_PROJECT "
                  "and the source endpoint, then run the command again" % (sid, why))
    return status == "GONE", status


def classify_volumes(r, st):
    """(present, missing, busy): the source volumes of volumes.json that are still there and free, the ones that
    are gone, and the ones that are there but attached to something. 'busy' is fatal for both commands: a volume
    in use belongs to another VM, and attaching it a second time corrupts it (R4)."""
    present, missing, busy = [], [], []
    for vol in st.json("volumes.json"):
        vid = vol.get("id")
        if not isinstance(vid, str) or not vid:
            raise Die("volumes.json of %s has an entry without an id: nothing was done" % st.path)
        status, why = object_status(r.src, "volume", vid)
        if status is None:
            raise Die("cannot read source volume %s (%s): nothing was done; check the source "
                      "credentials/SRC_PROJECT and run the command again" % (vid, why))
        if status == "GONE":
            missing.append(vol)
        elif status == "available":
            present.append(vol)
        else:
            busy.append((vol, status))
    return present, missing, busy


def refuse_busy(r, busy):
    if not busy:
        return
    lines_ = []
    for vol, status in busy:
        held = r.src.try_value_inherit("volume", "show", vol["id"], "-f", "value", "-c", "attachments") or ""
        lines_.append("  %s (%s) is %s%s" % (vol["id"], jqs(vol.get("name")) or "no name", status,
                                             (", attached: " + held.strip()) if held.strip() not in ("", "[]") else ""))
    raise Die("these source volumes are not free, so they are not this VM's to take back:\n%s\n"
              "nothing was done. A volume that is in use belongs to a live VM; attaching it again would corrupt "
              "it. Detach it there first, or check that this state is the right one." % "\n".join(lines_))


def check_name_free(r, st, vmname):
    """R6: no VM of that name at the source. Restoring onto a name that is taken would make a second copy of a
    VM that is already running."""
    from .util import lines as _lines, re_escape
    ids = _lines(r.src.out("server", "list", "--name", "^%s$" % re_escape(vmname), "-f", "value", "-c", "ID"))
    if ids:
        raise Die("the source project already has a VM named '%s' (%s): nothing was done. Either the source was "
                  "not deleted after all (then this is a job for 'rollback', not this command), or that name was "
                  "taken by something else" % (vmname, " ".join(ids)))


def check_flavor(r, o, server):
    """R5: the flavor is still there. A flavor retired since the migration is the common reason a restore cannot
    build the VM as it was."""
    flavor = o.ov_flavor or flavor_name(server)
    if not flavor:
        raise Die("server.json of this state records no flavor and none was given: re-run with --flavor <name>")
    status, why = object_status(r.src, "flavor", flavor)
    if status == "GONE" or (status is None and "not found" in (why or "").lower()):
        raise Die("flavor '%s' no longer exists at the source: nothing was done; re-run with --flavor <name> to "
                  "build the VM on another flavor" % flavor)
    return flavor


# --- ports --------------------------------------------------------------------------------------
def _reserved_port(r, pid, want):
    """The recorded reserve port for this NIC, if it is there, free, and still holds the MAC the state recorded.

    Anything else returns "" and the caller makes the port again: a reserve port that someone attached elsewhere,
    or whose MAC no longer matches, is not this VM's address to take."""
    if not pid:
        return ""
    status, _why = object_status(r.src, "port", pid)
    if status in (None, "GONE"):
        return ""
    mac = (r.src.try_value_inherit("port", "show", pid, "-f", "value", "-c", "mac_address") or "").strip()
    if jqs(want.get("mac")) and mac and mac != jqs(want.get("mac")):
        log("WARN reserve port %s has MAC %s, the state recorded %s: making the port again instead"
            % (pid, mac, jqs(want.get("mac"))))
        return ""
    dev = (r.src.try_value_inherit("port", "show", pid, "-f", "value", "-c", "device_id") or "").strip()
    if dev:
        raise Die("the reserve port %s holding %s is attached to %s: nothing was done. That address belongs to "
                  "another VM now, so this state is not its owner" % (pid, jqs(want.get("ip")), dev))
    return pid


def restore_ports(r, st, vmname):
    """The ports of the restored VM, in the NIC order the state recorded (T-NIC).

    Deleting a VM deletes the ports Nova made for it; ports made by hand survive, DOWN. Both are handled: a port
    still there and free is used again (its ID, MAC and IP are the originals), a port that is gone is made again
    from ports.json with the same MAC, IP, security groups and port fidelity."""
    ports = st.json("ports.json")
    ids = [p["ID"] for p in st.json("port-ids.json")]
    if len(ids) != len(ports):
        raise Die("state %s records %d port IDs but %d port definitions: nothing was done" % (st.path, len(ids),
                                                                                              len(ports)))
    if st.read("nic-order").strip() not in ("addresses", "") and len(ids) > 1:
        log("WARN this state recorded its NIC order as '%s': the restored VM may get its NICs in another order "
            "than the VM had (check with 'ip -o link' by MAC)" % st.read("nic-order").strip())
    elif not st.exists("nic-order") and len(ids) > 1:
        log("WARN this state was written before the NIC order was recorded: the restored VM may get its NICs in "
            "another order than the VM had (check with 'ip -o link' by MAC)")
    # The reserve ports migrate made when Nova took its own port away ("Nova removed its own port; reserved <ip>
    # <mac> again as <id>"). port-ids.json still names the Nova port there, and deleting the source VM deletes it,
    # so after a plain migration every id above is GONE while the reserve port holds that very IP and MAC. Making
    # the port again would then collide with it (409 "mac address is in use") after all the copying is done.
    # rollback reads source-ports first for the same reason; this does the same, by position.
    reserve = words(st.read("source-ports")) if st.exists("source-ports") else []
    out = []
    for i, pid in enumerate(ids):
        status, why = object_status(r.src, "port", pid)
        if status is None:
            raise Die("cannot read source port %s (%s): nothing was done" % (pid, why))
        if status == "GONE":
            held = _reserved_port(r, reserve[i] if i < len(reserve) else "", ports[i])
            if held:
                log("port %d: %s %s was deleted with the VM; the reserve port %s kept its address, used again"
                    % (i, jqs(ports[i].get("ip")), jqs(ports[i].get("mac")), held))
                out.append(held)
                continue
            new = _reserve_port(r, st.arg, st, ports[i], i, name="%s-restore-%d" % (vmname, i))
            log("port %d: %s %s was deleted with the VM, made again as %s"
                % (i, jqs(ports[i].get("ip")), jqs(ports[i].get("mac")), new))
            out.append(new)
            continue
        dev = r.src.try_value_inherit("port", "show", pid, "-f", "value", "-c", "device_id") or ""
        if dev.strip():
            raise Die("source port %s (%s) is attached to %s: nothing was done. That port is in use by another "
                      "VM, so this state is not the owner of its address" % (pid, jqs(ports[i].get("ip")),
                                                                             dev.strip()))
        log("port %d: %s %s is still there, used again" % (i, jqs(ports[i].get("ip")), jqs(ports[i].get("mac"))))
        out.append(pid)
    return out


# --- the VM -------------------------------------------------------------------------------------
def build_server(r, st, o, pids, volume_of):
    """'server create' at the source, NICs in the recorded order, volumes on their original devices.

    volume_of: source volume id -> the volume id to attach for it (itself in case A, the new one in case B)."""
    server = st.json("server.json")
    vmname = jqs(server.get("name"))
    flavor = check_flavor(r, o, server)
    args = []
    for a in st.json("attachments.json"):
        svid, device = a.get("Volume ID"), jqs(a.get("Device"))
        vid = volume_of.get(svid)
        if not vid:
            raise Die("no volume to attach for the source volume %s: nothing was created" % svid)
        if device in ("/dev/vda", "/dev/sda"):
            args += ["--volume", vid]
        else:
            args += ["--block-device", "uuid=%s,source_type=volume,destination_type=volume,device_name=%s,"
                     "boot_index=-1" % (vid, device[5:] if device.startswith("/dev/") else device)]
    if not args:
        raise Die("this state records no volume to boot from: an ephemeral source cannot be restored by this "
                  "command (its root disk was never a volume)")
    nics = []
    for pid in pids:
        nics += ["--port", pid]
    # The VM is new to cloud-init (a new instance-id), so its first-boot scripts would run again on real data.
    # The same minimal config create_destination uses keeps the host keys and the hostname.
    ud = st.p("restore-user-data.yaml")
    st.write("restore-user-data.yaml", USER_DATA)
    cmd = ["server", "create", vmname, "--flavor", flavor, *nics, *args, "--user-data", ud]
    az = jq_alt(server.get("OS-EXT-AZ:availability_zone"))
    if az is not None and jqs(az) != "":
        cmd += ["--availability-zone", jqs(az)]
    key = jq_alt(server.get("key_name"))
    if key is not None and jqs(key) != "":
        cmd += ["--key-name", jqs(key)]
    # The server group of the original, when it is still there. An empty group is harmless; a group that is gone
    # is not worth failing a restore for.
    for gid in (server.get("server_groups") or [])[:1]:
        status, _why = object_status(r.src, "server group", gid)
        if status == "GONE" or status is None:
            log("WARN server group %s of the original VM is gone: the restored VM joins no group" % gid)
        else:
            cmd += ["--hint", "group=" + jqs(gid)]
    # Its own properties and description, but never the owner marks: those mark a VM migrate created at the
    # destination, and rollback deletes a VM that carries them.
    props = jq_alt(server.get("properties"), server.get("metadata"), {})
    for k, v in (props.items() if isinstance(props, dict) else []):
        if k and k not in (contract.OWNER_SOURCE, contract.OWNER_STATE):
            cmd += ["--property", "%s=%s" % (k, jqs(v))]
    desc = jq_alt(server.get("description"))
    if desc is not None and jqs(desc) != "":
        cmd += ["--description", jqs(desc)]
    cmd += ["-f", "value", "-c", "id"]
    st.write("restored-source-id", "")
    sid = r.src.out(*cmd).rstrip("\n")
    st.write("restored-source-id", sid + "\n")
    st.write("restored-ports", "\n".join(pids) + "\n")
    r.wait_server(r.src, sid, "ACTIVE")
    return sid


def finish(r, st, sid, server):
    """A14: the power state the VM had when migrate exported it, then its floating IPs."""
    reassociate_floating_ips(r, st)
    if jqs(server.get("status")) == "SHUTOFF":
        r.src.out("server", "stop", sid)
        for _ in range(60):
            if r.src.try_value_inherit("server", "show", sid, "-f", "value", "-c", "status") == "SHUTOFF":
                break
            time.sleep(2)
        log("source VM restored and stopped, as it was before the migration")
    else:
        log("source VM restored and ACTIVE")
    log("INFO the destination was not touched. Its VM and volumes are still there; once you are sure the restored "
        "source is the copy to keep, 'migrate rollback %s' removes the destination (it will find the source again "
        "now)." % st.arg)


# --- case B: fill a new source volume from the destination ----------------------------------------
def create_source_volume(r, st, vol, vtype):
    """A new volume at the source, the size and name the deleted one had. Its ID goes into
    'failback-volumes' at once: that file, and nothing else, is what makes it legal to write to it (T-WRITE)."""
    size = vol.get("size")
    if not isinstance(size, int) or size <= 0:
        raise Die("volumes.json records no usable size for the source volume %s: nothing was created"
                  % jqs(vol.get("id")))
    args = ["volume", "create", "--size", str(size)]
    if vtype:
        args += ["--type", vtype]
    name = jqs(vol.get("name"))
    args.append(name or ("mig-failback-" + jqs(vol.get("id"))))
    new = r.src.value(*args, "-f", "value", "-c", "id")
    # Recorded before the volume is ever opened: a write to a volume missing from this file is refused.
    st.append("failback-volumes", new)
    r.wait_volume(r.src, new, "available")
    # The bootable flag and the guest properties are metadata, not bytes: copying the disk does not bring them,
    # and without the flag Nova refuses the root volume with "Block Device <id> is not bootable".
    from .copyvol import copy_volume_props
    copy_volume_props(r, vol, new, cloud=r.src)
    log("source volume %s (%s, %d GB) created again as %s%s"
        % (jqs(vol.get("id")), name or "no name", size, new,
           " (bootable)" if jqs(vol.get("bootable")) in ("true", "True") else ""))
    return new


def _writable(st, vid):
    """T-WRITE: the one check that stands between this command and a source volume that was never ours."""
    from .util import words
    if vid not in words(st.read("failback-volumes")):
        raise Die("refusing to write to source volume %s: this run did not create it. Only a volume failback "
                  "made itself is ever written to; nothing was written" % vid)


def copy_back(r, st, svid, new_vid, size):
    """Fill new_vid at the source from the destination volume of svid. The reverse of copy_volume_cold: the RBD
    image is the input and the attached source volume the output."""
    from . import progress
    from .copyvol import BRICK, _is_block, brick, stop_watch  # noqa: F401  (BRICK keeps the import honest)
    from .copyvol import Watcher, _qemu
    from .util import CommandFailed
    _writable(st, new_vid)
    dvid = st.dst_volume_of(svid)
    if not dvid:
        raise Die("the state has no destination volume for the source volume %s: nothing was written" % svid)
    pool = st.volume_pool_of(svid) or r.cfg.RBD_POOL
    img = "rbd:%s/volume-%s:id=%s:conf=%s" % (pool, dvid, r.cfg.RBD_USER, r.cfg.CEPH_CONF)
    err = st.p("brick-attach.err")
    res = brick(r, "attach-rw", new_vid, err)
    device = res.stdout.rstrip("\n")
    if res.rc != 0 or not _is_block(device):
        try:
            with open(err, errors="replace") as f:
                tail = " ".join(f.read().splitlines()[-2:])
        except OSError:
            tail = ""
        raise Die("no block device for the new source volume %s: %s" % (new_vid, tail))
    r.attached = new_vid
    log("new source volume %s attached at %s; copy %s/volume-%s -> %s" % (new_vid, device, pool, dvid, device))
    try:
        _writable(st, new_vid)  # again, with the device open: the last gate before any byte is written
        t0 = time.monotonic()
        r.watcher = Watcher(device, size, "copy", svid).start()
        rc = _qemu(r, "convert", "-f", "raw", "-O", "raw", "-n", "-m", r.cfg.COPY_STREAMS, "-W", img, device)
        stop_watch(r)
        r.t_copy += time.monotonic() - t0
        if rc != 0:
            raise CommandFailed("qemu-img convert failed for %s (exit %d)" % (new_vid, rc))
        took = int(time.monotonic() - t0)
        log("copy done in %ds (%d MB/s logical)" % (took, int(size) * 1024 // (took if took > 0 else 1)))
        progress.emit("copy", force=True, volume=svid, pct=100)
        if r.opts.verify != "none":
            log("verify byte-for-byte")
            t0 = time.monotonic()
            r.watcher = Watcher(device, size, "verify", svid).start()
            rc = _qemu(r, "compare", "-f", "raw", "-F", "raw", img, device)
            stop_watch(r)
            r.t_verify += time.monotonic() - t0
            if rc != 0:
                raise Die("verification failed for the new source volume " + new_vid)
            log("verify OK in %ds" % int(time.monotonic() - t0))
        else:
            log("verify skipped (--verify none)")
    finally:
        res = brick(r, "detach", new_vid, proc.DEVNULL)
        r.attached = ""
        if res.rc != 0:
            log("WARN brick detach %s failed (exit %d): check for a leftover iSCSI session" % (new_vid, res.rc))
        else:
            r.wait_volume(r.src, new_vid, "available")


def done_map(st):
    """{source volume id: the new source volume holding its copy}, from 'failback-map'.

    A line is written only after that volume's copy was verified, so running failback again after it stopped
    later on (building the VM, say) picks the finished copies up instead of copying everything a second time."""
    out = {}
    for line in st.read("failback-map").splitlines():
        f = line.split()
        if len(f) >= 2:
            out[f[0]] = f[1]
    return out


def reusable(r, st, svid):
    """The finished copy of svid from an earlier run, when it is still there and free; None otherwise."""
    vid = done_map(st).get(svid)
    if not vid:
        return None
    status, _why = object_status(r.src, "volume", vid)
    if status == "available":
        log("volume %s was already copied back as %s by an earlier run: used as it is" % (svid, vid))
        return vid
    if status is not None and status != "GONE":
        raise Die("the volume %s an earlier failback made for %s is %s, not available: nothing was done; check "
                  "what holds it" % (vid, svid, status))
    return None


def drop_half_made(r, st):
    """A failback that stopped partway leaves volumes it created and filled only in part. They are this run's own
    (T-WRITE recorded them), nothing else refers to them yet, and keeping them would only make the next run guess
    which copy is good: delete them, so running the command again starts from the same place as the first time."""
    from .util import words
    finished = set(done_map(st).values())
    # A volume whose copy was verified is kept: the next run reuses it instead of copying those bytes again.
    made = [v for v in words(st.read("failback-volumes")) if v not in finished]
    if not made:
        return
    if r.attached:
        log("WARN volume %s may still be attached to this host: check 'iscsiadm -m session'" % r.attached)
    for vid in made:
        status, _why = object_status(r.src, "volume", vid)
        if status == "GONE":
            continue
        try:
            r.wait_volume(r.src, vid, "available")
        except Die:
            log("WARN volume %s did not become available: delete it by hand once nothing holds it" % vid)
            continue
        res = r.src.run("volume", "delete", vid, stderr=proc.CAPTURE)
        if res.rc == 0:
            log("the half-filled volume %s this run created was deleted again" % vid)
        else:
            log("WARN could not delete the half-filled volume %s this run created: delete it by hand" % vid)
    # The finished copies stay on the list: they are still this command's own, and the next run reuses them.
    st.write("failback-volumes", "".join(v + "\n" for v in sorted(finished)))
