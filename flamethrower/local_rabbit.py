"""Start a project-specific, loopback-only RabbitMQ container."""

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import aio_pika


IMAGE = "rabbitmq:4-alpine"
LABEL = "io.flamethrower.project"
USER = "flamethrower"


def docker(*args, environment=None):
    try:
        result = subprocess.run(
            ["docker", *args], capture_output=True, text=True, env=environment, check=False,
        )
    except FileNotFoundError as error:
        raise RuntimeError("Docker is not installed or is not on PATH.") from error
    if result.returncode:
        raise RuntimeError(f"Docker command failed ({' '.join(args[:2])}); check that Docker is running.")
    return result.stdout.strip()


def inspect(name):
    try:
        return json.loads(docker("container", "inspect", name))[0]
    except (ValueError, IndexError, TypeError) as error:
        raise RuntimeError("Docker returned invalid container information.") from error


def credentials(container, project_id):
    config = container["Config"]
    if (config.get("Labels") or {}).get(LABEL) != project_id:
        raise RuntimeError("The existing container is not owned by this project.")
    environment = dict(item.split("=", 1) for item in config.get("Env", []) if "=" in item)
    user = environment.get("RABBITMQ_DEFAULT_USER")
    password = environment.get("RABBITMQ_DEFAULT_PASS")
    if user != USER or not password:
        raise RuntimeError("The existing container has invalid RabbitMQ credentials.")
    bindings = (container.get("HostConfig", {}).get("PortBindings") or {}).get("5672/tcp") or []
    if len(bindings) != 1 or bindings[0].get("HostIp") != "127.0.0.1":
        raise RuntimeError("The RabbitMQ container is not configured for localhost only.")
    return user, password


def matches_connection(path, user, password):
    try:
        url = urlsplit(path.read_text(encoding="utf-8").strip())
        return (
            url.scheme == "amqp" and url.hostname == "127.0.0.1"
            and unquote(url.username or "") == user and unquote(url.password or "") == password
            and unquote(url.path) == "//" and url.port is not None
            and not url.query and not url.fragment
        )
    except (OSError, UnicodeError, ValueError):
        return False


async def wait_for_broker(url, timeout=60):
    deadline = time.monotonic() + timeout
    while True:
        try:
            connection = await asyncio.wait_for(aio_pika.connect(url, timeout=2), timeout=3)
            await connection.close()
            return
        except (OSError, asyncio.TimeoutError, aio_pika.exceptions.AMQPException) as error:
            if time.monotonic() >= deadline:
                raise RuntimeError("RabbitMQ did not become ready; inspect the Docker container logs.") from error
            await asyncio.sleep(1)


def start(project):
    project = Path(project).resolve(strict=True)
    if not project.is_dir():
        raise RuntimeError("The project path must be a directory.")
    storage = project / ".flamethrower"
    if storage.is_symlink():
        raise RuntimeError("Refusing symlinked project storage.")
    storage.mkdir(mode=0o700, exist_ok=True)
    path = storage / ".amqpconnection"
    if path.is_symlink():
        raise RuntimeError("Refusing symlinked RabbitMQ connection file.")
    project_id = hashlib.sha256(os.path.normcase(str(project)).encode("utf-8")).hexdigest()[:20]
    name = f"flamethrower-rabbit-{project_id}"

    docker("info", "--format", "{{.ID}}")
    names = docker("container", "ls", "--all", "--filter", f"name=^/{name}$", "--format", "{{.Names}}").splitlines()
    if name in names:
        container = inspect(name)
        user, password = credentials(container, project_id)
        if path.exists() and not matches_connection(path, user, password):
            raise RuntimeError("The existing connection file is not for this container; preserve or remove it before using --rabbit.")
        if not container["State"]["Running"]:
            docker("container", "start", name)
            container = inspect(name)
    else:
        if path.exists():
            raise RuntimeError("A connection file already exists; preserve or remove it before using --rabbit.")
        user, password = USER, secrets.token_urlsafe(24)
        environment = {**os.environ, "RABBITMQ_DEFAULT_USER": user, "RABBITMQ_DEFAULT_PASS": password}
        docker(
            "container", "run", "--detach", "--name", name, "--label", f"{LABEL}={project_id}",
            "--publish", "127.0.0.1::5672", "--env", "RABBITMQ_DEFAULT_USER",
            "--env", "RABBITMQ_DEFAULT_PASS", IMAGE, environment=environment,
        )
        container = inspect(name)
        credentials(container, project_id)

    bindings = (container.get("NetworkSettings", {}).get("Ports") or {}).get("5672/tcp") or []
    if len(bindings) != 1 or bindings[0].get("HostIp") != "127.0.0.1":
        raise RuntimeError("The RabbitMQ container is not bound exclusively to localhost.")
    try:
        port = int(bindings[0]["HostPort"])
        if not 1 <= port <= 65535:
            raise ValueError
    except (KeyError, ValueError, TypeError) as error:
        raise RuntimeError("The RabbitMQ container has no valid published port.") from error
    url = f"amqp://{quote(user, safe='')}:{quote(password, safe='')}@127.0.0.1:{port}/%2F"
    asyncio.run(wait_for_broker(url))

    fd, temporary = tempfile.mkstemp(prefix=".amqpconnection-", dir=storage)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(url)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    args = parser.parse_args()
    try:
        name = start(args.project)
    except (RuntimeError, OSError) as error:
        print(f"Cannot start local RabbitMQ: {error}", file=sys.stderr)
        return 1
    print(f"Local RabbitMQ ready ({name}); connection saved in .flamethrower/.amqpconnection.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
