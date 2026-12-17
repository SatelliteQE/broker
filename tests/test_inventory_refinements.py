"""Display, editor shape, and configured-provider sync regressions."""

# ruff: noqa: D103
from pathlib import Path
from types import SimpleNamespace

from click.testing import CliRunner
import pytest
from ruamel.yaml import YAML

from broker import commands, exceptions
from broker.broker import Broker
from broker.helpers import inventory as inv


@pytest.fixture
def records(monkeypatch):
    monkeypatch.setattr(
        commands.settings.settings, "inventory_fields", {"Host": "hostname"}, raising=False
    )
    inv.update_inventory(
        add=[
            {"hostname": "a", "notes": {"owner": "alice"}, "end_time": "1700000000"},
            {"hostname": "b", "notes": {"owner": "bob"}},
        ]
    )


@pytest.mark.parametrize(
    "hosts,labels", [(None, False), ("0", False), ("all", True), ("0,1", True)]
)
def test_view_defaults(records, hosts, labels):
    args = ["inventory", "view"] + ([hosts] if hosts else []) + ["--no-syntax"]
    result = CliRunner().invoke(commands.cli, args)
    assert result.exit_code == 0, result.output
    assert ("Host0:" in result.output) == labels
    assert ("Inventory" in result.output) == (hosts is None)


@pytest.mark.parametrize("value", [None, False, 0, [1, 2], {"key": "value"}, "alice"])
def test_field_editor_roundtrip(records, monkeypatch, value):
    monkeypatch.delenv("BROKER_NON_INTERACTIVE", raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    inv.mutate_inventory("0", "notes.owner", value)

    def editor(filename):
        assert YAML(typ="safe").load(Path(filename)) == value
        Path(filename).write_text("null\n")

    monkeypatch.setattr("click.edit", editor)
    assert inv.edit_inventory("0", "notes.owner") == (0 if value is None else 1)
    assert inv.load_inventory()[0]["notes"]["owner"] is None


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Host0: alice",
        "0: alice\n1: bob",
        "Host0: alice\nHost2: bob",
        "---\nHost0: alice\nHost1: bob\n---\nnull",
    ],
)
def test_multihost_editor_rejects_labels(records, monkeypatch, text):
    monkeypatch.delenv("BROKER_NON_INTERACTIVE", raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    files = []

    def editor(filename):
        files.append(Path(filename))
        files[-1].write_text(text)

    monkeypatch.setattr("click.edit", editor)
    with pytest.raises(ValueError, match="retained at"):
        inv.edit_inventory("all", "notes.owner")
    files[0].unlink()
    assert inv.load_inventory()[0]["notes"]["owner"] == "alice"


def test_multi_editor_order_and_noop(records, monkeypatch):
    monkeypatch.delenv("BROKER_NON_INTERACTIVE", raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr(
        "click.edit", lambda filename: Path(filename).write_text("Host1: bob\nHost0: alice\n")
    )
    assert inv.edit_inventory("all", "notes.owner") == 0


@pytest.mark.parametrize(
    "value", [None, False, 0, [1, 2], {"key": "value"}, "false", "null", "0", ""]
)
def test_field_view_preserves_value(records, value):
    inv.mutate_inventory("0", "notes.owner", value)
    result = CliRunner().invoke(
        commands.cli, ["inventory", "view", "0", "notes.owner", "--no-syntax"]
    )
    assert result.exit_code == 0, result.output
    parsed = YAML(typ="safe").load(result.output)
    assert parsed == value
    assert type(parsed) is type(value)


def test_field_view_shows_na_for_missing_paths(records):
    inv.mutate_inventory("1", "notes", unset=True)
    result = CliRunner().invoke(
        commands.cli, ["inventory", "view", "all", "notes.owner", "--no-syntax"]
    )
    assert result.exit_code == 0, result.output
    assert YAML(typ="safe").load(result.output) == {"Host0": "alice", "Host1": "N/A"}


def test_raw_and_field_modes(records, monkeypatch):
    def no_syntax(*args, **kwargs):
        pytest.fail("raw must not construct Syntax")

    monkeypatch.setattr(commands, "Syntax", no_syntax)
    result = CliRunner().invoke(commands.cli, ["inventory", "view", "0", "--raw"])
    assert result.exit_code == 0, result.output
    assert "1700000000" in result.output
    result = CliRunner().invoke(
        commands.cli,
        ["inventory", "view", "all", "notes.owner", "--filter", "@inv[-1]", "--no-syntax"],
    )
    assert result.exit_code == 0, result.output
    assert "bob" in result.output and "Host1:" not in result.output


@pytest.mark.parametrize("alias", ["all", "ALL"])
def test_sync_all_continues(monkeypatch, broker_settings, alias):
    import broker.broker as module

    calls = []

    class First:
        def __init__(self, **kwargs):
            self.instance = "default"

        def get_inventory(self):
            calls.append("First")
            raise RuntimeError("unsupported")

    class Second(First):
        def get_inventory(self):
            calls.append("Second")
            return [{"hostname": "synced"}]

    class Unconfigured(First):
        pass

    monkeypatch.setattr(
        module, "PROVIDERS", {"First": First, "Unconfigured": Unconfigured, "Second": Second}
    )
    broker_settings.set("First", {"enabled": True})
    broker_settings.set("Second", {"enabled": True})
    with pytest.raises(exceptions.BrokerError, match=r"First.*unsupported"):
        Broker.sync_inventory(alias, broker_settings)
    assert calls == ["First", "Second"]
    assert inv.load_inventory()[0]["_broker_provider_instance"] == "default"


@pytest.mark.parametrize("alias", ["all:x", "ALL::instance"])
def test_sync_alias_suffix(alias):
    with pytest.raises(ValueError, match="stand alone"):
        Broker.sync_inventory(alias)


@pytest.mark.parametrize("legacy", [False, True])
def test_partial_sync_renders_once(records, monkeypatch, legacy):
    def fail(provider):
        raise exceptions.BrokerError("failed provider")

    monkeypatch.setattr(Broker, "sync_inventory", fail)
    result = CliRunner().invoke(
        commands.cli, ["inventory", "--sync", "all"] if legacy else ["inventory", "sync", "all"]
    )
    assert result.exit_code != 0
    assert result.output.count("┏") == 1
    assert ("Deprecated" in result.output) == legacy


def test_sync_no_configured_providers(monkeypatch, broker_settings):
    import broker.broker as module

    monkeypatch.setattr(module, "PROVIDERS", {})
    assert Broker.sync_inventory("all", broker_settings) is None


def test_container_inventory_uses_default_prefix():
    from broker.providers.container import Container

    provider = SimpleNamespace(
        _name_prefix="broker-", runtime=SimpleNamespace(containers=[SimpleNamespace(name="other")])
    )
    assert Container.get_inventory(provider) == []


def test_ansible_tower_sync_fetches_all_host_pages():
    from broker.providers.ansible_tower import AnsibleTower

    last_page = 3

    def get_related(name, *, page, **kwargs):
        assert name == "hosts"
        return SimpleNamespace(
            results=[{"hostname": f"host{page}"}], next="/next" if page < last_page else None
        )

    inventory = SimpleNamespace(name="owner-inventory", get_related=get_related)
    endpoint = SimpleNamespace(get=lambda **kwargs: SimpleNamespace(results=[inventory]))
    provider = SimpleNamespace(
        username="owner", _v2=SimpleNamespace(inventory=endpoint), _compile_host_info=lambda r: r
    )
    assert AnsibleTower.get_inventory(provider) == [
        {"hostname": "host1"},
        {"hostname": "host2"},
        {"hostname": "host3"},
    ]


def test_checkin_keeps_same_name_in_other_instance(monkeypatch, broker_settings):
    records = [
        {
            "hostname": "web.example",
            "name": "web",
            "_broker_provider": "TestProvider",
            "_broker_provider_instance": instance,
        }
        for instance in ("test1", "test2")
    ]
    inv.update_inventory(add=records)
    broker = Broker(broker_settings=broker_settings)
    broker._hosts = [broker.reconstruct_host(record.copy()) for record in records]
    failed_host = broker._hosts[1]

    def checkin(host):
        if host is failed_host:
            raise RuntimeError("release failed")

    monkeypatch.setattr(broker, "_checkin", checkin)
    with pytest.raises(Broker.BrokerError, match="release failed"):
        broker.checkin()
    assert broker._hosts == [failed_host]
    assert inv.load_inventory() == [records[1]]


def test_filtered_checkin_uses_full_inventory_ids(records, monkeypatch):
    inv.update_inventory(add={"hostname": "c"})
    removed = []
    monkeypatch.setattr(Broker, "reconstruct_host", lambda self, record: record)
    monkeypatch.setattr(Broker, "checkin", lambda self, **kwargs: removed.extend(self._hosts))
    result = CliRunner().invoke(commands.cli, ["checkin", "1", "--filter", "@inv[1:]"])
    assert result.exit_code == 0, result.output
    assert [record["hostname"] for record in removed] == ["b"]


def test_sync_preserves_omitted_nulls_and_updates_scalar_types():
    inv.update_inventory(
        add={
            "hostname": "a",
            "_broker_provider": "P",
            "local": None,
            "meta": {"ignore_null": "keep", "local": None, "flag": False},
        }
    )
    inv.reconcile_inventory(
        [{"hostname": "a", "meta": {"ignore_null": None, "flag": 0}}], "P", None
    )
    record = inv.load_inventory()[0]
    assert record["local"] is None
    assert record["meta"]["local"] is None
    assert record["meta"]["ignore_null"] == "keep"
    assert record["meta"]["flag"] == 0 and record["meta"]["flag"] is not False
    inv.reconcile_inventory([{"hostname": "a", "meta": {"flag": False}}], "P", None)
    assert inv.load_inventory()[0]["meta"]["flag"] is False


def test_set_and_edit_save_type_only_changes(records, monkeypatch):
    monkeypatch.delenv("BROKER_NON_INTERACTIVE", raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    inv.mutate_inventory("0", "notes.flag", False)
    inv.mutate_inventory("0", "notes.flag", 0)
    flag = inv.load_inventory()[0]["notes"]["flag"]
    assert flag == 0 and flag is not False
    monkeypatch.setattr("click.edit", lambda filename: Path(filename).write_text("false\n"))
    assert inv.edit_inventory("0", "notes.flag") == 1
    assert inv.load_inventory()[0]["notes"]["flag"] is False


def test_editor_rejects_type_only_conflict(records, monkeypatch):
    monkeypatch.delenv("BROKER_NON_INTERACTIVE", raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    inv.mutate_inventory("0", "notes.flag", False)

    def editor(filename):
        Path(filename).write_text("carol\n")
        inv.mutate_inventory("0", "notes.flag", 0)

    monkeypatch.setattr("click.edit", editor)
    with pytest.raises(ValueError, match="Inventory changed during editing") as exc_info:
        inv.edit_inventory("0", "notes.owner")
    Path(str(exc_info.value).split("retained at ")[1]).unlink()
    assert inv.load_inventory()[0]["notes"]["owner"] == "alice"


def test_missing_editor_field_fails_before_opening(records, monkeypatch):
    monkeypatch.delenv("BROKER_NON_INTERACTIVE", raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("click.edit", lambda **kwargs: pytest.fail("editor must not open"))
    with pytest.raises(ValueError, match=r"Missing path: notes\.flag"):
        inv.edit_inventory("0", "notes.flag")


def test_legacy_details_keeps_numeric_mapping_and_takes_precedence(records):
    result = CliRunner().invoke(
        commands.cli, ["inventory", "--list", "--details", "--filter", "@inv[-1]"]
    )
    assert result.exit_code == 0, result.output
    assert "Deprecated" in result.stderr
    assert YAML(typ="safe").load(result.stdout) == {0: inv.load_inventory()[1]}
