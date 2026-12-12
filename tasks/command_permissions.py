import re
import shlex

_COMMAND = re.compile(r"[A-Za-z0-9_./,:=@+\-]+(?:[ \t]+[A-Za-z0-9_./,:=@+\-]+)*", re.ASCII)


def command_tokens(command):
    if not isinstance(command, str) or not _COMMAND.fullmatch(command):
        return None
    tokens = command.split()
    if "=" in tokens[0] or any(token.startswith("=") for token in tokens):
        return None
    return tokens


def _shell_commands(command):
    parts = []
    start = 0
    quote = None
    index = 0
    while index < len(command):
        char = command[index]
        if char in "\r\n":
            return None
        if quote == "'":
            if char == "'":
                quote = None
        elif quote == '"':
            if command[index:index + 4] == "$PWD" and (
                    index + 4 == len(command) or not re.match(r"[A-Za-z0-9_]", command[index + 4], re.ASCII)
            ):
                index += 3
            elif char in "$`":
                return None
            if char == "\\":
                index += 1
                if index >= len(command) or command[index] in "\r\n$`":
                    return None
            elif char == '"':
                quote = None
        elif char in "'\"":
            quote = char
        elif command[index:index + 2] in ("&&", "||"):
            parts.append(command[start:index])
            index += 1
            start = index + 1
        elif char == "|":
            parts.append(command[start:index])
            start = index + 1
        elif not re.fullmatch(r"[A-Za-z0-9_./,:=@+\- \t]", char, re.ASCII):
            return None
        index += 1
    if quote:
        return None
    parts.append(command[start:])
    commands = []
    for part in parts:
        try:
            tokens = shlex.split(part)
        except ValueError:
            return None
        if not tokens or command_tokens(tokens[0]) != [tokens[0]] or any(token.startswith("=") for token in tokens):
            return None
        commands.append(tokens)
    return commands


def reported_commands(tool_call):
    if tool_call.get("kind") != "execute":
        return None
    raw = tool_call.get("rawInput")
    if not isinstance(raw, dict):
        return None
    command = raw.get("command")
    if not isinstance(command, str):
        return None
    commands = _shell_commands(command)
    if not commands:
        return None
    names = [tokens[0] for tokens in commands]
    if "commands" in raw and raw["commands"] not in ([names[0]], names):
        return None
    return commands


def reported_command_path_commands(tool_call):
    origin = tool_call.get("originToolCall")
    raw = tool_call.get("rawInput")
    locations = tool_call.get("locations")
    if (
            tool_call.get("kind") != "read" or not isinstance(origin, dict)
            or origin.get("kind") != "execute" or "nonReadKind" in origin
            or not isinstance(origin.get("rawInput"), dict)
            or not isinstance(raw, dict) or not isinstance(raw.get("path"), str) or not raw["path"]
            or locations != [{"path": raw["path"]}]
            or origin.get("title") != origin["rawInput"].get("command")
    ):
        return None
    return reported_commands(origin)


def _matching_prefixes(commands, prefixes):
    if not commands or not isinstance(prefixes, list):
        return None
    matches = []
    for tokens in commands:
        for prefix in prefixes:
            prefix_tokens = command_tokens(prefix)
            if prefix_tokens and tokens[:len(prefix_tokens)] == prefix_tokens:
                matches.append(" ".join(prefix_tokens))
                break
        else:
            return None
    return matches


def matching_command_prefixes(tool_call, prefixes):
    return _matching_prefixes(reported_commands(tool_call), prefixes)


def matching_command_path_prefixes(tool_call, prefixes):
    return _matching_prefixes(reported_command_path_commands(tool_call), prefixes)
