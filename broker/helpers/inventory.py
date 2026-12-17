"""Inventory management utilities."""

from collections.abc import Mapping
from copy import deepcopy
import logging
import os
from pathlib import Path
import tempfile

from ruamel.yaml import YAML

from broker.helpers.dict_utils import dict_from_paths, merge_dicts
from broker.helpers.file_utils import load_file
from broker.helpers.misc import format_host_time_value

yaml = YAML()
yaml.default_flow_style = False
yaml.sort_keys = False

SPECIAL_INVENTORY_FIELDS = {}  # use the _special_inventory_field decorator to add new fields


def _special_inventory_field(action_name):
    """Register inventory field actions."""

    def decorator(func):
        SPECIAL_INVENTORY_FIELDS[action_name] = func
        return func

    return decorator


def load_inventory(filter=None):
    """Load all local hosts in inventory.

    :param filter: A filter string to apply to the inventory.

    :return: list of dictionaries
    """
    from broker.helpers.file_utils import FileLock
    from broker.helpers.results import eval_filter
    from broker.settings import inventory_path

    with FileLock(inventory_path):
        inv_data = load_file(inventory_path, warn=False)
        if inv_data and filter:
            inv_data = eval_filter(inv_data, filter)
    return inv_data or []


def update_inventory(add=None, remove=None):
    """Update list of local hosts in the checkout interface.

    :param add: list of dictionaries representing new hosts
    :param remove: list of hostnames, names, or provider-scoped record identities

    :return: no return value
    """
    from dynaconf.utils.boxing import DynaBox

    from broker.helpers.file_utils import FileLock
    from broker.settings import inventory_path

    # Configure ruamel yaml representer for Dynabox
    yaml.representer.add_representer(
        DynaBox,
        lambda dumper, data: dumper.represent_dict(dict(data)),
    )

    if add and not isinstance(add, list):
        add = [add]
    elif not add:
        add = []
    if remove and not isinstance(remove, list):
        remove = [remove]
    for record in add:
        validate_record(record)

    with FileLock(inventory_path):
        # Entire read-modify-write cycle under lock
        inv_data = load_file(inventory_path, warn=False) or []

        if remove:
            for i in reversed(range(len(inv_data))):
                host = inv_data[i]
                if any(_matches_removal(host, target) for target in remove):
                    # iterate through new hosts and update with old host data if it would nullify
                    for new_host in add:
                        if any(
                            host.get(key) and host.get(key) == new_host.get(key)
                            for key in ("hostname", "name")
                        ):
                            # update missing data in the new_host with the old_host data
                            # new_host values take precedence over old host data
                            new_host.update(merge_dicts(host, new_host))
                    del inv_data[i]
        if add:
            inv_data.extend(add)

        _atomic_write(inv_data)


def _matches_removal(record, target):
    if not isinstance(target, Mapping):
        return any(record.get(key) and record[key] == target for key in ("hostname", "name"))
    if any(
        record.get(key) != target.get(key)
        for key in ("_broker_provider", "_broker_provider_instance")
    ):
        return False
    key = "hostname" if record.get("hostname") and target.get("hostname") else "name"
    return bool(record.get(key)) and record[key] == target.get(key)


def flip_provider_actions(provider_actions):
    """Flip the mapping of actions->provider to provider->actions."""
    flipped = {}
    for action, (provider, _) in provider_actions.items():
        provider_name = provider.__name__
        if provider_name not in flipped:
            flipped[provider_name] = []
        flipped[provider_name].append(action)
    return flipped


def inventory_fields_to_dict(inventory_fields, host_dict, **extras):
    """Convert a dicionary-like representation of inventory fields to a resolved dictionary.

    inventory fields, as set in the config look like this, in yaml:
    inventory_fields:
        Host: hostname | name
        Provider: _broker_provider
        Action: $action
        OS: os_distribution os_distribution_version

    We then process that into a dictionary with inventory values like this:
    {
        "Host": "some.test.host",
        "Provider": "AnsibleTower",
        "Action": "deploy-rhel",
        "OS": "RHEL 8.4"
    }

    Notes: The special syntax use in Host and Action fields <$action> is a special keyword that
    represents a more complex field resolved by Broker.
    Also, the Host field represents a priority  order of single values,
    so if hostname is not present, name will be used.
    Finally, spaces between values are preserved. This lets us combine multiple values in a single field.
    """
    return {
        name: _resolve_inv_field(field, host_dict, **extras)
        for name, field in inventory_fields.items()
    }


def _resolve_inv_field(field, host_dict, **extras):
    """Real functionality for inventory_fields_to_dict, allows recursive evaluation."""
    # Users can specify multiple values to try in order of priority, so evaluate each
    if "|" in field:
        resolved = [_resolve_inv_field(f.strip(), host_dict, **extras) for f in field.split("|")]
        for val in resolved:
            if val and val != "Unknown":
                return val
        return "Unknown"
    # Users can combine multiple values in a single field, so evaluate each
    if " " in field:
        return " ".join(_resolve_inv_field(f, host_dict, **extras) for f in field.split())
    # Some field values require special handling beyond what the existing syntax allows
    if special_field_func := SPECIAL_INVENTORY_FIELDS.get(field):
        return special_field_func(host_dict, **extras)
    # Otherwise, try to get the value from the host dictionary
    result = dict_from_paths(host_dict, {"_": field}, sep=".")["_"]
    if result is not None and field.endswith("_time"):
        return format_host_time_value(result)
    return result or "Unknown"


@_special_inventory_field("$action")
def get_host_action(host_dict, provider_actions=None, **_):
    """Get a more focused set of fields from the host inventory."""
    if not provider_actions:
        return "$actionError"
    # Flip the mapping of actions->provider to provider->actions
    flipped_actions = {}
    for action, (provider, _) in provider_actions.items():
        provider_name = provider.__name__
        if provider_name not in flipped_actions:
            flipped_actions[provider_name] = []
        flipped_actions[provider_name].append(action)
    # Get the host's action, based on its provider
    provider = host_dict.get("_broker_provider")
    for opt in flipped_actions.get(provider, []):
        if action := (host_dict.get("_broker_args") or {}).get(opt):
            return action
    return "Unknown"


def humanize_inventory_times(host_dict):
    """Return a copy of host_dict with all ``*_time`` field values formatted for humans.

    Fields whose names end with ``_time`` and whose values are numeric strings are
    converted using :func:`format_host_time_value`.  Nested dicts are processed
    recursively; other values are left unchanged.
    """
    result = {}
    for key, value in host_dict.items():
        if isinstance(value, dict):
            result[key] = humanize_inventory_times(value)
        elif isinstance(key, str) and key.endswith("_time") and value is not None:
            result[key] = format_host_time_value(value)
        else:
            result[key] = value
    return result


def _atomic_write(records):
    """Replace inventory only after successful serialization; caller holds its lock."""
    from dynaconf.utils.boxing import DynaBox

    from broker.settings import inventory_path

    writer = YAML()
    writer.representer.add_representer(
        DynaBox, lambda dumper, data: dumper.represent_dict(dict(data))
    )
    inventory_path.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix=".inventory-", suffix=".yaml", dir=inventory_path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            if inventory_path.exists():
                os.fchmod(stream.fileno(), inventory_path.stat().st_mode & 0o777)
            writer.dump(records, stream)
            stream.flush()
            os.fsync(stream.fileno())
        Path(filename).replace(inventory_path)
    finally:
        Path(filename).unlink(missing_ok=True)


def validate_record(record):
    """Validate new or modified records, not unrelated legacy data."""
    if not isinstance(record, Mapping) or not any(
        isinstance(record.get(key), str) and record[key].strip() for key in ("hostname", "name")
    ):
        raise ValueError("Each host requires a nonempty hostname or name")
    if "_broker_args" in record and not isinstance(record["_broker_args"], Mapping):
        raise ValueError("_broker_args must be a mapping")


def select_inventory(records, hosts="all", filter=None):
    """Resolve selectors before filtering, retaining original positional IDs."""
    from broker.helpers.results import MockStub, _execute_filter

    tokens = hosts.split(",")
    if any(not token for token in tokens) or ("all" in tokens and tokens != ["all"]):
        raise ValueError("all must appear alone; empty selectors are invalid")
    selected = set()
    for token in tokens:
        if token == "all":
            selected.update(range(len(records)))
            continue
        matches = (
            [int(token)]
            if token.isdecimal() and int(token) < len(records)
            else []
            if token.isdecimal()
            else [
                i
                for i, host in enumerate(records)
                if token in (host.get("hostname"), host.get("name"))
            ]
        )
        if len(matches) != 1:
            raise ValueError(f"Unknown or ambiguous host selector: {token}")
        selected.update(matches)
    handles = [(i, record) for i, record in enumerate(records) if i in selected]
    if filter:
        objects = [MockStub(record) for _, record in handles]
        identities = {id(obj): handle for obj, handle in zip(objects, handles)}
        handles = []
        seen = set()
        for obj in _execute_filter(objects, filter):
            if id(obj) not in identities:
                raise ValueError("Filter must return inventory records")
            handle = identities[id(obj)]
            if handle[0] not in seen:
                handles.append(handle)
                seen.add(handle[0])
    return handles


def path_parent(record, path, create=False):
    """Resolve a mapping path, optionally creating missing parent mappings."""
    keys = path.split(".")
    if not all(keys):
        raise ValueError("Path must contain nonempty mapping keys")
    current = record
    for key in keys[:-1]:
        if not isinstance(current, Mapping):
            raise TypeError(f"Path traverses a non-mapping: {path}")
        if key not in current:
            if not create:
                raise ValueError(f"Missing path: {path}")
            current[key] = {}
        current = current[key]
    if not isinstance(current, Mapping):
        raise TypeError(f"Path traverses a non-mapping: {path}")
    return current, keys[-1]


def field_value(record, path):
    """Read an existing mapping path."""
    parent, key = path_parent(record, path)
    if key not in parent:
        raise ValueError(f"Missing path: {path}")
    return parent[key]


def _scalar_type(value):
    # YAML's round-trip loader subclasses some scalars to remember their spelling.
    return next((kind for kind in (bool, int, float, str) if isinstance(value, kind)), type(value))


def _same_yaml(left, right):
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        left = {(_scalar_type(key), key): value for key, value in left.items()}
        right = {(_scalar_type(key), key): value for key, value in right.items()}
        return left.keys() == right.keys() and all(
            _same_yaml(left[key], right[key]) for key in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_same_yaml(a, b) for a, b in zip(left, right))
    return _scalar_type(left) is _scalar_type(right) and left == right


def mutate_inventory(hosts, path, value=None, filter=None, unset=False):
    """Validate a complete bulk change before one atomic commit."""
    from broker.helpers.file_utils import FileLock
    from broker.settings import inventory_path

    with FileLock(inventory_path):
        original = load_file(inventory_path, warn=False) or []
        records = deepcopy(original)
        selected = select_inventory(records, hosts, filter)
        for _, record in selected:
            if unset:
                field_value(record, path)
            parent, key = path_parent(record, path, create=not unset)
            if unset:
                del parent[key]
            else:
                parent[key] = deepcopy(value)
            validate_record(record)
        if not _same_yaml(records, original):
            _atomic_write(records)
        return len(selected)


def inventory_document(selected, path=None, raw=False, *, missing_ok=True):
    """Shape selected values for both display and editor snapshots."""
    values = []
    for i, record in selected:
        if path:
            try:
                value = field_value(record, path)
            except ValueError as err:
                if not missing_ok or str(err) != f"Missing path: {path}":
                    raise
                value = "N/A"
        else:
            value = record if raw else humanize_inventory_times(record)
        values.append((f"Host{i}", value))
    return values[0][1] if len(values) == 1 else dict(values)


def edit_inventory(hosts, path=None, filter=None):
    """Edit a private snapshot, rejecting conflicts on complete selected records."""
    import sys

    import click

    from broker.helpers.file_utils import FileLock
    from broker.settings import inventory_path

    if os.environ.get("BROKER_NON_INTERACTIVE") or not sys.stdin.isatty():
        raise ValueError("Inventory editing requires interactive mode")
    with FileLock(inventory_path):
        selected = deepcopy(
            select_inventory(load_file(inventory_path, warn=False) or [], hosts, filter)
        )
        document = inventory_document(selected, path, raw=True, missing_ok=False)
    if not selected:
        return 0
    fd, filename = tempfile.mkstemp(prefix="broker-inventory-", suffix=".yaml")
    try:
        with os.fdopen(fd, "w") as stream:
            YAML().dump(document, stream)
        click.edit(filename=filename)
        documents = list(YAML(typ="safe").load_all(Path(filename)))
        if len(documents) != 1:
            raise ValueError("Editor requires exactly one YAML document")
        edited = documents[0]
        if len(selected) > 1 and (
            not isinstance(edited, Mapping) or edited.keys() != document.keys()
        ):
            raise ValueError("Editor document must retain exactly the original Host<ID> labels")
        if _same_yaml(edited, document):
            Path(filename).unlink()
            return 0
        with FileLock(inventory_path):
            latest = load_file(inventory_path, warn=False) or []
            for i, captured in selected:
                if i >= len(latest) or not _same_yaml(latest[i], captured):
                    raise ValueError("Inventory changed during editing; save aborted")
                replacement = deepcopy(captured)
                if path:
                    parent, key = path_parent(replacement, path)
                    parent[key] = edited if len(selected) == 1 else edited[f"Host{i}"]
                else:
                    replacement = edited if len(selected) == 1 else edited[f"Host{i}"]
                validate_record(replacement)
                latest[i] = replacement
            _atomic_write(latest)
    except Exception as err:
        raise ValueError(f"{err}. Edited file retained at {filename}") from err
    Path(filename).unlink()
    return len(selected)


def _merge_sync_record(stored, incoming):
    merged = dict(stored)
    for key, value in incoming.items():
        if value is None:
            continue
        if isinstance(value, Mapping) and isinstance(previous := stored.get(key), Mapping):
            merged[key] = _merge_sync_record(previous, value)
        else:
            merged[key] = value
    return merged


def reconcile_inventory(incoming, provider, instance, named_instances=False, additive=False):  # noqa: PLR0912, PLR0915
    """Reconcile exactly one provider instance, preserving matched positions."""
    from broker.helpers.file_utils import FileLock
    from broker.settings import inventory_path

    if not isinstance(incoming, list):
        raise TypeError("Provider inventory must be a list")
    incoming = deepcopy(incoming)
    for record in incoming:
        validate_record(record)
        for key, expected in (
            ("_broker_provider", provider),
            ("_broker_provider_instance", instance),
        ):
            if key in record and record[key] != expected:
                raise ValueError(f"Conflicting provider provenance: {key}")
            record[key] = expected
    for key in ("hostname", "name"):
        identities = [r[key] for r in incoming if isinstance(r.get(key), str) and r[key]]
        if len(identities) != len(set(identities)):
            raise ValueError(f"Duplicate incoming {key}")
    with FileLock(inventory_path):
        original = load_file(inventory_path, warn=False) or []
        scoped = {}
        legacy = 0
        for i, record in enumerate(original):
            if record.get("_broker_provider") != provider:
                continue
            provenance = record.get("_broker_provider_instance")
            if provenance is None and named_instances:
                legacy += 1
            elif provenance == instance or (provenance is None and not named_instances):
                scoped[i] = record
        replacements, additions = {}, []
        counts = {"added": 0, "updated": 0, "removed": 0, "retained": 0}
        for record in incoming:
            matches = []
            for key in ("hostname", "name"):
                if record.get(key):
                    matches = [i for i, old in scoped.items() if old.get(key) == record[key]]
                if matches:
                    break
            if len(matches) > 1 or (matches and matches[0] in replacements):
                raise ValueError("Ambiguous inventory identity")
            if matches:
                i = matches[0]
                replacements[i] = _merge_sync_record(scoped[i], record)
                counts["retained" if _same_yaml(replacements[i], scoped[i]) else "updated"] += 1
            else:
                additions.append(record)
                counts["added"] += 1
        result = []
        for i, record in enumerate(original):
            if i in replacements:
                result.append(replacements[i])
            elif i not in scoped or additive:
                result.append(record)
                if i in scoped:
                    counts["retained"] += 1
            else:
                counts["removed"] += 1
        result.extend(additions)
        if not _same_yaml(result, original):
            _atomic_write(result)
    logger = logging.getLogger(__name__)
    logger.info("Inventory sync: %s", ", ".join(f"{key}={value}" for key, value in counts.items()))
    if legacy:
        logger.warning("Left %s legacy records without instance provenance untouched", legacy)
