#!/usr/bin/env bash
# Starts the Flamethrower launcher UI plus a worker for the same project; the worker stops when the UI exits. Usage: ./run-flamethrower-ui.sh [project-path]
set -euo pipefail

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

connection_file="$root/.amqpconnection"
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

worker_id="worker-$(hostname | tr '[:upper:]' '[:lower:]')"
echo "Starting worker '$worker_id' for $project"
"$venv_python" -m flamethrower.rabbit_worker --worker-id "$worker_id" --project "$project" &
worker_pid=$!
trap 'kill "$worker_pid" 2>/dev/null || true' EXIT

echo "Starting launcher for $project"
"$root/.venv/bin/flamethrower" "$project"
