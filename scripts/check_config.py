"""Validate resolved Compose configuration without printing secret-bearing values."""

import ipaddress
import json
import os
import subprocess
import sys


def validate_gpu(spec, runtime):
    reservations = spec.get("deploy", {}).get("resources", {}).get("reservations", {})
    if runtime == "nvidia":
        if not reservations.get("devices"):
            raise ValueError("GPU worker needs a GPU device reservation")
        return
    if runtime != "wsl-direct":
        raise ValueError("unsupported GPU runtime")
    devices = [
        (device.get("source"), device.get("target"))
        if isinstance(device, dict)
        else tuple(device.split(":")[:2])
        for device in spec.get("devices", [])
    ]
    if reservations.get("devices") or ("/dev/dxg", "/dev/dxg") not in devices:
        raise ValueError("WSL GPU worker requires a direct GPU device mapping")
    driver_mounts = {
        mount.get("source")
        for mount in spec.get("volumes", [])
        if mount.get("type") == "bind"
        and mount.get("source") == mount.get("target")
        and mount.get("read_only")
        and mount.get("bind", {}).get("propagation") == "rprivate"
    }
    if not {"/usr/lib/wsl/lib", "/usr/lib/wsl/drivers"} <= driver_mounts:
        raise ValueError("WSL GPU worker requires read-only WSL driver mounts")


def validate_gpu_tailnet(services, endpoint):
    if "gpu-tailnet" not in services:
        return
    sidecar = services["gpu-tailnet"]
    if services["worker-gpu"].get("network_mode") != "service:gpu-tailnet":
        raise ValueError("GPU worker must share its dedicated tailnet network")
    host = endpoint.rsplit(":", 1)[0]
    hosts = sidecar.get("extra_hosts", {})
    if isinstance(hosts, list):
        hosts = dict(entry.split("=" if "=" in entry else ":", 1) for entry in hosts)
    addresses = hosts.get(host, [])
    if isinstance(addresses, str):
        addresses = [addresses]
    tailnet = ipaddress.ip_network("100.64.0.0/10")
    if len(addresses) != 1 or ipaddress.ip_address(addresses[0]) not in tailnet:
        raise ValueError("GPU worker TLS hostname must resolve to one tailnet address")


def validate(config, role, profiles, gpu_runtime="nvidia"):
    services = config["services"]
    if role not in ("server", "workers", "forwarder"):
        raise ValueError("STACK_ROLE must be server, workers or forwarder")
    tokens, identities = set(), set()
    if role == "workers":
        if "stash" in services or "clip-embedder" in services:
            raise ValueError("worker stack must not include a coordinator")
        if not profiles <= {"cpu", "gpu"}:
            raise ValueError("unsupported worker profile")
        enabled = [
            name
            for name, spec in services.items()
            if name.startswith("worker-")
            and name != "worker-updater"
            and (not spec.get("profiles") or profiles.intersection(spec["profiles"]))
        ]
        if not enabled:
            raise ValueError("enable at least one worker")
        for name in enabled:
            spec = services[name]
            env = spec["environment"]
            endpoint = env.get("WORKER_ENDPOINT", "")
            if env.get("WORKER_TRANSPORT") != "tls" or ":" not in endpoint or "://" in endpoint:
                raise ValueError("remote workers require a gRPC TLS host:port endpoint")
            identity = env.get("WORKER_ID", "")
            if not identity or identity in identities:
                raise ValueError("enabled workers need distinct identities")
            identities.add(identity)
            secret = next(
                (
                    s
                    for s in spec.get("secrets", [])
                    if s.get("target") == "worker-token" or s.get("source") == "worker-token"
                ),
                None,
            )
            if not secret:
                raise ValueError("each worker requires a token secret mount")
            source = config["secrets"][secret["source"]].get("file", "")
            if not source or source.startswith("/missing/") or source in tokens:
                raise ValueError("enabled workers need distinct token files")
            tokens.add(source)
            if name == "worker-gpu":
                validate_gpu(spec, gpu_runtime)
                validate_gpu_tailnet(services, endpoint)
    elif role == "server":
        coordinator = "stash" if "stash" in services else "clip-embedder"
        if any("worker" in name for name in services):
            raise ValueError("coordinator stack must not include inference workers")
        if not services[coordinator].get("secrets"):
            raise ValueError("coordinator requires scoped credentials")
    else:
        if set(services) != {"clip-embedder"} or services["clip-embedder"].get("build"):
            raise ValueError("forwarder must contain only the proxy image")
    for spec in services.values():
        for port in spec.get("ports", []):
            address = port.get("host_ip", "")
            if (
                role != "server"
                or not address
                or ipaddress.ip_address(address) not in ipaddress.ip_network("100.64.0.0/10")
            ):
                raise ValueError("published endpoints must bind to the server's tailnet address")


def main():
    try:
        command = subprocess.run(
            [*sys.argv[1:], "config", "--format", "json"],
            text=True,
            capture_output=True,
            check=True,
        )
        validate(
            json.loads(command.stdout),
            os.getenv("STACK_ROLE", "server"),
            set(filter(None, os.getenv("COMPOSE_PROFILES", "").split(","))),
            os.getenv("WORKER_GPU_RUNTIME", "nvidia"),
        )
    except subprocess.CalledProcessError:
        raise SystemExit("Compose validation failed; check required configuration") from None
    except (ValueError, KeyError, TypeError) as exc:
        raise SystemExit(str(exc)) from None
    print("Compose role, transport, identities and mounts validated")


if __name__ == "__main__":
    main()
