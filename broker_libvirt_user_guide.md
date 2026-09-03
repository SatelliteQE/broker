# Broker Libvirt Provider

Broker provisions QEMU/KVM VMs on a local or remote libvirt hypervisor. You can boot a copy-on-write overlay of a base `qcow2` image or supply your own libvirt domain XML. Broker tracks the VM in inventory and connects to it over SSH.

| Hypervisor and guest network | How Broker reaches the guest |
| --- | --- |
| Local `qemu:///system`, default NAT | Directly at the guest IP |
| Remote `qemu+ssh://`, IPv4 NAT | At the hypervisor hostname and a TCP port Broker assigns |
| Remote `qemu+ssh://`, bridged or routed | Directly at the guest IP; the Broker client must be able to route to it |

## Install Broker and prepare libvirt

Install the `libvirt` extra on the machine **running Broker**, even if the hypervisor is remote. `libvirt-python` needs the libvirt headers, `pkg-config`, a compiler, and headers matching the Python interpreter you are using. uv-managed CPython normally includes its Python headers.

| Broker client OS | Install the client build dependencies |
| --- | --- |
| Fedora / RHEL | `sudo dnf install libvirt-client libvirt-devel pkgconf-pkg-config gcc python3-devel` |
| Debian / Ubuntu | `sudo apt-get install libvirt-clients libvirt-dev pkg-config gcc python3-dev` |

```bash
pkg-config --modversion libvirt
uv pip install 'broker[libvirt]'
```

When working from a Broker source checkout, use `uv pip install -e '.[libvirt]'` instead. If you have the local setup scenario described below, you can install base Broker first (`uv pip install -e .`), run the scenario with `--PREPARE_IMAGE false` to install the system dependencies, then install the extra.

### Set up the hypervisor

The hypervisor needs QEMU/libvirt, a running system connection, an active storage pool, and an active guest network. For the default configuration, Broker expects a pool and network both named `default`. KVM requires access to `/dev/kvm`; set `virt_type: qemu` for software emulation if hardware acceleration is unavailable. The account opening `qemu:///system` must have libvirt access, typically via the `libvirt` group or local authorization policy. After a group change, start a new login session.

You can configure libvirt manually or automate it with Broker scenarios. The two all-in-one setup files below are **separate scenario files**, not installed by the Broker package. Run these examples only if you have the YAML files, and substitute the actual paths. See the [Scenarios Tutorial](https://github.com/SatelliteQE/broker/wiki/Scenarios-Tutorial) for running scenarios and importing them from the [shared scenarios repository](https://github.com/SatelliteQE/broker-scenarios).

```bash
# Local setup uses sudo. Resolve Broker before elevation so an active venv works.
sudo -H -- "$(command -v broker)" scenarios execute ./scenarios/scenario_libvirt_setup_local.yaml \
  --AUTH_METHOD key --PUBKEY_PATH "$HOME/.ssh/id_ed25519.pub"

# Remote setup runs Broker as your local user; the remote account needs admin access.
broker scenarios execute ./scenarios/scenario_libvirt_setup_remote.yaml \
  --HYPERVISOR kvm01.example.com --SSH_USER broker --SSH_KEY "$HOME/.ssh/id_ed25519" \
  --AUTH_METHOD key --PUBKEY_PATH "$HOME/.ssh/id_ed25519.pub"
```

| Scenario setting | What it controls |
| --- | --- |
| `STORAGE_POOL`, `POOL_PATH`, `NETWORK` | Defaults: `default`, `/var/lib/libvirt/images`, `default`. Define a custom network before running setup. |
| `PREPARE_IMAGE` | Defaults to `true`. Set `--PREPARE_IMAGE false` to configure and verify the host without downloading or modifying a guest image. Host setup can still change or restart the libvirt network; schedule it before provisioning guests. |
| `BASE_IMAGE_URL`, `BASE_IMAGE_NAME` | Remote defaults: CentOS Stream 10 GenericCloud, `base.qcow2`. Local defaults: Fedora 44 GenericCloud, `fed44.qcow2`. Set `--BASE_IMAGE_URL ''` to customize an existing image of the specified name instead of downloading one. |
| `AUTH_METHOD`, `SSH_TARGET_USER`, `PUBKEY_PATH` | How the **guest** image is prepared. The target user defaults to `root`; use `key` with the public key corresponding to Broker's guest SSH private key. |
| `GUEST_PASSWORD` | For `AUTH_METHOD=basic`, use a unique guest password, not the example default. Prefer key auth over passing a password on the command line. |
| `HYPERVISOR`, `SSH_USER`, `SSH_KEY` | Remote scenario only: host and login for setup. The hypervisor identity is separate from the guest key in `PUBKEY_PATH`. |

On unregistered RHEL, if enabled repositories lack required packages, setup can temporarily register with RHSM, attempt auto-attach, install the packages, then unregister. It leaves existing registrations alone and restores Satellite package protection if it unlocked it. Export `RHSM_USER` and `RHSM_PASS` only when needed; for local setup, add `--preserve-env=RHSM_USER,RHSM_PASS` before the sudo `--` if permitted. Temporary registration does not provide a source for future updates.

### Prepare a base image

Use a bootable `qcow2` for the hypervisor architecture, with SSH enabled, a working guest login, and networking appropriate for your libvirt network. For forwarded NAT, the guest must obtain an IPv4 DHCP lease from libvirt and listen on TCP 22. On direct networks, Broker prefers `qemu-guest-agent` for IP discovery and can fall back to libvirt DHCP leases.

Put the image in the configured storage pool and use its **volume name** in `--libvirt-image`. If you copied it into a directory pool outside libvirt, run `virsh -c qemu:///system pool-refresh default` on the hypervisor. The base image remains a backing file: **do not replace, move, or customize it while any overlay depends on it**. Prepare a new volume name for updates. Ensure the requested overlay size is large enough for the base image.

For UEFI images, set `firmware: efi` and install OVMF on the hypervisor (`edk2-ovmf` on Fedora/RHEL, `ovmf` on Debian/Ubuntu). This selects UEFI; it does not by itself enable Secure Boot. Broker removes the per-domain NVRAM on checkin.

## Configure Broker

Example `broker_settings.yaml` with a local default and a named remote instance:

```yaml
Libvirt:
  storage_pool: default
  network: default
  default_memory: 2048        # MiB
  default_cpus: 2
  default_disk_size: 10       # GiB
  virt_type: kvm
  firmware: bios
  dangling_behavior: checkin
  instances:
    local:
      default: true
      uri: qemu:///system
    remote:
      uri: qemu+ssh://broker@kvm01.example.com/system
      # ssh_forward: false  # opt out if the guest IP is already reachable
      # host_auth_method: basic  # provision password SSH on cloud-init image checkouts

ssh:
  auth_method: key
  host_username: root
  host_ssh_key_filename: /home/me/.ssh/id_ed25519
```

### Hypervisor login and guest login are separate

- **Hypervisor:** `qemu+ssh://` needs non-interactive key or agent authentication. Use your SSH agent or add `?keyfile=/absolute/path/to/key` to the URI. Verify the server's host key using a trusted fingerprint before adding it to `known_hosts`; use the same hostname or IP in both SSH and the URI. Forwarding also uses this login and requires it to run `sudo -n bash` on the hypervisor. Grant that only to a trusted administrator.
- **Guest:** Libvirt defaults to global `ssh.auth_method` (`key` or `basic`). Override it with `host_auth_method` at the provider or instance level without changing other providers. `default_username`, `default_key_filename`, and `default_password` override the corresponding `ssh.host_username`, `ssh.host_ssh_key_filename`, and `ssh.host_password`. When `host_auth_method: basic` is explicitly set, image-based checkouts use cloud-init to configure the selected password on the new VM. The image must support cloud-init's NoCloud datasource and the guest account must already exist. This does not modify the base image, existing VMs, or custom XML checkouts. For images without cloud-init, preconfigure the login in the image and use the global SSH authentication settings instead. Password provisioning puts the secret on the VM's cloud-init ISO until checkin; restrict access to the storage pool and use a dedicated guest password.
- **Per-checkout provisioning:** For a cloud-init-capable image, `--auth basic` or `--auth key` tells Broker to attach a cloud-init ISO using the selected credentials. `auth_override: broker_basic` or `broker_key` uses the global SSH credentials to provision the guest by default. Avoid putting literal passwords in CLI arguments. Inventory sync does not recover a per-checkout `--auth` override from domain metadata; use instance-level credentials for VMs you expect to rediscover later.

Before checkout on a remote instance, verify management access from the Broker client:

```bash
ssh -o BatchMode=yes -o StrictHostKeyChecking=yes broker@kvm01.example.com true
virsh -c 'qemu+ssh://broker@kvm01.example.com/system' pool-info default
```

## Remote guest SSH forwarding

Forwarding is on by default for `qemu+ssh` guests attached to the configured libvirt NAT network. Broker gets the target IPv4 address from that guest's DHCP lease, assigns a hypervisor TCP port in **25200–25299**, and forwards it to guest port 22. The VM authenticates the SSH session; guest clients don't need a hypervisor login, `ProxyJump`, or a special SSH client.

Before using it:

1. Reserve the port range on the hypervisor. Check for existing listeners and forwarding rules, and allow the range through upstream firewalls **only** from authorized clients. The setup scenarios do not open the range. The hypervisor needs IPv4 forwarding and `iptables`, `ss`, and `flock`.
2. By default, Broker allows only the IPv4 source address seen by the hypervisor on the management SSH connection (a `/32`, or one address). Set `ssh_forward_source` on the instance if other clients need access or if the management connection comes from a different source, such as a jump host or IPv6 connection. Use the **IPv4 source as seen by the hypervisor**, which can differ from the client's local address when NAT or a VPN is involved. `192.0.2.0/24` is a documentation-only example covering `192.0.2.0`–`192.0.2.255`; replace it with your authorized client CIDR. Use `ssh_forward: false` to opt out.
3. Connect to the **assigned** port, not necessarily 25200. Rules are runtime-only and do not survive a hypervisor reboot or firewall flush. The guest also needs to keep its checkout IPv4 address. Inventory sync rediscovers the recorded endpoint but does not reinstall forwarding rules. Check in and replace affected guests if their mappings stop working.

Checkin removes the forwarding rules before destroying the guest. A failed checkout that is stored rather than cleaned up retains any mapping already created. Check in through Broker instead of deleting managed domains with `virsh`: if you undefine the domain manually, Broker can lose the metadata it needs to remove its rules and volumes.

## Use Broker

### Checkout and connect

```bash
broker checkout --libvirt-image fed44.qcow2
broker checkout --Libvirt remote --libvirt-image base.qcow2
broker checkout --Libvirt remote --libvirt-xml /path/to/domain.xml
broker inventory --details
```

For sizing overrides, save this as `vm-size.yaml` and add `--args-file vm-size.yaml` to an image-based checkout (or pass the same integers to `Broker(...)`):

```yaml
ram: 4096             # MiB
cpus: 4
libvirt_disk_size: 20  # GiB
```

Custom XML controls its own resources. Broker assigns the domain's identity and tracks the domain, but does not take ownership of pre-existing disk volumes. For remote forwarding, the XML must attach the guest to the configured libvirt NAT network.

For the inventory table, change the existing `INVENTORY_FIELDS.Host` value to `$ssh_endpoint | name | ip` to show the endpoint. For forwarded guests, `hostname` is the hypervisor, `port` is the assigned TCP port, and `ip` is the guest address. For example:

```bash
ssh -p 25200 root@kvm01.example.com
sftp -P 25200 root@kvm01.example.com
```

A freed port can be assigned to a different VM later. If SSH reports a changed guest host key, verify the new VM's key through a trusted channel before replacing the old entry for `[kvm01.example.com]:25200`.

In Python, Broker passes the port to the SSH backend for `host.execute()` and the backend's SFTP/SCP methods. A context manager checks the VM back in on exit:

```python
from broker import Broker

with Broker(Libvirt="remote", libvirt_image="base.qcow2") as host:
    print(host.execute("hostname").stdout)
    print(host.session.sftp_read("/etc/os-release", return_data=True))
```

### Inspect, manage, and check in

```bash
broker providers Libvirt --images
broker providers Libvirt --domains
broker providers Libvirt --networks
broker providers Libvirt --pools

broker execute --Libvirt remote --libvirt-action reboot --host my-vm
broker execute --Libvirt remote --libvirt-action create-snapshot --host my-vm --snapshot before-upgrade
broker execute --Libvirt remote --libvirt-action list-snapshots --host my-vm
broker checkin my-vm
```

`broker execute --libvirt-action` is a **hypervisor action**, not a command run inside the VM. It uses the actual libvirt domain name. Other actions include `power-on`, `power-off` (graceful), `hard-stop`, `reset`, `pause`, `resume`, `restore-snapshot`, and `delete-snapshot`. Restoring or deleting a snapshot requires `--snapshot NAME`. Checkin accepts a hostname when it identifies one inventory entry. If multiple forwarded guests share the hypervisor hostname, use the domain name or inventory ID. Checkin destroys and undefines the domain and removes Broker-owned volumes, not the base image or pre-existing disks from custom XML.

`broker inventory --sync Libvirt` rediscovers guests on the default instance; `broker inventory --sync Libvirt::remote` selects the remote instance. **Sync replaces the local Libvirt inventory entries with the selected instance's results**, so don't use it to merge inventories from multiple hypervisors. By default, sync looks for Broker metadata and the configured `name_prefix` (which defaults to your local username). Set `sync_unmanaged: true` to also include non-Broker domains as read-only inventory entries.

### Failed checkouts

`dangling_behavior` determines what happens if a VM was created but checkout cannot finish:

- `checkin` (default): try to clean up the domain, Broker-owned volumes, and any SSH forwarding.
- `store`: keep the VM and record it in inventory with `deploy_failed: true` for debugging.
- `prompt`: ask whether to check in or store it.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| `Package 'libvirt' not found` while installing `broker[libvirt]` | Install the development packages on the **Broker client**, then check `pkg-config --modversion libvirt`. |
| `Host key verification failed` before guest checkout | Verify the **hypervisor's** SSH key and use the exact hostname or IP from the URI. Do not disable verification. |
| Checkout times out waiting for an IP | On the hypervisor, run `virsh -c qemu:///system net-list --all` and `virsh -c qemu:///system net-dhcp-leases default` (substitute your network). Forwarding needs the guest's IPv4 DHCP lease; an IP reported by the guest agent alone is not enough. |
| `No route to host` or a timeout before SSH authentication | Verify whether Broker is using the guest IP or the forwarded endpoint. For forwarding, check the client CIDR, the upstream port range, and both `iptables -t nat -S` and `iptables -S FORWARD` on the hypervisor. Confirm the firewall backend permits the forwarded traffic; the presence of a rule alone is not proof. |
| `Permission denied` from SSH after the TCP connection opens | Check the **guest** username and key/password against the prepared image. Checkout probes TCP reachability; it does not prove the guest credentials work. Test the assigned endpoint with ordinary `ssh` before changing the image. |
| Forwarded connections stop after a reboot or firewall reload | Rules are not persistent. Inventory can still show the old endpoint. Check in and replace the affected guests. |
| Guest can reach the NAT gateway but not the internet | On the hypervisor, check `sysctl net.ipv4.ip_forward`, the `forward mode='nat'` setting in `virsh -c qemu:///system net-dumpxml default`, and the libvirt/firewall forwarding and masquerade rules. Test DNS separately from routing. Avoid restarting the network or reloading the firewall while guests are in use. |
