#!/usr/bin/env bash
# Starts a Flamethrower RabbitMQ worker. Usage: ./run-worker.sh [project-path] [worker-id]
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project="$(cd "${1:-$PWD}" && pwd)"
worker_id="${2:-worker-$(hostname | tr '[:upper:]' '[:lower:]')}"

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

echo "Starting worker '$worker_id' for $project"
exec "$venv_python" -m flamethrower.rabbit_worker --worker-id "$worker_id" --project "$project"
