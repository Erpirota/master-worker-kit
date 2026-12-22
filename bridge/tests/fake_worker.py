"""Configurable stand-in for all three Worker CLIs (antigravity, claude, codex), run via python.exe:

    python fake_worker.py --fake-config <config.json> <worker CLI arguments...>

Detects which Worker CLI format was invoked from the arguments (exec -> codex,
--strict-mcp-config -> claude, otherwise -> antigravity) and emits that Worker's native output.
Also responds to --version with exit code 0.

Config keys (all optional):
    duration            seconds to stay alive before answering (default 0)
    exit_code           process exit code (default 0)
    output              "valid" (default) | "empty" | "garbage" | "preamble" | "empty_response" | "truncated"
    worker_status       Status line of the WORKER RESULT block, or null for no block (default SUCCESS)
    cli_status          CLI transport status (default SUCCESS)
    cli_error           CLI error message when cli_status != SUCCESS
    is_error            for claude: explicit is_error boolean override
    denied              true to report a denied action / permission_denial
    new_conversation_id custom conversation/session/thread ID for fresh sessions
    progressive         true to write a stderr line every 0.2 s while alive
    stderr_bytes        extra bytes written to stderr before answering
    stderr_text         text written to stderr before answering
    model_usage         for claude: the modelUsage object of the result
    tree_dir            directory where this process ("worker"), a child and a detached grandchild record PIDs
    record_path         file where the received command line, cwd and environment are recorded
    recursive_probe     dict instructing this process to spawn a child bridge inside its tree and record refusal
"""
import hashlib
import json
import os
import subprocess
import sys
import time

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
NODE_LIFETIME_S = 60


def record_pid(tree_dir, name):
    tmp = os.path.join(tree_dir, name + ".pid.tmp")
    with open(tmp, "w") as f:
        f.write(str(os.getpid()))
    os.replace(tmp, os.path.join(tree_dir, name + ".pid"))


def spawn_node(tree_dir, name, depth, flags=0):
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "--tree-node", tree_dir, name, str(depth)],
                     creationflags=flags, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, close_fds=True)


def tree_node(tree_dir, name, depth):
    if depth > 0:
        spawn_node(tree_dir, "grandchild", depth - 1, DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)
    record_pid(tree_dir, name)
    time.sleep(NODE_LIFETIME_S)


def effective_prompt(prompt):
    """A [BRIDGE] prompt points at a file with the real instructions, as a Worker would read it."""
    if prompt and prompt.startswith("[BRIDGE]"):
        for line in prompt.splitlines():
            if os.path.isfile(line.strip()):
                with open(line.strip(), "r", encoding="utf-8") as f:
                    return f.read()
    return prompt


def parse_codex_argv(argv):
    # argv starts with "exec"
    flags = ["exec"]
    argv_order = ["exec"]
    config_overrides = []
    sandbox_mode = None
    conversation = None
    prompt = None
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg == "resume" and i + 1 < len(argv):
            conversation = argv[i + 1]
            flags.append("resume")
            argv_order.append("resume")
            i += 2
        elif arg == "-s" and i + 1 < len(argv):
            sandbox_mode = argv[i + 1]
            flags += ["-s", sandbox_mode]
            argv_order.append("-s")
            i += 2
        elif arg == "-c" and i + 1 < len(argv):
            config_overrides.append(argv[i + 1])
            flags += ["-c", argv[i + 1]]
            argv_order.append("-c")
            i += 2
        elif arg == "--model" and i + 1 < len(argv):
            flags += ["--model", argv[i + 1]]
            argv_order.append("--model")
            i += 2
        elif arg.startswith("-"):
            flags.append(arg)
            argv_order.append(arg)
            i += 1
        else:
            prompt = arg
            i += 1
    return {
        "worker_format": "codex",
        "prompt": prompt,
        "conversation": conversation,
        "output_format": "jsonl" if "--json" in flags else None,
        "flags": flags,
        "argv_order": argv_order,
        "sandbox_mode": sandbox_mode,
        "config_overrides": config_overrides,
        "add_dir": None,
        "tools": None,
    }


def parse_claude_or_antigravity_argv(argv):
    is_claude = "--strict-mcp-config" in argv
    prompt, conversation, output_format = None, None, None
    add_dir, tools = None, None
    flags, argv_order = [], []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-p", "--print", "--prompt") and i + 1 < len(argv):
            argv_order.append(arg)
            prompt, i = argv[i + 1], i + 2
        elif arg in ("--conversation", "--resume") and i + 1 < len(argv):
            argv_order.append(arg)
            conversation, i = argv[i + 1], i + 2
        elif arg == "--output-format" and i + 1 < len(argv):
            argv_order.append(arg)
            output_format, i = argv[i + 1], i + 2
        elif arg == "--add-dir" and i + 1 < len(argv):
            argv_order.append(arg)
            add_dir = argv[i + 1]
            flags += ["--add-dir", add_dir]
            i += 2
        elif arg == "--tools" and i + 1 < len(argv):
            argv_order.append(arg)
            tools = argv[i + 1]
            flags += ["--tools", tools]
            i += 2
        else:
            flags.append(arg)
            if arg.startswith("-"):
                argv_order.append(arg)
            i += 1
    return {
        "worker_format": "claude" if is_claude else "antigravity",
        "prompt": prompt,
        "conversation": conversation,
        "output_format": output_format,
        "flags": flags,
        "argv_order": argv_order,
        "sandbox_mode": None,
        "config_overrides": [],
        "add_dir": add_dir,
        "tools": tools,
    }


def run_recursive_probe(probe):
    """Spawns a grandchild Python process inside this Worker's tree that tries Bridge.execute and Bridge.plan."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = (
        "import json, subprocess, sys\n"
        "probe = json.loads(sys.argv[1])\n"
        "inner = (\n"
        "    'import json, sys\\n'\n"
        "    f'sys.path.insert(0, {probe[\"root\"]!r})\\n'\n"
        "    'import bridgecore\\n'\n"
        "    'b = bridgecore.Bridge(**probe[\"bridge_args\"])\\n'\n"
        "    'out = {}\\n'\n"
        "    'for kind in (\"execute\", \"plan\"):\\n'\n"
        "    '    try:\\n'\n"
        "    '        getattr(b, kind)(probe[\"worker\"], \"nested task\", probe[\"work_dir\"])\\n'\n"
        "    '        out[kind] = \"ALLOWED\"\\n'\n"
        "    '    except bridgecore.BridgeError as exc:\\n'\n"
        "    '        out[kind] = f\"REFUSED: {exc}\"\\n'\n"
        "    'with open(probe[\"result_path\"], \"w\", encoding=\"utf-8\") as f:\\n'\n"
        "    '    json.dump(out, f)\\n'\n"
        ")\n"
        "p = subprocess.run([sys.executable, '-c', inner], input='', text=True,\n"
        "                   env={**__import__('os').environ, 'PROBE_PAYLOAD': sys.argv[1]})\n"
        "sys.exit(p.returncode)\n"
    )
    # Simpler direct grandchild chain: worker -> intermediate child -> grandchild bridge caller
    mid_script = (
        "import json, os, subprocess, sys\n"
        "payload = sys.argv[1]\n"
        "leaf = (\n"
        "    'import json, sys\\n'\n"
        "    'probe = json.loads(sys.argv[1])\\n'\n"
        "    'sys.path.insert(0, probe[\"root\"])\\n'\n"
        "    'import bridgecore\\n'\n"
        "    'b = bridgecore.Bridge(**probe[\"bridge_args\"])\\n'\n"
        "    'out = {}\\n'\n"
        "    'for kind in (\"execute\", \"plan\"):\\n'\n"
        "    '    try:\\n'\n"
        "    '        getattr(b, kind)(probe[\"worker\"], \"nested task\", probe[\"work_dir\"])\\n'\n"
        "    '        out[kind] = \"ALLOWED\"\\n'\n"
        "    '    except bridgecore.BridgeError as exc:\\n'\n"
        "    '        out[kind] = f\"REFUSED: {exc}\"\\n'\n"
        "    'with open(probe[\"result_path\"], \"w\", encoding=\"utf-8\") as f:\\n'\n"
        "    '    json.dump(out, f)\\n'\n"
        ")\n"
        "subprocess.run([sys.executable, '-c', leaf, payload], check=True)\n"
    )
    payload = dict(probe, root=root)
    subprocess.run([sys.executable, "-c", mid_script, json.dumps(payload)], check=True)


def build_antigravity_output(config, conversation, response):
    cli_status = config.get("cli_status", "SUCCESS")
    payload = {
        "conversation_id": conversation or config.get("new_conversation_id") or "fake-new-conversation",
        "status": cli_status,
        "response": response,
        "duration_seconds": float(config.get("duration", 0)),
    }
    if config.get("cli_error"):
        payload["error"] = config["cli_error"]
    if config.get("denied"):
        payload["denied_actions"] = [{"action": "command", "display_name": "RunCommand"}]
    if "num_turns" in config:
        payload["num_turns"] = config["num_turns"]
    if "usage" in config:
        payload["usage"] = config["usage"]
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def build_claude_output(config, conversation, response):
    cli_status = config.get("cli_status", "SUCCESS")
    is_error = bool(config.get("is_error", cli_status != "SUCCESS"))
    if not is_error and cli_status == "SUCCESS":
        subtype = "success"
    else:
        subtype = cli_status if cli_status != "SUCCESS" else "error_during_execution"
    denials = [{"tool_name": "Bash", "reason": "permission denied"}] if config.get("denied") else []
    payload = {
        "type": "result",
        "subtype": subtype,
        "is_error": is_error,
        "api_error_status": None,
        "session_id": conversation or config.get("new_conversation_id") or "fake-claude-session",
        "duration_ms": int(float(config.get("duration", 0)) * 1000),
        "result": response,
        "permission_denials": denials,
    }
    if config.get("cli_error"):
        payload["error"] = config["cli_error"]
    if "num_turns" in config:
        payload["num_turns"] = config["num_turns"]
    if "usage" in config:
        u = config["usage"] or {}
        in_tok = u.get("input_tokens")
        cache_read = u.get("cache_read_tokens")
        base_in = (in_tok - (cache_read or 0)) if isinstance(in_tok, int) else None
        payload["usage"] = {
            "input_tokens": base_in,
            "cache_creation_input_tokens": 0 if base_in is not None else None,
            "cache_read_input_tokens": cache_read,
            "output_tokens": u.get("output_tokens"),
            "output_tokens_details": {"thinking_tokens": u.get("thinking_tokens")},
        }
    if "model_usage" in config:
        payload["modelUsage"] = config["model_usage"]
        return json.dumps(payload).encode("ascii")      # escaped: a key may hold a lone surrogate
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def build_codex_output(config, conversation, response, truncated=False):
    tid = conversation or config.get("new_conversation_id") or "fake-codex-thread"
    lines = [
        json.dumps({"type": "thread.started", "thread_id": tid}),
        json.dumps({"type": "item.completed", "item": {"id": "item_0", "type": "error",
                                                       "message": "warning noise", "severity": "warning"}}),
        json.dumps({"type": "turn.started"}),
    ]
    if response is not None:
        lines.append(json.dumps({
            "type": "item.completed",
            "item": {"id": "item_1", "type": "agent_message", "text": response, "phase": "final_answer"},
        }))
    if not truncated:
        cli_status = config.get("cli_status", "SUCCESS")
        if cli_status == "SUCCESS":
            codex_usage = {}
            if "usage" in config and isinstance(config["usage"], dict):
                u = config["usage"]
                codex_usage = {
                    "input_tokens": u.get("input_tokens"),
                    "cached_input_tokens": u.get("cache_read_tokens"),
                    "cache_write_input_tokens": 0,
                    "output_tokens": u.get("output_tokens"),
                    "reasoning_output_tokens": u.get("thinking_tokens"),
                }
            lines.append(json.dumps({"type": "turn.completed", "usage": codex_usage}))
        else:
            lines.append(json.dumps({
                "type": "turn.failed",
                "error": {"message": config.get("cli_error", "codex turn failed")},
            }))
    return ("\n".join(lines) + "\n").encode("utf-8")


def run_fs_actions(actions):
    """Optional filesystem and git mutations performed inside os.getcwd() during the turn."""
    cwd = os.getcwd()
    for action in actions:
        op = action.get("op")
        raw_path = action.get("path", "")
        target = raw_path if os.path.isabs(raw_path) else os.path.join(cwd, *raw_path.split("/"))
        if op == "write":
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8", newline="") as f:
                f.write(action.get("content", ""))
        elif op == "delete":
            os.remove(target)
        elif op == "mkdir":
            os.makedirs(target, exist_ok=True)
        elif op == "git":
            subprocess.run(
                ["git", "-c", "user.name=FakeWorker", "-c", "user.email=fake@example.com",
                 "-c", "commit.gpgsign=false", *action["args"]],
                cwd=cwd, check=True, stdin=subprocess.DEVNULL, capture_output=True, timeout=20,
            )


def main():
    argv = sys.argv[1:]
    if argv[:1] == ["--tree-node"]:
        return tree_node(argv[1], argv[2], int(argv[3]))
    config = {}
    if argv[:1] == ["--fake-config"]:
        if os.path.isfile(argv[1]):
            with open(argv[1], "r", encoding="utf-8") as f:
                config = json.load(f)
        argv = argv[2:]

    if "--version" in argv:
        delay = float(config.get("version_delay", 0))
        if delay > 0:
            time.sleep(delay)
        if config.get("version_record_dir"):
            os.makedirs(config["version_record_dir"], exist_ok=True)
            rec_file = os.path.join(config["version_record_dir"], f"version-{os.getpid()}.json")
            with open(rec_file, "w", encoding="utf-8") as f:
                json.dump({"env": dict(os.environ)}, f)
        sys.stdout.write(config.get("version_text", "fake-worker 1.0.0") + "\n")
        sys.stdout.flush()
        sys.exit(int(config.get("version_exit_code", 0)))

    if argv[:1] == ["exec"]:
        parsed_args = parse_codex_argv(argv)
    else:
        parsed_args = parse_claude_or_antigravity_argv(argv)

    prompt = parsed_args["prompt"]
    conversation = parsed_args["conversation"]
    worker_format = config.get("worker_format") or parsed_args["worker_format"]

    if not prompt:
        sys.stderr.write("error: Error: empty prompt.\n")
        sys.exit(1)

    text = effective_prompt(prompt)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if config.get("record_path"):
        with open(config["record_path"], "w", encoding="utf-8") as f:
            json.dump(dict(
                worker_format=worker_format,
                flags=parsed_args["flags"],
                output_format=parsed_args["output_format"],
                conversation=conversation,
                prompt_arg_chars=len(prompt),
                prompt_chars=len(text),
                prompt_sha256=digest,
                cwd=os.getcwd(),
                argv_order=parsed_args["argv_order"],
                raw_argv=argv,
                sandbox_mode=parsed_args["sandbox_mode"],
                config_overrides=parsed_args["config_overrides"],
                add_dir=parsed_args["add_dir"],
                tools=parsed_args["tools"],
                env=dict(os.environ),
            ), f)

    if config.get("tree_dir"):
        record_pid(config["tree_dir"], "worker")
        spawn_node(config["tree_dir"], "child", 1)

    if config.get("fs_actions"):
        run_fs_actions(config["fs_actions"])

    if config.get("ready_file"):
        with open(config["ready_file"], "w", encoding="utf-8") as f:
            f.write("ready")

    deadline = time.monotonic() + float(config.get("duration", 0))
    probe_done = False
    step = 0
    while True:
        if not probe_done and config.get("recursive_probe"):
            # Wait briefly so runner.py has recorded worker_process in status.json
            time.sleep(0.3)
            run_recursive_probe(config["recursive_probe"])
            probe_done = True
        if time.monotonic() >= deadline:
            break
        if config.get("progressive"):
            sys.stderr.write("progress %d\n" % step)
            sys.stderr.flush()
            step += 1
        time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))

    if config.get("stderr_bytes"):
        line = b"x" * 99 + b"\n"
        sys.stderr.buffer.write(line * (int(config["stderr_bytes"]) // 100))
        sys.stderr.buffer.write(b"last stderr line\n")
        sys.stderr.flush()

    if config.get("stderr_text"):
        sys.stderr.buffer.write(config["stderr_text"].encode("utf-8"))
        sys.stderr.flush()

    worker_status = config.get("worker_status", "SUCCESS")
    response = "Task completed.\nprompt_chars=%d prompt_sha256=%s\n" % (len(text), digest)
    if config.get("extra_response"):
        response += config["extra_response"] + "\n"
    if worker_status:
        claim = config.get("files_changed_claim", "0")
        response += ("\nWORKER RESULT\nStatus: %s\nFiles changed: %s\nTests: N/A\nBuild: N/A\nErrors: 0\n\n"
                     "Summary:\n- fake\n\nNeeds Master Decision: NO\n" % (worker_status, claim))
    output = config.get("output", "valid")
    if output == "empty_response":
        response = ""

    if worker_format == "claude":
        data = build_claude_output(config, conversation, response)
    elif worker_format == "codex":
        data = build_codex_output(config, conversation, response, truncated=(output == "truncated"))
    else:
        data = build_antigravity_output(config, conversation, response)

    if output == "garbage":
        data = b"this is not json {{{"
    elif output == "empty":
        data = b""
    elif output == "preamble":
        data = b"some banner line\nanother line\n" + data

    sys.stdout.buffer.write(data)
    sys.stdout.flush()
    sys.exit(int(config.get("exit_code", 0)))


if __name__ == "__main__":
    main()
