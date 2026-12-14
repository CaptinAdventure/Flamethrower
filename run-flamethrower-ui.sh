#!/usr/bin/env bash
# Starts the Flamethrower launcher UI plus a worker for the same project; the worker stops when the UI exits. Usage: ./run-flamethrower-ui.sh [--rabbit] [project-path]
set -euo pipefail

rabbit=0
arguments=()
for argument in "$@"; do
    if [ "$argument" = "--rabbit" ]; then rabbit=1; else arguments+=("$argument"); fi
done
set -- ${arguments[@]+"${arguments[@]}"}
if [ "$#" -gt 1 ]; then
    echo "Usage: $0 [--rabbit] [project-path]" >&2
    exit 1
fi
root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project="$(cd "${1:-$PWD}" && pwd)"

venv_python="$root/.venv/bin/python"
if [ ! -x "$venv_python" ]; then
    echo "Creating virtual environment..."
    python3 -m venv "$root/.venv"
fi
if ! "$venv_python" -c 'import flamethrower, aio_pika, acp' 2>/dev/null; then
    echo "Installing Flamethrower into the virtual environment..."
    "$venv_python" -m pip install -e "$root"
fi

storage="$project/.flamethrower"
if [ -L "$storage" ]; then
    echo "Refusing symlinked storage directory: $storage" >&2
    exit 1
fi
(umask 077; mkdir -p "$storage")
[ -e "$storage/.gitignore" ] || printf '*\n' > "$storage/.gitignore"
connection_file="$storage/.amqpconnection"
if [ -L "$connection_file" ]; then
    echo "Refusing symlinked connection file: $connection_file" >&2
    exit 1
fi
if [ ! -e "$connection_file" ] && [ -f "$project/.amqpconnection" ] && [ ! -L "$project/.amqpconnection" ]; then
    mv "$project/.amqpconnection" "$connection_file"
    chmod 600 "$connection_file"
fi
if [ "$rabbit" -eq 1 ]; then
    "$venv_python" -m flamethrower.local_rabbit --project "$project"
fi
url=""
[ -f "$connection_file" ] && url="$(tr -d '\r\n' < "$connection_file")"
until [[ "$url" =~ ^amqps?:// ]]; do
    read -r -p "RabbitMQ connection string (amqp://user:password@host:5672/vhost): " url
    if [[ "$url" =~ ^amqps?:// ]]; then
        (umask 077; printf '%s' "$url" > "$connection_file")
    else
        echo "The connection string must start with amqp:// or amqps://" >&2
    fi
done
export FLAMETHROWER_RABBITMQ_URL="$url"
cd "$project"

echo "Applying database migrations for $project"
"$root/.venv/bin/flamethrower" "$project" --migrate-only

worker_id="worker-$(hostname | tr '[:upper:]' '[:lower:]')"
echo "Starting worker '$worker_id' for $project"
"$venv_python" -m flamethrower.rabbit_worker --worker-id "$worker_id" --project "$project" &
worker_pid=$!
trap 'kill "$worker_pid" 2>/dev/null || true' EXIT

echo "Starting launcher for $project"
"$root/.venv/bin/flamethrower" "$project" --lan
