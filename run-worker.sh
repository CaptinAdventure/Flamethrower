#!/usr/bin/env bash
# Starts a Flamethrower RabbitMQ worker. Usage: ./run-worker.sh [project-path] [worker-id] [copilot|junie]
set -euo pipefail

for argument in "$@"; do
    if [ "$argument" = "--rabbit" ]; then
        echo "--rabbit is available only in the UI startup script." >&2
        exit 1
    fi
done
if [ "$#" -gt 3 ]; then
    echo "Usage: $0 [project-path] [worker-id] [copilot|junie]" >&2
    exit 1
fi
root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project="$(cd "${1:-$PWD}" && pwd)"
worker_id="${2:-worker-$(hostname | tr '[:upper:]' '[:lower:]')}"
agent="${3:-copilot}"
case "$agent" in
    copilot|junie) ;;
    *) echo "Unsupported agent: $agent (choose copilot or junie)" >&2; exit 1 ;;
esac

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

echo "Starting $agent worker '$worker_id' for $project"
exec "$venv_python" -m flamethrower.rabbit_worker --worker-id "$worker_id" --project "$project" --agent "$agent"
