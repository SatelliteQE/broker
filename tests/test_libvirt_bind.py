"""Tests for the Libvirt bind."""

import os
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from broker.binds import libvirt
from broker.binds.libvirt import LibvirtBind, _RULES


@pytest.mark.parametrize(("source", "fail_dnat"), [("", False), ("192.0.2.0/24", True)])
def test_forward_rules_skip_occupied_ports_and_roll_back(tmp_path, source, fail_dnat):
    """Default to the SSH client's address and roll back if DNAT insertion fails."""
    effective_source = source or "192.0.2.10/32"
    ss = tmp_path / "ss"
    ss.write_text("#!/bin/sh\necho 'LISTEN 0 32 0.0.0.0:25200 0.0.0.0:*'\n")
    iptables = tmp_path / "iptables"
    iptables.write_text("""#!/bin/sh
case " $* " in
    *' -S '*) echo '-A PREROUTING -p tcp --dport 25201 -j DNAT';;
    *) echo "$*" >> "$RULE_LOG";;
esac
case " $* " in
    *' -I PREROUTING '*) [ "$FAIL_DNAT" = 0 ];;
esac
""")
    for tool in (ss, iptables):
        tool.chmod(0o755)
    log = tmp_path / "rules"
    result = subprocess.run(
        [
            "bash",
            "-s",
            "--",
            "add",
            "test",
            "192.168.122.50",
            source,
            "25200",
            "25299",
            "192.0.2.10",
        ],
        input=_RULES.replace("/run/lock/broker-libvirt-ssh.lock", str(tmp_path / "lock")),
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "RULE_LOG": str(log),
            "FAIL_DNAT": str(int(fail_dnat)),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    rules = log.read_text().splitlines()
    assert f"-I FORWARD 1 -s {effective_source}" in rules[0]
    assert "--ctorigdstport 25202" in rules[0]
    assert "--dport 25202" in rules[1]
    if fail_dnat:
        assert result.returncode != 0
        assert "-D FORWARD" in rules[2]
    else:
        assert result.returncode == 0
        assert result.stdout.strip() == f"25202 {effective_source}"


def test_remove_forward_rules_by_owner_without_allocation_details(tmp_path):
    iptables = tmp_path / "iptables"
    iptables.write_text('''#!/bin/sh
case "$*" in
    *'-S PREROUTING')
        echo '-A PREROUTING -s 192.0.2.1/32 -m comment --comment "broker-test" -j DNAT'
        echo '-A PREROUTING -m comment --comment "broker-test-other" -j DNAT';;
    *'-S FORWARD')
        echo '-A FORWARD -d 192.168.122.50/32 -m comment --comment broker-test -j ACCEPT';;
    *) printf '%s\\n' "$*";;
esac
''')
    iptables.chmod(0o755)
    result = subprocess.run(
        ["bash", "-s", "--", "remove", "broker-test"],
        input=_RULES.replace("/run/lock/broker-libvirt-ssh.lock", str(tmp_path / "lock")),
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.splitlines() == [
        "-w 5 -t nat -D PREROUTING -s 192.0.2.1/32 -m comment --comment broker-test -j DNAT",
        "-w 5 -D FORWARD -d 192.168.122.50/32 -m comment --comment broker-test -j ACCEPT",
    ]


class FakeISO:
    def new(self, **kwargs):
        pass

    def add_fp(self, *args, **kwargs):
        pass

    def write_fp(self, stream):
        stream.write(b"complete-cloud-init-iso")

    def close(self):
        pass


class FakeStream:
    def __init__(self, fail=False):
        self.fail = fail
        self.data = bytearray()
        self.aborted = False
        self.finished = False

    def send(self, chunk):
        if self.fail:
            raise RuntimeError("upload failed")
        accepted = min(3, len(chunk))
        self.data.extend(chunk[:accepted])
        return accepted

    def abort(self):
        self.aborted = True

    def finish(self):
        self.finished = True


class FakeVolume:
    def __init__(self):
        self.deleted = False

    def upload(self, stream, offset, length, flags):
        pass

    def delete(self, flags=0):
        self.deleted = True


def make_bind(stream):
    volume = FakeVolume()
    pool = SimpleNamespace(createXML=lambda xml, flags: volume)
    connection = SimpleNamespace(
        isAlive=lambda: True,
        storagePoolLookupByName=lambda name: pool,
        newStream=lambda flags: stream,
    )
    bind = LibvirtBind.__new__(LibvirtBind)
    bind._local = threading.local()
    bind._local.conn = connection
    bind.storage_pool_name = "default"
    return bind, volume


def test_nat_lease_uses_the_configured_network(monkeypatch):
    monkeypatch.setattr(libvirt, "libvirt", SimpleNamespace(VIR_IP_ADDR_TYPE_IPV4=0))
    bind, _ = make_bind(None)
    bind.network_name = "default"
    network = SimpleNamespace(
        XMLDesc=lambda _: '<network><forward mode="nat"/></network>',
        DHCPLeases=lambda mac, _: [{"type": 0, "ipaddr": mac}],
    )
    bind.connection.networkLookupByName = lambda _: network
    domain = SimpleNamespace(
        XMLDesc=lambda: (
            """
        <domain><devices>
          <interface type='network'><source network='other'/><mac address='other'/></interface>
          <interface type='network'><source network='default'/><mac address='target'/></interface>
        </devices></domain>
    """
        )
    )
    assert bind.get_nat_interface(domain) == "target"
    assert bind.get_nat_lease_ip("target") == "target"
    network.XMLDesc = lambda _: '<network><forward mode="route"/></network>'
    assert bind.get_nat_interface(domain) is None


def test_cloud_init_upload_retries_short_writes(monkeypatch):
    monkeypatch.setitem(sys.modules, "pycdlib", SimpleNamespace(PyCdlib=FakeISO))
    stream = FakeStream()
    bind, volume = make_bind(stream)

    result = bind.create_cloud_init_iso("seed.iso", "meta", "user")

    assert result is volume
    assert bytes(stream.data) == b"complete-cloud-init-iso"
    assert stream.finished
    assert not volume.deleted


def test_cloud_init_upload_aborts_and_deletes_on_failure(monkeypatch):
    monkeypatch.setitem(sys.modules, "pycdlib", SimpleNamespace(PyCdlib=FakeISO))
    stream = FakeStream(fail=True)
    bind, volume = make_bind(stream)

    with pytest.raises(RuntimeError, match="upload failed"):
        bind.create_cloud_init_iso("seed.iso", "meta", "user")

    assert stream.aborted
    assert volume.deleted
