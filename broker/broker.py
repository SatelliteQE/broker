"""Main interface for the Broker API.

This module provides the main interface for the Broker API, which allows users to
manage cloud resources across multiple providers.

It defines the `Host` class, which represents a cloud resource, and the `Broker` class,
which provides methods for managing hosts.

The `Host` class is defined in the `broker.hosts` module,
and the provider classes are defined in the `broker.providers` module.

Exceptions are defined in the `broker.exceptions` module,
and helper functions are defined in the `broker.helpers` module.

Note:
    This module (or parent directory) should be used as the main entry point for the Broker API.

"""

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import logging

from broker import exceptions, helpers
from broker.hosts import Host
from broker.providers import PROVIDER_ACTIONS, PROVIDERS, _provider_imports
from broker.settings import clone_global_settings

logger = logging.getLogger(__name__)

# load all the provider class so they are registered
for _import in _provider_imports:
    __import__(f"broker.providers.{_import}", globals(), locals(), [], 0)


def _try_teardown(host_obj):
    """Try a host's teardown method and return an exception message if needed."""
    try:
        host_obj.teardown()
    except Exception as err:  # noqa: BLE001
        logger.debug(f"Tell Jake the exception was: {err}")
        return exceptions.HostError(host_obj, f"error during teardown:\n{err}")


class Broker:
    """Main Broker class to be used as the primary interface for the Broker API."""

    # map exceptions for easier access when used as a library
    AuthenticationError = exceptions.AuthenticationError
    BrokerError = exceptions.BrokerError
    ConfigurationError = exceptions.ConfigurationError
    NotImplementedError = exceptions.NotImplementedError
    PermissionError = exceptions.PermissionError
    ProviderError = exceptions.ProviderError
    UserError = exceptions.UserError

    def __init__(self, broker_settings=None, **kwargs):
        self._settings = broker_settings or clone_global_settings()
        if broker_settings:
            logger.debug(f"Using local settings object: {self._settings.to_dict()}")
        else:
            logger.debug("Using global settings.")
        kwargs = helpers.resolve_file_args(kwargs)
        logger.debug(f"Broker instantiated with {kwargs=}")
        self._hosts = kwargs.pop("hosts", [])
        self.host_classes = {"host": Host}
        # if a nick was specified, pull in the resolved arguments
        if "nick" in kwargs:
            nick = kwargs.pop("nick")
            # Merge nick resolution with kwargs; kwargs takes precedence over nick values
            kwargs = helpers.merge_dicts(helpers.resolve_nick(nick, self._settings), kwargs)
            logger.debug(f"kwargs after nick resolution {kwargs=}")
        # Allow users to more simply pass a host class instead of a dict
        if "host_class" in kwargs:
            self.host_classes["host"] = kwargs.pop("host_class")
        elif "host_classes" in kwargs:
            self.host_classes.update(kwargs.pop("host_classes"))
        # determine the provider actions based on kwarg parameters
        self._provider_actions = {}
        self._update_provider_actions(kwargs)
        self._kwargs = kwargs

    def _act(self, provider, method, checkout=False):
        """Perform a general action against a provider's method."""
        count = self._kwargs.get("_count", 1)
        logger.debug(f"Resolving action {method} on provider {provider}.")
        provider_inst = provider(broker_settings=self._settings, **self._kwargs)
        helpers.emit(
            {
                "provider": provider_inst.__class__.__name__,
                "action": method,
                "arguments": self._kwargs,
            }
        )
        method_obj = getattr(provider_inst, method)
        logger.debug(f"On {provider_inst=} executing {method_obj=} with params {self._kwargs=}.")
        # Capture origin before threading since threads have separate call stacks
        if "_broker_origin" not in self._kwargs:
            origin = helpers.find_origin()
            self._kwargs["_broker_origin"] = origin[0]
            if origin[1]:
                self._kwargs["_jenkins_url"] = origin[1]
        # Overkill for a single action, cleaner than splitting the logic
        max_workers = (
            min(count, int(self._settings.thread_limit)) if self._settings.thread_limit else None
        )
        with ThreadPoolExecutor(max_workers=max_workers) as workers:
            tasks = [workers.submit(method_obj, **self._kwargs) for _ in range(count)]
            result = []
            for task in as_completed(tasks):
                try:
                    result.append(task.result())
                except exceptions.ProviderError as err:  # noqa: PERF203
                    result.append(err)
        logger.debug(f"Result:\n{result}")
        if result and checkout:
            return [
                provider_inst.construct_host(
                    provider_params=res, host_classes=self.host_classes, **self._kwargs
                )
                if not isinstance(res, exceptions.ProviderError)
                else res
                for res in result
            ]
        else:
            return result if len(result) > 1 else result[0]

    def _update_provider_actions(self, kwargs):
        if not self._provider_actions:
            for key, action in PROVIDER_ACTIONS.items():
                if key in kwargs:
                    self._provider_actions[key] = action

    def checkout(self):
        """Checkout one or more hosts.

        :return: Host obj or list of Host objects
        """
        logger.debug(f"Starting checkout(s): {self._provider_actions=}")
        if not self._provider_actions:
            raise self.BrokerError("Could not determine an appropriate provider")
        for action in self._provider_actions:
            provider, method = PROVIDER_ACTIONS[action]
            logger.info(f"Using provider {provider.__name__} to checkout")
        # perform the checkout, concurrently if _count is set
        hosts = self._act(provider, method, checkout=True)
        err = None
        for host in hosts[:]:
            if isinstance(host, exceptions.ProviderError):
                err = host
                hosts.remove(host)
            else:
                logger.info(f"{host.__class__.__name__}: {host.hostname}")
        helpers.emit(hosts=[host.to_dict() for host in hosts])
        self._hosts.extend(hosts)
        helpers.update_inventory([host.to_dict() for host in hosts])
        if isinstance(err, exceptions.BrokerError):
            raise err  # Let our own error raise cleanly
        elif err:
            raise self.BrokerError(f"Error during checkout from {self}") from err
        return hosts if len(hosts) != 1 else hosts[0]

    def execute(self, **kwargs):
        """Execute a provider action.

        :return: Any results given back by the provider
        """
        self._update_provider_actions(kwargs)
        self._kwargs.update(kwargs)
        if not self._provider_actions:
            raise self.BrokerError("Could not determine an appropriate provider")
        for action in self._provider_actions:
            provider, method = PROVIDER_ACTIONS[action]
        logger.info(f"Using provider {provider.__name__} for execution")
        return self._act(provider, method)

    def provider_help(self, provider_name):
        """Use a provider's provider_help method to get argument information."""
        provider = PROVIDERS[provider_name]
        logger.info(f"Querying provider {provider.__name__}")
        self._act(provider, "provider_help", checkout=False)

    def _checkin(self, host):
        logger.info(f"Checking in {host.hostname or host.name}")
        host.close()
        try:
            host.release()
        except Exception as err:
            logger.warning(f"Encountered exception during checkin: {err}")
            raise
            # pass
        return host

    def checkin(self, sequential=False, host=None, in_context=False):
        """Checkin one or more VMs.

        :param host: can be one of:
            None - Will use the contents of self._hosts
            A single host object
            A list of host objects
            A dictionary mapping host types to one or more host objects

        :param sequential: boolean whether to run checkins sequentially
        :param in_context: Whether checkin is part of context manager

        :raises BrokerError: If any hosts fail, after removing successful checkins from inventory
        """
        # default to hosts listed on the instance
        hosts = host or self._hosts
        logger.debug(
            f"Checkin called with: {hosts}, running {'sequential' if sequential else 'concurrent'}"
        )
        # normalize the type since the function accepts multiple types
        if isinstance(hosts, dict):
            # flatten the lists of hosts from the values of the dict
            hosts = [host for host_list in hosts.values() for host in host_list]
        else:
            if not isinstance(hosts, list):
                hosts = [hosts]
            if in_context:
                hosts = [
                    host for host in hosts if not getattr(host, "_skip_context_checkin", False)
                ]
        if not hosts:
            logger.debug("Checkin called with no hosts, taking no action")
            return
        max_workers = (
            min(len(hosts), int(self._settings.thread_limit))
            if self._settings.thread_limit
            else None
        )
        checked_in = []
        errors = []
        with ThreadPoolExecutor(max_workers=1 if sequential else max_workers) as workers:
            checkins = {
                # reversing over a copy of the list to avoid skipping
                workers.submit(self._checkin, _host): _host
                for _host in hosts[::-1]
            }
            for completed in as_completed(checkins):
                _host = checkins[completed]
                try:
                    completed.result()
                except Exception as err:  # noqa: BLE001
                    message = err.message if isinstance(err, exceptions.BrokerError) else str(err)
                    errors.append(f"{_host.hostname or _host.name}: {message}")
                else:
                    self._hosts = [h for h in self._hosts if h.to_dict() != _host.to_dict()]
                    checked_in.append(
                        getattr(_host, "_inventory_identity", None) or _host.to_dict()
                    )
                    logger.debug(f"Completed checkin process for {_host.hostname or _host.name}")
        if checked_in:
            helpers.update_inventory(remove=checked_in)
        if errors:
            raise self.BrokerError("Failed to check in hosts:\n" + "\n".join(errors))

    def _extend(self, host):
        """Extend a single VM."""
        logger.info(f"Extending host {host.hostname}")
        provider = PROVIDERS[host._broker_provider]
        self._kwargs["target_vm"] = host
        self._act(provider, "extend", checkout=False)
        return host

    def extend(self, sequential=False, host=None):
        """Extend one or more VMs.

        :param host: can be one of:
            None - Will use the contents of self._hosts
            A single host object
            A list of host objects
            A dictionary mapping host types to one or more host objects

        :param sequential: boolean whether to run checkins sequentially
        """
        # default to hosts listed on the instance
        hosts = host or self._hosts
        logger.debug(
            f"Extend called with: {hosts}, running {'sequential' if sequential else 'concurrent'}"
        )
        # normalize the type since the function accepts multiple types
        if isinstance(hosts, dict):
            # flatten the lists of hosts from the values of the dict
            hosts = [host for host_list in hosts.values() for host in host_list]
        if not isinstance(hosts, list):
            hosts = [hosts]

        if not hosts:
            logger.debug("Extend called with no hosts, taking no action")
            return

        with ThreadPoolExecutor(max_workers=1 if sequential else len(hosts)) as workers:
            completed_extends = as_completed(workers.submit(self._extend, _host) for _host in hosts)
            for completed in completed_extends:
                _host = completed.result()
                logger.info(f"Completed extend for {_host.hostname or _host.name}")

    @staticmethod
    def sync_inventory(provider, broker_settings=None):
        """Acquire a list of hosts from a provider and update our inventory."""
        _settings = broker_settings or clone_global_settings()
        from broker.helpers.inventory import reconcile_inventory

        if provider.split(":")[0] in ("all", "ALL"):
            if provider not in ("all", "ALL"):
                raise ValueError("Sync all/ALL must stand alone, without arguments or instances")
            failures = []
            configured = [name for name, cls in PROVIDERS.items() if _settings.get(cls.__name__)]
            if not configured:
                logger.info("No configured providers to sync")
            for name in configured:
                try:
                    Broker.sync_inventory(name, broker_settings=_settings)
                except Exception as err:  # noqa: BLE001, PERF203 -- continue independent provider syncs
                    logger.error("Inventory sync failed for %s: %s", name, err)
                    failures.append(f"{name}: {err}")
            if failures:
                raise exceptions.BrokerError("Inventory sync failures: " + "; ".join(failures))
            return
        target, separator, instance = provider.partition("::")
        provider, argument_separator, argument = target.partition(":")
        instances = _settings.get(provider, {}).get("instances", {})
        if separator and (not instance or instance not in instances):
            raise ValueError(f"Unknown {provider} instance: {instance}")
        kwargs = {provider: instance} if separator else {}
        remote = PROVIDERS[provider](broker_settings=_settings, **kwargs)
        incoming = remote.get_inventory(argument) if argument_separator else remote.get_inventory()
        reconcile_inventory(
            incoming,
            provider,
            remote.instance,
            named_instances=bool(instances),
            additive=bool(argument_separator),
        )

    def reconstruct_host(self, host_export_data):
        """Reconstruct a host from export data."""
        logger.debug(f"reconstructing host with export: {host_export_data}")
        provider = PROVIDERS.get(host_export_data.get("_broker_provider"))
        if not provider:
            logger.warning(
                f"No provider found with name {host_export_data.get('_broker_provider')}"
            )
            return
        identity = {
            key: host_export_data.get(key)
            for key in ("hostname", "name", "_broker_provider", "_broker_provider_instance")
        }
        if provider_instance := host_export_data.get("_broker_provider_instance"):
            host_export_data[provider.__name__] = provider_instance
        provider_inst = provider(broker_settings=self._settings, **host_export_data)
        host = provider_inst.construct_host(
            provider_params=None, host_classes=self.host_classes, **host_export_data
        )
        host._inventory_identity = identity
        return host

    def from_inventory(self, filter=None):
        """Reconstruct one or more hosts from the local inventory.

        :param filter: A broker-spec filter string
        """
        inv_hosts = helpers.load_inventory(filter=filter)
        return [self.reconstruct_host(inv_host) for inv_host in inv_hosts]

    @classmethod
    @contextmanager
    def multi_manager(cls, broker_settings=None, **multi_dict):
        """Allow a user to check out multiple hosts at once.

        Given a mapping of names to Broker argument dictionaries:
            create multiple Broker instances, check them out in parallel, yield, then checkin.

        Example:
            with Broker.multi_mode(
                rhel7={
                    "host_class": ContentHost,
                    "workflow": "deploy_base_rhel",
                    "deploy_rhel_version": "7",
                },
                rhel8={
                    "host_class": ContentHost,
                    "workflow": "deploy_base_rhel",
                    "deploy_rhel_version": "8",
                }
            ) as host_dict:
                pass

        All are checked out at the same time. The user is presented with the hosts in
        a dictionary by argument name e.g. host_dict["rhel7"] is a ContentHost object
        """
        # create all the broker instances and perform checkouts in parallel
        _settings = broker_settings or clone_global_settings()
        broker_instances = {
            name: cls(broker_settings=_settings, **kwargs) for name, kwargs in multi_dict.items()
        }
        with ThreadPoolExecutor(max_workers=len(broker_instances)) as workers:
            completed_checkouts = as_completed(
                workers.submit(broker.checkout) for broker in broker_instances.values()
            )
            for completed in completed_checkouts:
                completed.result()
        all_hosts = []
        for broker_inst in broker_instances.values():
            all_hosts.extend(broker_inst._hosts)
        # run setup on all hosts in parallel
        with ThreadPoolExecutor(max_workers=len(all_hosts)) as workers:
            completed_setups = as_completed(workers.submit(host.setup) for host in all_hosts)
            for completed in completed_setups:
                completed.result()
        # yield control to the user
        yield {name: broker._hosts for name, broker in broker_instances.items()}
        # teardown all hosts in parallel
        with ThreadPoolExecutor(max_workers=len(all_hosts)) as workers:
            completed_teardowns = as_completed(workers.submit(host.teardown) for host in all_hosts)
            for completed in completed_teardowns:
                completed.result()
        # checkin all hosts in parallel
        with ThreadPoolExecutor(max_workers=len(broker_instances)) as workers:
            completed_checkins = as_completed(
                workers.submit(broker.checkin) for broker in broker_instances.values()
            )
            for completed in completed_checkins:
                completed.result()

    def __repr__(self):
        """Return a string representation of the Broker instance."""
        inner = ", ".join(
            f"{k}={v}"
            for k, v in self.__dict__.items()
            if not k.startswith("_") and not callable(v)
        )
        return f"{self.__class__.__name__}({inner})"

    def __enter__(self):
        """Checkout hosts and return them to the user."""
        try:
            hosts = self.checkout()
            if not hosts:
                raise Exception("No hosts created during checkout")
            if isinstance(hosts, list):
                [host.setup() for host in hosts]
            else:
                hosts.setup()
            return hosts
        except Exception as err:
            for host in self._hosts:
                _try_teardown(host)
            self.checkin()
            raise err

    def __exit__(self, exc_type, exc_value, exc_traceback):
        """Teardown and checkin hosts."""
        last_exception = None
        for host in self._hosts:
            last_exception = _try_teardown(host)
        self.checkin(in_context=True)
        if last_exception:
            raise last_exception
