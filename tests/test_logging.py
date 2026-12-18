"""Tests for settings logging and CLI redaction."""

import logging

from broker.broker import Broker
from broker.hosts import Host
from broker.logging import redacting_filter
from broker.providers.test_provider import TestProvider as FakeProvider


def test_debug_settings_are_redacted_in_library_mode(broker_settings, caplog):
    """Scrub settings before sending them to an application's logging handlers."""
    broker_settings.set("LIBVIRT", {"DEFAULT_PASSWORD": "libvirt-secret", "uri": "qemu:///system"})
    broker_settings.set("FOREMAN", {"foreman_password": "foreman-secret"})
    broker_settings.set("ANSIBLETOWER", {"instances": {"example": {"TOKEN": "tower-secret"}}})

    with caplog.at_level(logging.DEBUG):
        Broker(broker_settings=broker_settings)
        FakeProvider(broker_settings=broker_settings)

    assert "Using local settings object" in caplog.text
    assert "provider using custom settings object" in caplog.text
    assert "qemu:///system" in caplog.text
    assert "******" in caplog.text
    assert all(
        secret not in caplog.text for secret in ("libvirt-secret", "foreman-secret", "tower-secret")
    )
    assert broker_settings.LIBVIRT.DEFAULT_PASSWORD == "libvirt-secret"


def test_host_logs_keep_details_without_credentials(broker_settings, caplog):
    with caplog.at_level(logging.DEBUG):
        host = Host(
            broker_settings=broker_settings,
            hostname="hypervisor.example",
            port=25200,
            password="guest-secret",
        )
        logging.getLogger(__name__).debug("Checking in %r", host)

    assert "Constructing host using kwargs=" in caplog.text
    assert "'port': 25200" in caplog.text
    assert "Checking in Host(" in caplog.text
    assert "guest-secret" not in caplog.text
    assert host.password == "guest-secret"


def test_filter_redacts_structured_log_arguments():
    """A handler can redact mapping arguments from a child logger."""
    record = logging.LogRecord(
        "broker.child",
        logging.DEBUG,
        __file__,
        1,
        "%s",
        ({"nested": ({"API_TOKEN": "secret"},), "auth_override": "user:secret"},),
        None,
    )
    assert redacting_filter.filter(record)
    assert "secret" not in record.getMessage()
    assert "******" in record.getMessage()
