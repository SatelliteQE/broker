"""Tests for the Libvirt provider using a stubbed LibvirtBind (no libvirt-python required)."""

import json
import sys
import threading
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import click
import pytest

from broker import exceptions
from broker.binds.libvirt import LibvirtBind, _build_domain_xml, _select_address
from broker.broker import Broker
from broker.helpers import MockStub
from broker.providers.libvirt import Libvirt


class FakeVolume:
    """A minimal stand-in for a virStorageVol."""

    def __init__(self, name):
        self._name = name
        self.deleted = False

    def name(self):
        return self._name

    def delete(self, flags=0):
        self.deleted = True


class FakeDomain:
    """A minimal stand-in for a virDomain."""

    def __init__(self, name, xml=""):
        self._name = name
        self.active = False
        self._xml = xml

    def name(self):
        return self._name

    def isActive(self):
        return self.active

    def destroy(self):
        self.active = False

    def create(self):
        self.active = True

    def info(self):
        return [1, 2048 * 1024, 2048 * 1024, 2, 0]

    def XMLDesc(self):
        return self._xml

    def UUIDString(self):
        return ET.fromstring(self._xml).findtext("uuid")

    def setMetadata(self, _kind, xml, _prefix, ns, _flags):
        root = ET.fromstring(self._xml)
        metadata = root.find("metadata")
        metadata.remove(metadata.find(f"{{{ns}}}origin"))
        origin = ET.fromstring(xml)
        origin.tag = f"{{{ns}}}origin"
        metadata.append(origin)
        self._xml = ET.tostring(root, encoding="unicode")


class LibvirtApiStub(MockStub):
    """Stubs LibvirtBind's public surface.

    Stubbing for:
     - base_volume_exists / list_base_volumes
     - create_overlay_volume / delete_volume
     - build_domain_xml / define_domain / start_domain
     - lookup_domain / list_domains
     - get_domain_ip
     - destroy_domain / undefine_domain / get_domain_disk_volumes
     - domain_action
     - list_networks / list_pools
    """

    def __init__(self, **kwargs):
        self.domains = {}
        self.volumes = {}
        self.base_volumes = {"base.qcow2"}
        self.ip = "192.168.122.50"
        self.raise_on_get_ip = False
        self.last_action = None
        self.fail_start = False
        self.last_address_args = None
        self.cloud_init_user_data = None
        super().__init__(in_dict=kwargs)

    def base_volume_exists(self, name):
        return name in self.base_volumes

    def list_base_volumes(self):
        return list(self.base_volumes)

    def list_networks(self):
        return ["default"]

    def list_pools(self):
        return ["default"]

    def create_overlay_volume(self, base_volume_name, overlay_name, size_gib):
        vol = FakeVolume(overlay_name)
        self.volumes[overlay_name] = vol
        return vol

    def build_domain_xml(self, **kwargs):
        return (
            f"<domain><name>{kwargs['name']}</name><devices><disk><source pool='default' "
            f"volume='{kwargs['disk_name']}' /></disk></devices></domain>"
        )

    def define_domain(self, domain_xml):
        name = ET.fromstring(domain_xml).findtext("name")
        dom = FakeDomain(name, xml=domain_xml)
        self.domains[name] = dom
        return dom

    def start_domain(self, domain):
        if self.fail_start:
            raise RuntimeError("VM failed to start")
        domain.create()

    def lookup_domain(self, name):
        return self.domains.get(name)

    def get_domain_ip(self, domain, prefer_ipv6=False, ipv4_fallback=True):
        self.last_address_args = (prefer_ipv6, ipv4_fallback)
        if self.raise_on_get_ip:
            raise Exception("IP not yet available")
        return self.ip

    def get_nat_interface(self, _domain):
        return "52:54:00:00:00:01"

    def get_nat_lease_ip(self, _mac):
        return self.ip

    def create_cloud_init_iso(self, name, meta_data, user_data):
        self.cloud_init_user_data = user_data
        vol = FakeVolume(name)
        self.volumes[name] = vol
        return vol

    def attach_cloud_init_iso(self, domain_xml, iso_volume_name):
        root = ET.fromstring(domain_xml)
        devices = root.find("devices")
        if devices is None:
            devices = ET.SubElement(root, "devices")
        disk = ET.SubElement(devices, "disk", device="cdrom")
        ET.SubElement(disk, "source", pool="default", volume=iso_volume_name)
        return ET.tostring(root, encoding="unicode")

    def destroy_domain(self, domain):
        domain.destroy()

    def undefine_domain(self, domain):
        self.domains.pop(domain.name(), None)

    def get_domain_disk_volumes(self, domain):
        root = ET.fromstring(domain.XMLDesc())
        return [
            self.volumes[name]
            for source in root.findall("./devices/disk/source")
            if (name := source.get("volume")) in self.volumes
        ]

    def delete_volume(self, vol):
        vol.delete()
        self.volumes.pop(vol.name(), None)

    def domain_action(self, domain, action):
        self.last_action = (domain.name(), action)
        return action

    def list_domains(self, name_prefix=None):
        domains = list(self.domains.values())
        if name_prefix:
            domains = [d for d in domains if d.name().startswith(name_prefix)]
        return domains

    def get_broker_metadata(self, domain):
        """Return broker metadata for domains except those starting with 'external_'."""
        # Non-broker VMs (e.g., manually created) start with 'external_'
        # All others are considered broker-managed for testing purposes
        if domain.name().startswith("external_"):
            # Non-broker domain - no metadata
            return {}
        # Broker-managed domain with metadata
        root = ET.fromstring(domain.XMLDesc())
        origin = root.find("./metadata/{https://github.com/SatelliteQE/broker}origin")
        return {
            child.tag.split("}")[-1]: child.text for child in origin or [] if child.text is not None
        }


@pytest.fixture
def config_stub():
    libvirt_settings = MockStub(
        in_dict={
            "uri": "qemu:///system",
            "storage_pool": "default",
            "network": "default",
            "default_memory": 2048,
            "default_cpus": 2,
            "default_disk_size": 10,
            "virt_type": "kvm",
            "firmware": "bios",
            "dangling_behavior": "checkin",
            "default_username": None,
            "default_password": None,
            "default_key_filename": None,
            "auth_override": None,
            "name_prefix": None,
            "sync_unmanaged": False,
            "host_auth_method": None,
            "ssh_forward_source": None,
        }
    )
    ssh_settings = MockStub(
        in_dict={
            "HOST_IPV6": False,
            "HOST_IPV4_FALLBACK": True,
            "AUTH_METHOD": "key",
            "HOST_SSH_PORT": 22,
            "HOST_USERNAME": "root",
            "HOST_PASSWORD": "password",
            "HOST_SSH_KEY_FILENAME": "~/.ssh/id_rsa",
        }
    )
    return MockStub(in_dict={"LIBVIRT": libvirt_settings, "SSH": ssh_settings})


@pytest.fixture
def api_stub():
    return LibvirtApiStub()


@pytest.fixture
def libvirt_stub(api_stub, config_stub, monkeypatch):
    # Avoid real socket connections during checkout's SSH-readiness poll.
    monkeypatch.setattr(Libvirt, "_wait_for_ssh", lambda self, **endpoint: None)
    return Libvirt(bind=api_stub, broker_settings=config_stub)


@pytest.mark.parametrize("failure", [None, "lost reply", "unreachable"])
def test_forwarded_ssh_lifecycle(libvirt_stub, api_stub, monkeypatch, failure):
    cfg = libvirt_stub._settings.LIBVIRT
    cfg.update(
        uri="qemu+ssh://root@hypervisor.example/system",
        host_auth_method="basic",
    )
    assert libvirt_stub._resolve_creds()["password"] == "password"
    cfg.uri = cfg["uri"]
    cfg.default_password = "instance-password"
    monkeypatch.setitem(sys.modules, "libvirt", SimpleNamespace(
        VIR_DOMAIN_METADATA_ELEMENT=2, VIR_DOMAIN_AFFECT_CONFIG=2, VIR_DOMAIN_AFFECT_LIVE=1
    ))
    calls = []

    def change(uri, uuid, ip=None, source=None):
        assert uri == cfg.uri
        assert source is None
        calls.append((uuid, ip))
        if ip is not None:
            if failure == "lost reply":
                raise OSError(failure)
            return 25200, "192.0.2.10/32"

    def probe(hostname, port):
        assert (hostname, port) == ("hypervisor.example", 25200)
        if failure:
            raise OSError(failure)

    monkeypatch.setattr("broker.providers.libvirt.change_forward", change)
    monkeypatch.setattr(libvirt_stub, "_wait_for_ssh", probe)
    if not failure:
        result = libvirt_stub.checkout(libvirt_image="base.qcow2")
        host = libvirt_stub.construct_host(result, Broker().host_classes)
        assert host.password == "instance-password"
        assert host.key_filename is None
        assert host.to_dict()["port"] == 25200
        assert "password" not in host.to_dict()
        synced = libvirt_stub.get_inventory()[0]
        assert synced["hostname"] == "hypervisor.example"
        assert synced["port"] == 25200
        rebuilt = libvirt_stub.construct_host(None, Broker().host_classes, **synced)
        assert rebuilt.port == 25200
        libvirt_stub.release(rebuilt)
    else:
        with pytest.raises(OSError, match=failure):
            libvirt_stub.checkout(libvirt_image="base.qcow2")
    assert calls == [(calls[0][0], api_stub.ip), (calls[0][0], None)]
    assert not api_stub.domains


def test_remote_checkout_can_disable_forwarding(libvirt_stub, api_stub):
    """An explicit opt-out uses the guest IP, even on a remote NAT network."""
    cfg = libvirt_stub._settings.LIBVIRT
    cfg.uri = "qemu+ssh://root@hypervisor.example/system"
    cfg["ssh_forward"] = False
    cfg["ssh_forward_source"] = "192.0.2.0/24"
    result = libvirt_stub.checkout(libvirt_image="base.qcow2")
    assert result["hostname"] == api_stub.ip
    assert "port" not in result


def test_construct_host_from_checkout_result(libvirt_stub):
    bx = Broker()
    provider_params = {
        "hostname": "192.168.122.50",
        "ip": "192.168.122.50",
        "name": "broker_test_1234",
    }
    host = libvirt_stub.construct_host(provider_params, bx.host_classes)
    assert isinstance(host, bx.host_classes["host"])
    assert host.hostname == "192.168.122.50"
    assert host.ip == "192.168.122.50"
    assert host.name == "broker_test_1234"
    assert host._broker_provider == "Libvirt"
    assert host._prov_inst is libvirt_stub
    assert callable(host.release)


def test_construct_host_uses_checkout_auth_override(libvirt_stub):
    provider_params = {"hostname": "192.168.122.55", "ip": "192.168.122.55", "name": "vm"}
    host = libvirt_stub.construct_host(
        provider_params,
        Broker().host_classes,
        auth="guest:checkout-password",
    )
    assert host.username == "guest"
    assert host.password == "checkout-password"
    assert host.key_filename is None


def test_construct_host_reconstruction(libvirt_stub):
    bx = Broker()
    host = libvirt_stub.construct_host(
        None,
        bx.host_classes,
        name="broker_test_5678",
        hostname="192.168.122.51",
        _broker_provider="Libvirt",
    )
    assert host.name == "broker_test_5678"
    assert host.hostname == "192.168.122.51"


def test_construct_host_reconstruction_preserves_settings_auth_and_read_only(
    libvirt_stub, config_stub
):
    from broker.hosts import Host

    config_stub.SSH.AUTH_METHOD = "basic"
    host = libvirt_stub.construct_host(
        None,
        Broker().host_classes,
        name="external_vm",
        hostname="192.168.122.52",
        ip="192.168.122.52",
        _read_only=True,
        _broker_args={"auth": "guest:checkout-password"},
    )
    assert isinstance(host, Host)
    assert host._settings is config_stub
    assert host.username == "guest"
    assert host.password == "checkout-password"
    assert host.key_filename is None
    assert host.to_dict()["_read_only"] is True
    assert host.to_dict()["ip"] == "192.168.122.52"
    assert host.to_dict()["_broker_args"]["auth"] == "guest:checkout-password"

    restored = libvirt_stub.construct_host(None, Broker().host_classes, **host.to_dict())
    assert restored._read_only is True
    assert restored.password == "checkout-password"
    assert restored.to_dict()["_broker_args"] == {"auth": "guest:checkout-password"}


def test_host_uses_auth_method_and_explicit_credentials(config_stub):
    from broker.hosts import Host

    config_stub.SSH.AUTH_METHOD = "basic"
    host = Host(hostname="192.168.122.53", broker_settings=config_stub)
    assert host.password == config_stub.SSH.HOST_PASSWORD
    assert host.key_filename is None

    explicit = Host(hostname="192.168.122.54", broker_settings=config_stub, password="one-off")
    assert explicit.password == "one-off"
    assert explicit.key_filename is None


def test_checkout_image_overlay_success(libvirt_stub, api_stub):
    result = libvirt_stub.checkout(libvirt_image="base.qcow2")
    assert result["hostname"] == api_stub.ip
    assert result["ip"] == api_stub.ip
    assert result["name"] in api_stub.domains
    assert f"{result['name']}.qcow2" in api_stub.volumes


def test_basic_image_checkout_provisions_configured_login(libvirt_stub, api_stub):
    libvirt_stub._settings.LIBVIRT.update(host_auth_method="basic")
    libvirt_stub._settings.LIBVIRT.default_username = "root"
    libvirt_stub._settings.LIBVIRT.default_password = 'example:"password'

    result = libvirt_stub.checkout(libvirt_image="base.qcow2")

    assert f"{result['name']}_cidata.iso" in api_stub.volumes
    assert r'password: "example:\"password"' in api_stub.cloud_init_user_data
    assert "PermitRootLogin yes" in api_stub.cloud_init_user_data
    assert "password" not in api_stub.get_broker_metadata(api_stub.domains[result["name"]])


def test_checkout_custom_xml_success(libvirt_stub, api_stub, tmp_path):
    libvirt_stub._settings.LIBVIRT.update(host_auth_method="basic")
    xml_file = tmp_path / "custom.xml"
    xml_file.write_text("<domain><name>placeholder</name></domain>")
    result = libvirt_stub.checkout(libvirt_xml=str(xml_file))
    assert result["name"] in api_stub.domains
    assert result["name"] != "placeholder"
    assert api_stub.cloud_init_user_data is None


def test_custom_xml_checkin_preserves_unowned_volume(libvirt_stub, api_stub, tmp_path):
    shared = FakeVolume("shared-base.iso")
    api_stub.volumes[shared.name()] = shared
    xml_file = tmp_path / "custom.xml"
    xml_file.write_text(
        "<domain><devices><disk><source pool='default' volume='shared-base.iso' />"
        "</disk></devices></domain>"
    )

    result = libvirt_stub.checkout(libvirt_xml=str(xml_file))
    host = MockStub(in_dict={"name": result["name"], "_broker_args": {}})
    libvirt_stub.release(host)

    assert result["name"] not in api_stub.domains
    assert api_stub.volumes["shared-base.iso"] is shared
    assert not shared.deleted


def test_auth_checkout_injects_public_key_and_keeps_secrets_out_of_metadata(
    libvirt_stub, api_stub, tmp_path
):
    private_key = tmp_path / "id_ed25519"
    private_key.write_text("private-key-material")
    public_key = tmp_path / "id_ed25519.pub"
    public_key.write_text("ssh-ed25519 AAAATEST public-key")

    result = libvirt_stub.checkout(libvirt_image="base.qcow2", auth=str(private_key))
    domain = api_stub.domains[result["name"]]
    metadata = api_stub.get_broker_metadata(domain)

    assert "ssh-ed25519 AAAATEST public-key" in api_stub.cloud_init_user_data
    assert "private-key-material" not in api_stub.cloud_init_user_data
    assert "auth" not in metadata
    assert "owned_volumes" in metadata
    assert set(json.loads(metadata["owned_volumes"])) == {
        f"{result['name']}.qcow2",
        f"{result['name']}_cidata.iso",
    }


def test_checkout_failure_cleans_seed_and_overlay(libvirt_stub, api_stub, monkeypatch, tmp_path):
    key = tmp_path / "id_rsa"
    key.write_text("private-key")
    (tmp_path / "id_rsa.pub").write_text("ssh-ed25519 AAAATEST public-key")

    def fail_attachment(domain_xml, iso_name):
        raise RuntimeError("XML attachment failed")

    monkeypatch.setattr(api_stub, "attach_cloud_init_iso", fail_attachment)
    with pytest.raises(RuntimeError, match="XML attachment failed"):
        libvirt_stub.checkout(libvirt_image="base.qcow2", auth=str(key))
    assert api_stub.volumes == {}


def test_metadata_builder_excludes_arbitrary_credentials():
    metadata = Libvirt._build_metadata_from_kwargs(
        auth="guest:secret",
        password="secret",
        key_filename="/private/key",
        libvirt_image="base.qcow2",
        cpus=2,
    )
    assert metadata["libvirt_image"] == "base.qcow2"
    assert metadata["cpus"] == "2"
    assert not {"auth", "password", "key_filename"} & metadata.keys()


def test_snapshot_description_is_registered_as_a_click_option():
    def callback(**kwargs):
        pass

    for option in Libvirt._execute_options:
        callback = option(callback)
    command = click.command()(callback)
    assert "snapshot_description" in {param.name for param in command.params}


def test_failed_start_runs_dangling_cleanup(libvirt_stub, api_stub):
    api_stub.fail_start = True
    with pytest.raises(RuntimeError, match="VM failed to start"):
        libvirt_stub.checkout(libvirt_image="base.qcow2")
    assert api_stub.domains == {}
    assert api_stub.volumes == {}


def test_checkout_missing_image_raises_user_error(libvirt_stub):
    with pytest.raises(exceptions.UserError):
        libvirt_stub.checkout(libvirt_image="nope.qcow2")


def test_dangling_behavior_checkin_on_failure(libvirt_stub, api_stub):
    libvirt_stub._ip_poll_timeout = 0  # fail on first attempt, no retry delay
    api_stub.raise_on_get_ip = True
    with pytest.raises(Exception):
        libvirt_stub.checkout(libvirt_image="base.qcow2")
    assert api_stub.domains == {}
    assert api_stub.volumes == {}


def test_dangling_behavior_store_on_failure(libvirt_stub, api_stub, config_stub, monkeypatch):
    libvirt_stub._ip_poll_timeout = 0  # fail on first attempt, no retry delay
    config_stub.LIBVIRT.dangling_behavior = "store"
    api_stub.raise_on_get_ip = True
    stored = []
    monkeypatch.setattr(
        "broker.providers.libvirt.helpers.update_inventory",
        lambda add=None, remove=None: stored.extend(add or []),
    )
    with pytest.raises(Exception):
        libvirt_stub.checkout(libvirt_image="base.qcow2")
    assert len(stored) == 1
    assert stored[0]["deploy_failed"] is True
    assert stored[0]["name"] in api_stub.domains
    assert stored[0]["_broker_provider_instance"] == libvirt_stub.instance


def test_release_checkin(libvirt_stub, api_stub):
    result = libvirt_stub.checkout(libvirt_image="base.qcow2")
    host = MockStub(in_dict={})
    host.name = result["name"]
    host._broker_args = {}
    libvirt_stub.release(host)
    assert api_stub.domains == {}
    assert api_stub.volumes == {}


def test_release_idempotent_when_domain_missing(libvirt_stub):
    host = MockStub(in_dict={})
    host.name = "does-not-exist"
    host._broker_args = {}
    libvirt_stub.release(host)  # should not raise


def test_checkout_prefix_and_inventory_address_preferences(api_stub, config_stub, libvirt_stub):
    config_stub.LIBVIRT.name_prefix = "test"
    config_stub.SSH.HOST_IPV6 = True
    config_stub.SSH.HOST_IPV4_FALLBACK = False
    provider = Libvirt(bind=api_stub, broker_settings=config_stub)
    result = provider.checkout(libvirt_image="base.qcow2")
    assert result["name"].startswith("test_")

    provider.get_inventory()
    assert api_stub.last_address_args == (True, False)


def test_get_inventory(libvirt_stub, api_stub):
    libvirt_stub.checkout(libvirt_image="base.qcow2")
    # Get inventory without prefix filter (will use default username prefix)
    inventory = libvirt_stub.get_inventory()
    assert len(inventory) == 1
    assert inventory[0]["_broker_provider"] == "Libvirt"
    assert inventory[0]["hostname"] == api_stub.ip
    assert inventory[0]["ip"] == api_stub.ip


@pytest.mark.parametrize(
    "flag,expected",
    [
        ("images", ["base.qcow2"]),
        ("networks", ["default"]),
        ("pools", ["default"]),
    ],
)
def test_provider_help_flags(libvirt_stub, flag, expected):
    results = libvirt_stub.provider_help(**{flag: True})
    assert results == expected


def test_provider_help_domains_flag(libvirt_stub, api_stub):
    libvirt_stub.checkout(libvirt_image="base.qcow2")
    name = next(iter(api_stub.domains))
    results = libvirt_stub.provider_help(domains=True)
    assert results == [name]


@pytest.mark.parametrize(
    "action",
    ["power-off", "power-on", "hard-stop", "reboot", "reset", "pause", "resume"],
)
def test_execute_action_dispatch(libvirt_stub, api_stub, action):
    libvirt_stub.checkout(libvirt_image="base.qcow2")
    name = next(iter(api_stub.domains))
    result = libvirt_stub.execute(libvirt_action=action, host=name)
    assert result == action
    assert api_stub.last_action == (name, action)


def test_execute_unknown_domain_raises(libvirt_stub):
    with pytest.raises(exceptions.ProviderError):
        libvirt_stub.execute(libvirt_action="reboot", host="does-not-exist")


def test_execute_missing_target_raises(libvirt_stub):
    with pytest.raises(exceptions.UserError):
        libvirt_stub.execute(libvirt_action="reboot")


@pytest.mark.parametrize(
    "addresses,prefer_ipv6,ipv4_fallback,expected",
    [
        ([{"addr": "192.168.122.10", "family": "ipv4"}], False, True, "192.168.122.10"),
        (
            [
                {"addr": "192.168.122.10", "family": "ipv4"},
                {"addr": "fe80::1", "family": "ipv6"},
            ],
            False,
            True,
            "192.168.122.10",
        ),
        (
            [{"addr": "2001:db8::1", "family": "ipv6"}, {"addr": "127.0.0.1", "family": "ipv4"}],
            False,
            True,
            "2001:db8::1",
        ),
        (
            [
                {"addr": "192.168.122.10", "family": "ipv4"},
                {"addr": "2001:db8::1", "family": "ipv6"},
            ],
            True,
            True,
            "2001:db8::1",
        ),
        ([{"addr": "169.254.1.1", "family": "ipv4"}], False, True, None),
        (
            [{"addr": "2001:db8::1", "family": "ipv6"}],
            False,
            False,
            "2001:db8::1",
        ),
        (
            [
                {"addr": "0:0:0:0:0:0:0:1", "family": "ipv6"},
                {"addr": "2001:db8::1", "family": "ipv6"},
            ],
            True,
            False,
            "2001:db8::1",
        ),
    ],
)
def test_select_address(addresses, prefer_ipv6, ipv4_fallback, expected):
    assert (
        _select_address(addresses, prefer_ipv6=prefer_ipv6, ipv4_fallback=ipv4_fallback) == expected
    )


@pytest.mark.parametrize("firmware", ["bios", "efi"])
def test_build_domain_xml_portable(firmware):
    xml_str = _build_domain_xml(
        name="broker_test_1234",
        uuid_str="11111111-1111-1111-1111-111111111111",
        memory_mb=2048,
        vcpus=2,
        disk_name="broker_test_1234.qcow2",
        storage_pool="default",
        arch="x86_64",
        machine="q35",
        emulator="/usr/bin/qemu-system-x86_64",
        virt_type="kvm",
        firmware=firmware,
        network_name="default",
    )
    assert 'cpu mode="host-passthrough"' in xml_str
    if firmware == "efi":
        assert "<loader" in xml_str
        assert "<nvram" in xml_str
    else:
        assert "<loader" not in xml_str
        assert "<nvram" not in xml_str


def test_build_domain_xml_qemu_uses_emulated_cpu():
    xml_str = _build_domain_xml(
        name="qemu-test",
        uuid_str="11111111-1111-1111-1111-111111111111",
        memory_mb=1024,
        vcpus=1,
        disk_name="qemu-test.qcow2",
        storage_pool="default",
        arch="x86_64",
        machine="pc",
        emulator="/usr/bin/qemu-system-x86_64",
        virt_type="qemu",
        firmware="bios",
        network_name="default",
    )
    assert "<cpu" not in xml_str


def test_resolve_domain_target_uses_remote_host_architecture():
    capabilities = """
    <capabilities>
      <host><cpu><arch>aarch64</arch></cpu></host>
      <guest><os_type>hvm</os_type><arch name="x86_64"><domain type="qemu">
        <emulator>/usr/bin/qemu-x86_64</emulator><machine>pc</machine>
      </domain></arch></guest>
      <guest><os_type>hvm</os_type><arch name="aarch64"><domain type="qemu">
        <emulator>/usr/bin/qemu-aarch64</emulator><machine>virt</machine>
      </domain></arch></guest>
    </capabilities>
    """
    connection = SimpleNamespace(isAlive=lambda: True, getCapabilities=lambda: capabilities)
    bind = LibvirtBind.__new__(LibvirtBind)
    bind._local = threading.local()
    bind._local.conn = connection

    assert bind._resolve_domain_target("qemu") == (
        "aarch64",
        "virt",
        "/usr/bin/qemu-aarch64",
    )


def test_get_inventory_sync_unmanaged_disabled(libvirt_stub, api_stub):
    """Test that sync_unmanaged=False (default) excludes non-broker VMs from inventory."""
    # Create a broker-managed VM
    libvirt_stub.checkout(libvirt_image="base.qcow2")
    # Manually add a non-broker VM to the stub's domains
    non_broker_dom = FakeDomain("external_vm_1234")
    api_stub.domains["external_vm_1234"] = non_broker_dom

    # Get inventory - should only return broker-managed VM
    inventory = libvirt_stub.get_inventory()
    assert len(inventory) == 1
    # Verify it's the broker-managed VM (not the external one)
    assert not inventory[0]["name"].startswith("external_")
    assert "_read_only" not in inventory[0]
    assert "libvirt_image" in inventory[0]["_broker_args"]
    # Verify IP field is present
    assert "ip" in inventory[0]
    assert inventory[0]["ip"] == api_stub.ip


def test_get_inventory_sync_unmanaged_enabled(api_stub, monkeypatch):
    """Test that sync_unmanaged=True includes non-broker VMs with _read_only flag."""
    # Create config with sync_unmanaged enabled
    libvirt_settings = MockStub(
        in_dict={
            "uri": "qemu:///system",
            "storage_pool": "default",
            "network": "default",
            "default_memory": 2048,
            "default_cpus": 2,
            "default_disk_size": 10,
            "virt_type": "kvm",
            "firmware": "bios",
            "dangling_behavior": "checkin",
            "default_username": None,
            "default_password": None,
            "default_key_filename": None,
            "auth_override": None,
            "name_prefix": None,
            "sync_unmanaged": True,  # Enable sync_unmanaged
            "host_auth_method": None,
            "ssh_forward_source": None,
        }
    )
    ssh_settings = MockStub(
        in_dict={
            "HOST_IPV6": False,
            "HOST_IPV4_FALLBACK": True,
            "AUTH_METHOD": "key",
            "HOST_SSH_PORT": 22,
            "HOST_USERNAME": "root",
            "HOST_PASSWORD": "password",
            "HOST_SSH_KEY_FILENAME": "~/.ssh/id_rsa",
        }
    )
    config_stub = MockStub(in_dict={"LIBVIRT": libvirt_settings, "SSH": ssh_settings})

    # Create libvirt provider with updated config
    monkeypatch.setattr(Libvirt, "_wait_for_ssh", lambda self, **endpoint: None)
    libvirt_stub = Libvirt(bind=api_stub, broker_settings=config_stub)

    # Create a broker-managed VM
    libvirt_stub.checkout(libvirt_image="base.qcow2")
    # Manually add a non-broker VM to the stub's domains
    non_broker_dom = FakeDomain("external_vm_1234")
    api_stub.domains["external_vm_1234"] = non_broker_dom

    # Get inventory - should return both VMs
    inventory = libvirt_stub.get_inventory()
    assert len(inventory) == 2

    # Find broker and non-broker VMs in inventory
    broker_vm = next((vm for vm in inventory if not vm["name"].startswith("external_")), None)
    non_broker_vm = next((vm for vm in inventory if vm["name"] == "external_vm_1234"), None)

    # Verify broker VM has normal structure
    assert broker_vm is not None
    assert "_read_only" not in broker_vm
    assert "libvirt_image" in broker_vm["_broker_args"]
    assert "ip" in broker_vm
    assert broker_vm["ip"] == api_stub.ip

    # Verify non-broker VM is marked as read-only
    assert non_broker_vm is not None
    assert non_broker_vm["_read_only"] is True
    assert non_broker_vm["_broker_args"]["_synced_vm"] is True
    assert non_broker_vm["_broker_args"]["name"] == "external_vm_1234"
    assert "ip" in non_broker_vm
    assert non_broker_vm["ip"] == api_stub.ip


def test_checkin_read_only_host(libvirt_stub, api_stub, monkeypatch, capsys):
    """Test that checking in a read-only host skips release() and shows warning."""
    # Create a broker instance and a fake host with _read_only flag
    from broker.broker import Broker
    from broker.hosts import Host

    bx = Broker()
    host = Host(hostname="192.168.122.100", name="external_vm", _read_only=True)
    host._prov_inst = libvirt_stub

    # Mock the release method to track if it's called
    release_called = []

    def mock_release():
        release_called.append(True)

    host.release = mock_release

    # Perform checkin
    result = bx._checkin(host)

    # Verify release() was NOT called
    assert len(release_called) == 0

    # Verify warning message was logged
    captured = capsys.readouterr()
    assert "read-only" in captured.out.lower() or "read-only" in captured.err.lower()

    # Verify host was still returned (for inventory removal)
    assert result is host
