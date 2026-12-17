"""Regression tests for inventory transactions and positional identity."""

# ruff: noqa: D103, PLR2004

from pathlib import Path

from click.testing import CliRunner
import pytest
from ruamel.yaml import YAML

from broker.commands import cli
from broker.helpers import inventory as inv


@pytest.fixture
def inventory_file(tmp_path, monkeypatch, set_broker_dir):
    import importlib

    path = tmp_path / "inventory.yaml"
    monkeypatch.setattr(importlib.import_module("broker.settings"), "inventory_path", path)
    inv.update_inventory(add=[{"hostname": "a", "meta": {}}, {"hostname": "b", "meta": {}}])
    return path


def test_selection_preserves_identity():
    records = [{"name": "same"}, {"name": "same"}, {"hostname": "third"}]
    assert inv.select_inventory(records, "0,1", "@inv[::-1] | @inv[:]") == [
        (1, records[1]),
        (0, records[0]),
    ]
    assert inv.select_inventory(records, "2,0,2", "@inv[-1]") == [(2, records[2])]
    for selector in ("same", "unknown", "all,0", "0,", "99"):
        with pytest.raises(ValueError):
            inv.select_inventory(records, selector)


def test_bulk_validation_and_values(inventory_file):
    inv.mutate_inventory("all", "meta.value", False)
    assert [r["meta"]["value"] for r in inv.load_inventory()] == [False, False]
    before = inventory_file.read_bytes()
    with pytest.raises(ValueError):
        inv.mutate_inventory("all", "hostname", None)
    assert inventory_file.read_bytes() == before
    inv.mutate_inventory("all", "meta.value", unset=True)
    assert all(r["meta"] == {} for r in inv.load_inventory())


@pytest.mark.parametrize("failure", ["serialize", "replace"])
def test_atomic_failure(inventory_file, monkeypatch, failure):
    before = inventory_file.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("injected failure")

    monkeypatch.setattr(
        YAML if failure == "serialize" else Path,
        "dump" if failure == "serialize" else "replace",
        fail,
    )
    with pytest.raises(OSError):
        inv.update_inventory(add={"hostname": "new"})
    assert inventory_file.read_bytes() == before
    assert not list(inventory_file.parent.glob(".inventory-*"))
    assert not Path(f"{inventory_file}.lock").exists()


def test_sync_scopes_positions_and_empty(inventory_file):
    inv.update_inventory(
        add=[{"hostname": "remote", "_broker_provider": "P", "_broker_provider_instance": "other"}]
    )
    inv.reconcile_inventory([{"hostname": "x", "meta": {"local": True}}], "P", "one", True)
    inv.reconcile_inventory([{"hostname": "x", "meta": {"remote": True}}], "P", "one", True)
    assert inv.load_inventory()[3]["meta"] == {"local": True, "remote": True}
    inv.reconcile_inventory([], "P", "one", True, additive=True)
    assert len(inv.load_inventory()) == 4
    inv.reconcile_inventory([], "P", "one", True)
    assert [r["hostname"] for r in inv.load_inventory()] == ["a", "b", "remote"]


def test_sync_rejects_duplicates(inventory_file):
    before = inventory_file.read_bytes()
    with pytest.raises(ValueError):
        inv.reconcile_inventory([{"name": "x"}, {"name": "x"}], "P", None)
    assert inventory_file.read_bytes() == before


def test_cli_field_and_legacy(inventory_file):
    runner = CliRunner()
    result = runner.invoke(
        cli, ["inventory", "view", "all", "hostname", "--filter", "@inv[-1]", "--no-syntax"]
    )
    assert result.exit_code == 0, result.output
    assert "b" in result.output
    assert "Host1:" not in result.output
    result = runner.invoke(cli, ["inventory", "--list"])
    assert result.exit_code == 0, result.output
    assert "Deprecated" in result.output
    assert runner.invoke(cli, ["inventory", "--details", "view"]).exit_code != 0
    result = runner.invoke(cli, ["inventory", "set", "0", "meta.value", "null", "--yaml"])
    assert result.exit_code == 0, result.output
    assert inv.load_inventory()[0]["meta"]["value"] is None


@pytest.mark.parametrize("conflict", [False, True])
def test_editor_concurrency(inventory_file, monkeypatch, conflict):
    monkeypatch.delenv("BROKER_NON_INTERACTIVE", raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    retained = []

    def editor(filename):
        retained.append(Path(filename))
        document = YAML().load(Path(filename))
        document["meta"]["edited"] = True
        YAML().dump(document, Path(filename))
        inv.mutate_inventory("0" if conflict else "1", "meta.concurrent", True)

    monkeypatch.setattr("click.edit", editor)
    if conflict:
        with pytest.raises(ValueError, match="retained at"):
            inv.edit_inventory("0")
        assert retained[0].exists()
        retained[0].unlink()
        assert "edited" not in inv.load_inventory()[0]["meta"]
    else:
        assert inv.edit_inventory("0") == 1
        assert inv.load_inventory()[1]["meta"]["concurrent"] is True
        assert not retained[0].exists()


@pytest.mark.parametrize("value", ["null", "false", "0", "[1, 2]", "{nested: yes}"])
def test_typed_values(inventory_file, value):
    result = CliRunner().invoke(cli, ["inventory", "set", "all", "meta.value", value, "--yaml"])
    assert result.exit_code == 0, result.output
    expected = YAML().load(value)
    assert all(record["meta"]["value"] == expected for record in inv.load_inventory())


@pytest.mark.parametrize("path", ["meta..value", ".meta", "hostname.value"])
def test_invalid_paths_are_atomic(inventory_file, path):
    before = inventory_file.read_bytes()
    with pytest.raises((TypeError, ValueError)):
        inv.mutate_inventory("all", path, True)
    assert inventory_file.read_bytes() == before


@pytest.mark.parametrize("document", ["'0': {}", "true: {}", "1: {}", "[]", "0: {}\n---\n0: {}"])
def test_editor_rejects_document(inventory_file, monkeypatch, document):
    monkeypatch.delenv("BROKER_NON_INTERACTIVE", raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    before = inventory_file.read_bytes()
    retained = []

    def editor(filename):
        retained.append(Path(filename))
        retained[-1].write_text(document)

    monkeypatch.setattr("click.edit", editor)
    with pytest.raises(ValueError, match="retained at"):
        inv.edit_inventory("0")
    assert inventory_file.read_bytes() == before
    assert retained[0].exists()
    retained[0].unlink()


def test_empty_selection_does_not_write(inventory_file, monkeypatch):
    before = inventory_file.stat().st_mtime_ns
    assert inv.mutate_inventory("all", "meta.value", True, filter="False == @inv.hostname") == 0
    assert inventory_file.stat().st_mtime_ns == before


@pytest.mark.parametrize("options", [[], ["--list"], ["--details"], ["--raw"], ["hostname"]])
def test_render_modes_emit_raw_records(inventory_file, monkeypatch, options):
    from broker import commands, helpers

    monkeypatch.setattr(
        commands.settings.settings, "inventory_fields", {"Host": "hostname"}, raising=False
    )
    emissions = []
    monkeypatch.setattr(helpers, "emit", lambda *args, **kwargs: emissions.extend(args))
    result = CliRunner().invoke(cli, ["inventory", "view", "1", *options])
    assert result.exit_code == 0, result.output
    assert {"inventory": [inv.load_inventory()[1]]} in emissions
    assert "b" in result.output


def test_sync_argument_and_instance_resolution(monkeypatch, broker_settings):
    from broker.broker import Broker

    calls = []

    class Provider:
        def __init__(self, **kwargs):
            self.instance = "default"

        def get_inventory(self, *args):
            calls.append(args)
            return []

    monkeypatch.setitem(
        __import__("broker.broker", fromlist=["PROVIDERS"]).PROVIDERS, "TestProvider", Provider
    )
    reconciled = []
    monkeypatch.setattr(
        inv, "reconcile_inventory", lambda *args, **kwargs: reconciled.append((args, kwargs))
    )
    Broker.sync_inventory("TestProvider", broker_settings)
    Broker.sync_inventory("TestProvider:", broker_settings)
    assert calls == [(), ("",)]
    assert reconciled[0][0][2] == "default"
    assert reconciled[1][1]["additive"] is True
    with pytest.raises(ValueError, match="Unknown"):
        Broker.sync_inventory("TestProvider::missing", broker_settings)
    assert len(calls) == 2
