"""Reading the source VM into the state directory (bash export_definition, detect_boot)."""
import os

from . import proc
from .util import Die, jq_dump, jqs, lines, log, re_escape


def nic_order(server, listed, shown):
    """T-NIC: the port IDs of a server in the order its NICs sit on the guest, with the name of the source
    that order came from and the ports no address reached.

    'port list --server' answers in port-id order, which has nothing to do with NIC order: measured on the lab,
    it was wrong in 3 of 4 controlled runs (checked against the PCI slot order of virsh dumpxml). The server's
    own 'addresses' was right in all 4, two NICs on one network included, because Nova builds it from
    instance_info_cache.network_info, an ordered list.

    listed: the port IDs as 'port list --server' gave them. shown: {port id: 'port show' document}.
    Returns (ordered ids, "addresses"|"fallback", ids no address reached). The fallback is the old order:
    a VM with one NIC cannot be wrong either way, and ordering is never a reason to fail a migration."""
    addresses = server.get("addresses")
    if not isinstance(addresses, dict) or not addresses:
        return list(listed), "fallback", []
    by_ip = {}
    for pid in listed:
        for fixed in (shown.get(pid, {}).get("fixed_ips") or []):
            ip = fixed.get("ip_address")
            if isinstance(ip, str) and ip:
                by_ip.setdefault(ip, pid)
    ordered, seen = [], set()
    for ips in addresses.values():
        for ip in (ips if isinstance(ips, list) else []):
            pid = by_ip.get(ip)
            # An address of no port of this server says nothing about NIC order: a floating IP (Nova lists it
            # under the same network), or an address added between the two reads. The second address of a port
            # already placed (IPv4 and IPv6, or two fixed IPs) does not move it either.
            if pid is not None and pid not in seen:
                seen.add(pid)
                ordered.append(pid)
    if not ordered:
        return list(listed), "fallback", []
    # A port no address reached has no fixed IP at all: keep it, after the ones that could be ordered.
    unplaced = [pid for pid in listed if pid not in seen]
    return ordered + unplaced, "addresses", unplaced


def export_definition(r, vm, st):
    st.create()
    # Nova allows duplicate names in a project; "server show <name>" then fails with an
    # unhelpful OSC error. Zero matches is fine: the argument may itself be a server ID.
    ids = lines(r.src.out("server", "list", "--name", "^%s$" % re_escape(vm), "-f", "value", "-c", "ID"))
    if len(ids) > 1:
        raise Die("%d servers are named '%s' in the source project: %s — re-run with the server ID "
                  "(migrate/plan/rollback all take it)" % (len(ids), vm, " ".join(ids)))
    sid = r.src.value("server", "show", vm, "-f", "value", "-c", "id")
    st.write("server.json", r.src.out("server", "show", sid, "-f", "json"))
    st.write("attachments.json", r.src.out("server", "volume", "list", sid, "-f", "json"))
    st.write("port-ids.json", r.src.out("port", "list", "--server", sid, "-f", "json", "-c", "ID"))

    listed = [p["ID"] for p in st.json("port-ids.json")]
    shown = {}
    ports = []
    for pid in listed:
        pj = r.src.json("port", "show", pid, "-f", "json")
        shown[pid] = pj
        fixed = pj.get("fixed_ips") or []
        first = fixed[0] if fixed else {}
        net = r.src.value("network", "show", jqs(pj.get("network_id")), "-f", "value", "-c", "name")
        cidr = r.src.value("subnet", "show", jqs(first.get("subnet_id")), "-f", "value", "-c", "cidr")
        sgs = [r.src.value("security", "group", "show", sg, "-f", "value", "-c", "name")
               for sg in (pj.get("security_group_ids") or [])]
        entry = {
            "network": net, "cidr": cidr, "security_groups": sgs, "mac": pj.get("mac_address"),
            "ip": first.get("ip_address"), "extra_ips": len(fixed) - 1,
            "port_security": pj.get("port_security_enabled"), "aap": pj.get("allowed_address_pairs"),
        }
        # P6 copies these too. Recorded only when set, so that a plain port's entry stays what the bash
        # build writes (either build reads the other's state; the bash build ignores these keys).
        for key in ("description", "dns_name"):
            if isinstance(pj.get(key), str) and pj.get(key):
                entry[key] = pj[key]
        # 7.2 (A3): a floating IP does not cross clouds. Recorded (only when there is one, as above) so that
        # the preflight warns and rollback can re-associate it. A listing that fails reads as none.
        fips = lines(r.src.run("floating", "ip", "list", "--port", pid, "-f", "value", "-c", "Floating IP Address",
                               stderr=proc.DEVNULL).stdout)
        if fips:
            entry["floating_ips"] = fips
        ports.append(entry)
    # T-NIC: 'port list --server' answered in port-id order; the destination gets its NICs in the order
    # create_destination walks ports.json, so both files are put in the order the guest had. Done here, after
    # the reads above, so that the calls this makes and their order are exactly what they always were.
    pids, order_source, unplaced = nic_order(st.json("server.json"), listed, shown)
    st.write("nic-order", order_source + "\n")
    if order_source == "fallback" and len(listed) > 1:
        log("WARN the source VM reports no usable addresses: NIC order falls back to 'port list --server', which "
            "may give the destination its NICs in another order (check with 'ip -o link' by MAC)")
    for pid in unplaced:
        log("WARN source port %s has no fixed IP: its NIC order cannot be read, it is attached last" % pid)
    if pids != listed:
        log("INFO NIC order: the ports are attached %s, as the source VM had them, not in the order "
            "'port list --server' answered" % " ".join(p[:8] for p in pids))
        ports = [ports[listed.index(pid)] for pid in pids]
        st.write("port-ids.json", jq_dump([{"ID": pid} for pid in pids]))
    st.write("ports.json", jq_dump(ports))

    vols = [r.src.json("volume", "show", a["Volume ID"], "-f", "json") for a in st.json("attachments.json")]
    st.write("volumes.json", jq_dump(vols))


def image_says_bfv(img):
    """server show's image field of a boot-from-volume server: empty, openstackclient's 'N/A (booted from
    volume)', or an image object without an ID. Anything else names the image an ephemeral disk came from."""
    if img is None or img == "":
        return True
    if isinstance(img, str):
        return "booted from volume" in img
    if isinstance(img, dict):
        return not img.get("id")
    return False


def detect_boot(st):
    """True when the root disk is not a volume (ephemeral, image-backed). 7.2 (B3): the attachment devices
    and the server's image field must agree; a cloud whose Nova reports no (or another) root device name
    would otherwise turn a boot-from-volume VM into an ephemeral one and snapshot it."""
    atts = st.json("attachments.json")
    ephemeral = not any(a.get("Device") in ("/dev/vda", "/dev/sda") for a in atts)
    server = st.json("server.json")
    img = server.get("image")
    if ephemeral == image_says_bfv(img):
        raise Die("cannot tell the root disk of %s: attachments %s, image %s — expected /dev/vda or /dev/sda for a "
                  "boot-from-volume server" % (jqs(server.get("name")),
                                               ",".join(jqs(a.get("Device")) for a in atts) or "none", jqs(img)))
    return ephemeral


def dest_volume_name(svid, st):
    """<instance-name>-<device>, e.g. app01-vdb (the volume ID when it has no device)."""
    dev = next((a.get("Device") for a in st.json("attachments.json") if a.get("Volume ID") == svid), None)
    if dev is None or dev == "":
        dev = svid
    return "%s-%s" % (jqs(st.json("server.json").get("name")), os.path.basename(dev) if "/" in dev else dev)
