#!/usr/bin/env python3
"""1.3.0 unit checks: T-NIC, the NIC order of a migrated VM.

vmdef.nic_order() orders a server's ports the way its NICs sit on the guest. T1-T4 are the four controlled runs
measured on the lab source cloud on 23/12: ports created with a chosen id and creation order, the VM booted with
'--port' in a known order, and the truth read from the PCI slot order of 'virsh dumpxml' on the compute node.
'port list --server' (what the tool used before) answers in port-id order and was wrong in T2, T3 and T4; the
server's own 'addresses' was right in all four. T5-T12 are the edge cases around that rule.

    python3 v14unit.py <directory holding migratetool/>
"""
import os
import sys

sys.path.insert(0, os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "."))
from migratetool.vmdef import nic_order  # noqa: E402

PASS = FAIL = 0


def ok(label, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS " + label)
    else:
        FAIL += 1
        print("FAIL %s %s" % (label, str(detail)[-2000:]))


def ports(*pairs):
    """{port id: a 'port show' document with these fixed IPs}"""
    return {pid: {"fixed_ips": [{"ip_address": ip} for ip in ips]} for pid, ips in pairs}


def case(label, server, listed, shown, want, want_source="addresses", want_unplaced=()):
    got, source, unplaced = nic_order(server, listed, shown)
    ok(label, got == want and source == want_source and unplaced == list(want_unplaced),
       "got=%s source=%s unplaced=%s want=%s/%s/%s" % (got, source, unplaced, want, want_source, list(want_unplaced)))


# --- T1-T4: the four lab measurements ---------------------------------------------------------------
# T1: two networks, port-id order happened to match the NIC order (the one run the old code got right).
P1A, P1B = "5be71462-6d37-4a3a-a0a8-99ff1f7e3922", "a9d187fd-a549-4cdb-b0b0-d5dfd041545e"
case("T1 two networks, port-id order already right: unchanged",
     {"addresses": {"vlan121": ["192.168.121.69"], "vlan120": ["192.168.120.22"]}},
     [P1A, P1B], ports((P1A, ["192.168.121.69"]), (P1B, ["192.168.120.22"])), [P1A, P1B])

# T2: the NIC that boots first has the larger port id; 'port list --server' put it second.
P2X, P2Y = "1b64d41f-35de-4e2f-ab72-fe92ac6dcba7", "14052935-d6e7-46d8-954d-757cce2b62b2"
case("T2 first NIC has the larger port id: addresses wins over port-id order",
     {"addresses": {"vlan121": ["192.168.121.54"], "vlan120": ["192.168.120.28"]}},
     [P2Y, P2X], ports((P2X, ["192.168.121.54"]), (P2Y, ["192.168.120.28"])), [P2X, P2Y])

# T3: same, with the networks the other way round, so network name cannot be the order either.
P3A, P3B = "352e6015-164c-4547-961b-b580c853a71d", "0dfd034b-83a2-43bb-8940-a86e2016f4bd"
case("T3 first NIC on vlan120, second on vlan121: order is the addresses order, not the network name",
     {"addresses": {"vlan120": ["192.168.120.74"], "vlan121": ["192.168.121.47"]}},
     [P3B, P3A], ports((P3A, ["192.168.120.74"]), (P3B, ["192.168.121.47"])), [P3A, P3B])

# T4: both NICs on one network: the addresses list of that network carries the order.
P4A, P4B = "eb9cf27d-ecd3-4535-b810-4ee7f67fb24a", "d36e6996-4dab-44cf-9b47-ad530f05d554"
case("T4 two NICs on one network: the IP order inside that network is the NIC order",
     {"addresses": {"vlan120": ["192.168.120.67", "192.168.120.71"]}},
     [P4B, P4A], ports((P4A, ["192.168.120.67"]), (P4B, ["192.168.120.71"])), [P4A, P4B])

# --- T5-T12: edges ----------------------------------------------------------------------------------
case("T5 an address of no port of this server (a floating IP) does not become a NIC",
     {"addresses": {"vlan120": ["192.168.120.67", "203.0.113.9"]}},
     [P4A], ports((P4A, ["192.168.120.67"])), [P4A])

case("T6 a port with no fixed IP is kept, placed last, and reported",
     {"addresses": {"vlan120": ["192.168.120.71"]}},
     [P4A, P4B], ports((P4A, []), (P4B, ["192.168.120.71"])), [P4B, P4A], "addresses", [P4A])

case("T7 no addresses at all: the old order, named as the fallback",
     {"addresses": {}}, [P4B, P4A],
     ports((P4A, ["192.168.120.67"]), (P4B, ["192.168.120.71"])), [P4B, P4A], "fallback")

case("T8 server.json without an addresses key: fallback",
     {}, [P4B, P4A], ports((P4A, ["192.168.120.67"]), (P4B, ["192.168.120.71"])), [P4B, P4A], "fallback")

case("T9 addresses is not a dict (an older or odd client): fallback",
     {"addresses": ["192.168.120.67"]}, [P4A], ports((P4A, ["192.168.120.67"])), [P4A], "fallback")

case("T10 one port with IPv4 and IPv6: placed once, in its first position",
     {"addresses": {"vlan120": ["192.168.120.67", "2001:db8::1", "192.168.120.71"]}},
     [P4B, P4A], ports((P4A, ["192.168.120.67", "2001:db8::1"]), (P4B, ["192.168.120.71"])), [P4A, P4B])

case("T11 every address belongs to no port: fallback, nothing invented",
     {"addresses": {"vlan120": ["203.0.113.9"]}},
     [P4B, P4A], ports((P4A, ["192.168.120.67"]), (P4B, ["192.168.120.71"])), [P4B, P4A], "fallback")

case("T12 one NIC: the same answer either way",
     {"addresses": {"vlan120": ["192.168.120.67"]}}, [P4A], ports((P4A, ["192.168.120.67"])), [P4A])



# --- T13-T18: _reserved_port, the reserve port a deleted Nova port leaves behind -------------------
# migrate records the Nova port in port-ids.json, then (when it stops the source) replaces it with a reserve port
# of its own holding the same IP and MAC, recorded in source-ports. Deleting the source VM deletes the Nova port
# but not the reserve one, so after a plain migration every id of port-ids.json is GONE while its address is held
# by a port that is still there. Measured on the lab on 24/12: failback died with 409 "mac address is in use"
# after copying 6 GB back, because it tried to make the port again instead of using that one.
import migratetool.restore as R  # noqa: E402
from migratetool.util import Die  # noqa: E402


class FakeCloud:
    """'port show <id> -f value -c <column>' answers out of one dict; None means the column is unreadable."""

    def __init__(self, columns):
        self.columns = columns

    def try_value_inherit(self, *argv):
        return self.columns.get(argv[-1])


class FakeRun:
    def __init__(self, columns):
        self.src = FakeCloud(columns)


def reserved(label, pid, status, columns, want, want_raises=False):
    """_reserved_port with object_status stubbed: it is covered by the rollback suite, not by this one."""
    real, R.object_status = R.object_status, lambda cloud, kind, oid: (status, "")
    try:
        got = R._reserved_port(FakeRun(columns), pid, {"mac": "fa:16:3e:4e:c9:ef", "ip": "192.168.120.32"})
        ok(label, not want_raises and got == want, "got=%r want=%r" % (got, want))
    except Die as e:
        ok(label, want_raises and want in str(e), "Die: %s" % e)
    finally:
        R.object_status = real


RES = "dc7ce269-546f-4685-b0bb-828727cf8fca"
MAC = {"mac_address": "fa:16:3e:4e:c9:ef", "device_id": ""}

reserved("T13 no reserve port recorded for this NIC: the port is made again", "", "DOWN", MAC, "")
reserved("T14 the reserve port is gone too: the port is made again", RES, "GONE", MAC, "")
reserved("T15 the reserve port is there, free, right MAC: used again", RES, "DOWN", MAC, RES)
reserved("T16 the reserve port holds another MAC: not this VM's address, the port is made again",
         RES, "DOWN", {"mac_address": "fa:16:3e:00:00:01", "device_id": ""}, "")
reserved("T17 the reserve port is attached to another VM: nothing is done",
         RES, "DOWN", {"mac_address": "fa:16:3e:4e:c9:ef", "device_id": "9b1c"}, "is attached to", True)
reserved("T18 the reserve port is unreadable: the port is made again rather than assumed free", RES, None, MAC, "")

print("TOTAL pass=%d fail=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
