#!/usr/bin/env python3
"""End-to-end app isolation through mem0-brady's PACKAGED entry points.

``tests/contract/test_app_scoped_inference.py`` proves the SDK patch inside one
interpreter. This proves the shipped integration: the installed
``mem0-mcp-selfhosted`` server answering real streamable-HTTP MCP calls, and the
plugin's own ``hooks/run-stop.sh`` / ``run-precompact.sh`` wrappers — through
lib-scope.sh's app resolution — driving the installed ``mem0-hook-*`` console
scripts, both over MCP (compose/external stacks) and in-process (managed).

Everything is isolated: a throwaway HOME (so the wrappers read a config this
script writes, never ~/.config/mem0-brady), embedded Qdrant + SQLite under a
temp dir, and a deterministic stdlib fake of the OpenAI chat + embeddings API on
loopback. The fake records every extraction prompt, which is how leaks are seen:
app B's prompt must never contain app A's conversation or memories.

Per writer, holding user, agent and run constant across apps ``alpha``/``beta``:

  0. seed a LEGACY memory (no app_id) through the SDK directly;
  1. alpha writes fact F                   -> stored in alpha;
     its prompt carries no legacy transcript (no app provenance);
  2. beta writes the same F                -> stored in beta too (not deduped
     against alpha); prompt carries none of alpha's context or memories;
  3. beta writes F again                   -> deduped (beta still has one F);
     prompt carries beta's own prior message and memory, still nothing of alpha;
  4. every stored row carries the app its writer was scoped to; entity links
     never cross apps.

Usage — point it at the bin dir of an install made the way the plugin makes one
(and patched by patches/apply.py), e.g. an isolated `uv tool install`:

    python3 tests/packaged/verify_app_scope.py --bin-dir <tool-bin-dir>

Exit 0 = every check passed. Stdlib only, so it runs under any python3; the
store inspection and legacy seed run under the install's own interpreter.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[3]
DIMS = 8
USER_AGENT = "canary-agent"
RUN = "canary-run"
HOOK_AGENT = "claude"  # lib-scope.sh's default agent_id
FACT = "Canary likes paper kites"
LEGACY_FACT = "Canary owns a legacy kite"

FAILURES: list[str] = []


def check(ok: bool, label: str) -> None:
    print(("  PASS " if ok else "  FAIL ") + label)
    if not ok:
        FAILURES.append(label)


# --- deterministic fake model endpoint ---------------------------------------


class FakeOpenAI(BaseHTTPRequestHandler):
    fact = FACT
    prompts: list[str] = []
    lock = threading.Lock()

    def log_message(self, *args):  # keep the report readable
        pass

    def _reply(self, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path.endswith("/embeddings"):
            inputs = payload.get("input")
            inputs = inputs if isinstance(inputs, list) else [inputs]
            # One constant vector: every stored memory is a maximal-similarity
            # candidate, so only the SCOPE filter decides what extraction sees.
            vec = [1.0] + [0.0] * (DIMS - 1)
            self._reply({
                "object": "list", "model": payload.get("model", "fake"),
                "data": [{"object": "embedding", "index": i, "embedding": vec} for i in range(len(inputs))],
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            })
            return
        if self.path.endswith("/chat/completions"):
            with FakeOpenAI.lock:
                FakeOpenAI.prompts.append(json.dumps(payload.get("messages", [])))
                fact = FakeOpenAI.fact
            self._reply({
                "id": "fake", "object": "chat.completion", "created": 0, "model": payload.get("model", "fake"),
                "choices": [{"index": 0, "finish_reason": "stop", "message": {
                    "role": "assistant", "content": json.dumps({"memory": [{"text": fact}]})}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            })
            return
        self.send_error(404)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --- minimal streamable-HTTP MCP client --------------------------------------

_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class MCP:
    def __init__(self, url: str):
        self.url, self.session, self.next_id = url, None, 0

    def _post(self, body: dict):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self.session:
            headers["mcp-session-id"] = self.session
        req = urllib.request.Request(self.url, json.dumps(body).encode(), headers)
        with _NO_PROXY.open(req, timeout=120) as resp:
            self.session = resp.headers.get("mcp-session-id", self.session)
            raw = resp.read().decode()
        if "id" not in body:
            return None
        if resp.headers.get("Content-Type", "").startswith("text/event-stream"):
            raw = "\n".join(line[5:].strip() for line in raw.splitlines() if line.startswith("data:"))
        return json.loads(raw)

    def request(self, method: str, params: dict):
        self.next_id += 1
        reply = self._post({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params})
        if "error" in reply:
            raise RuntimeError(reply["error"])
        return reply["result"]

    def connect(self):
        self.request("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                    "clientInfo": {"name": "verify-app-scope", "version": "0"}})
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def tool(self, name: str, **args):
        result = self.request("tools/call", {"name": name, "arguments": args})
        text = "".join(c.get("text", "") for c in result.get("content", []))
        return json.loads(text) if text.strip().startswith(("{", "[")) else text


# --- the install under test --------------------------------------------------


class Install:
    def __init__(self, bin_dir: Path):
        self.bin_dir = bin_dir
        shebang = (bin_dir / "mem0-hook-stop").read_text().splitlines()[0]
        self.python = shebang[2:].strip()

    def run_py(self, code: str, env: dict) -> str:
        out = subprocess.run([self.python, "-c", code], env=env, capture_output=True, text=True, timeout=300)
        if out.returncode != 0:
            raise RuntimeError(out.stderr[-2000:])
        return out.stdout

    def sdk_identity(self, env: dict) -> dict:
        return json.loads(self.run_py(
            "import importlib.metadata as m, json, mem0.memory.main as s;"
            "print(json.dumps({'version': m.version('mem0ai'), 'file': s.__file__,"
            "'patched': callable(getattr(s, '_inference_scope', None))}))", env))

    def seed_legacy(self, env: dict, user: str, agent: str, run: str | None) -> None:
        FakeOpenAI.fact = LEGACY_FACT
        # The only way to produce an app-less row: marketplace writers all
        # supply an app (server default 'general', lib-scope default 'general').
        self.run_py(
            "from mem0_mcp_selfhosted.config import build_config\n"
            "from mem0_mcp_selfhosted.server import register_providers, register_embedders\n"
            "from mem0 import Memory\n"
            "cfg, providers, _ = build_config(); register_providers(providers); register_embedders()\n"
            f"Memory.from_config(cfg).add('LEGACY-CTX private marker about kites', user_id={user!r},"
            f" agent_id={agent!r}, run_id={run!r})\n", env)

    def dump_store(self, env: dict) -> list[dict]:
        return json.loads(self.run_py(
            "import json, os\nfrom qdrant_client import QdrantClient\n"
            "c = QdrantClient(path=os.environ['MEM0_QDRANT_PATH'])\nrows = []\n"
            "for col in c.get_collections().collections:\n"
            "    pts, _ = c.scroll(col.name, limit=1000, with_payload=True)\n"
            "    rows += [dict(p.payload, _collection=col.name, _id=str(p.id)) for p in pts]\n"
            "print(json.dumps(rows, default=str))\n", env))


def model_env(base_url: str, store: Path, user: str) -> dict:
    return {
        "MEM0_LLM_PROVIDER": "openai", "MEM0_LLM_MODEL": "gpt-4o-mini",
        "MEM0_EMBED_PROVIDER": "openai", "MEM0_EMBED_MODEL": "fake-embed", "MEM0_EMBED_DIMS": str(DIMS),
        "OPENAI_API_KEY": "sk-fake", "OPENAI_BASE_URL": base_url,
        "MEM0_QDRANT_PATH": str(store / "qdrant"), "MEM0_HISTORY_DB_PATH": str(store / "history.db"),
        "MEM0_COLLECTION": "verify_app_scope", "MEM0_USER_ID": user,
        "MEM0_ENABLE_GRAPH": "false", "MEM0_RERANK_PROVIDER": "", "MEM0_TELEMETRY": "false",
    }


def base_env(home: Path) -> dict:
    # Deliberately NOT os.environ: this session's own MEM0_* scopes and
    # CLAUDE_PROJECT_DIR would otherwise decide the app the wrappers resolve.
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin",
           "LANG": "C.UTF-8", "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
           "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy",
                "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


HOOK_KNOBS = {
    "MEM0_CAPTURE_ENABLED": "true", "MEM0_HANDOFF_ENABLED": "false",
    "MEM0_CAPTURE_MIN_TURN_SECONDS": "0", "MEM0_CAPTURE_MIN_INTERVAL": "0",
    "MEM0_MIN_USER_LEN": "1", "MEM0_MIN_ASSISTANT_LEN": "1",
}


def make_home(root: Path, install: Install, env_file: dict) -> Path:
    home = root / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    for exe in install.bin_dir.iterdir():
        if exe.name.startswith("mem0-"):
            (home / ".local" / "bin" / exe.name).symlink_to(exe)
    cfg = home / ".config" / "mem0-brady"
    cfg.mkdir(parents=True)
    (cfg / ".env").write_text("".join(f'{k}="{v}"\n' for k, v in env_file.items()))
    return home


def app_dirs(root: Path) -> dict[str, Path]:
    dirs = {}
    for app in ("alpha", "beta"):
        d = root / "checkouts" / app
        d.mkdir(parents=True)
        (d / ".mem0-brady.json").write_text(json.dumps({"app_id": app}))
        dirs[app] = d
    return dirs


# --- writers -----------------------------------------------------------------


def hook_writer(script: str, event: str, home: Path, env: dict, dirs: dict[str, Path], root: Path):
    counter = iter(range(1000))

    def write(app: str, marker: str) -> None:
        n = next(counter)
        transcript = root / f"transcript-{event}-{n}.jsonl"
        transcript.write_text("\n".join(json.dumps(line) for line in [
            {"type": "user", "message": {"role": "user", "content": f"{marker} we talked about kites"}},
            {"type": "assistant", "message": {"role": "assistant", "content": "Noted, kites it is."}},
        ]) + "\n")
        payload = {"session_id": f"verify-{event}-{n}", "transcript_path": str(transcript),
                   "cwd": str(dirs[app]), "hook_event_name": event, "trigger": "auto"}
        out = subprocess.run(["bash", str(PLUGIN_ROOT / "hooks" / script)], input=json.dumps(payload),
                             cwd=dirs[app], env=env, capture_output=True, text=True, timeout=300)
        # Hooks fail open — rc stays 0 and the failure is only a logged ERROR.
        # (A bare "Traceback" is not one: qdrant-client's __del__ at interpreter
        # shutdown prints an ignored one after every successful in-process run.)
        # The UNPATCHED report is the one expected ERROR: it is asserted on its
        # own (sdk identity), and letting it through means a pristine SDK shows
        # its leaks below instead of aborting the run before them.
        errors = [line for line in out.stderr.splitlines()
                  if line.startswith(("ERROR", "CRITICAL")) and "UNPATCHED" not in line]
        if out.returncode != 0 or errors:
            raise RuntimeError(f"{script} rc={out.returncode}: {out.stderr[-1500:]}")

    return write


def mcp_writer(client: MCP, user: str):
    def write(app: str, marker: str) -> None:
        client.tool("add_memory", text=f"{marker} we talked about kites", user_id=user,
                    agent_id=USER_AGENT, run_id=RUN, app_id=app)
    return write


# --- the scenario ------------------------------------------------------------


def scenario(name: str, write, count, seeded_legacy: bool) -> None:
    """Steps 1–3 for one writer. ``count(app)`` -> rows holding FACT in app."""
    print(f"\n[{name}]")

    def prompts_during(step):
        start = len(FakeOpenAI.prompts)
        step()
        return "\n".join(FakeOpenAI.prompts[start:])

    FakeOpenAI.fact = FACT
    alpha = prompts_during(lambda: write("alpha", "ALPHA-CTX-1"))
    check(count("alpha") == 1, "alpha stores the fact")
    if seeded_legacy:
        check("LEGACY-CTX" in "\n".join(FakeOpenAI.prompts), "legacy seed went through inference")
        check("LEGACY-CTX" not in alpha, "alpha's extraction never sees the app-less legacy transcript")
        check(LEGACY_FACT not in alpha, "alpha's extraction never sees the app-less legacy memory")

    beta = prompts_during(lambda: write("beta", "BETA-CTX-1"))
    check(count("beta") == 1, "beta stores the SAME fact (not deduped against alpha)")
    check("ALPHA-CTX-1" not in beta, "beta's extraction never sees alpha's transcript")
    check(FACT not in beta, "beta's extraction never sees alpha's memory as a candidate")

    repeat = prompts_during(lambda: write("beta", "BETA-CTX-2"))
    check(count("beta") == 1, "beta's repeat of the fact is deduped within beta")
    check("BETA-CTX-1" in repeat, "beta's repeat sees beta's own prior message")
    check(FACT in repeat, "beta's repeat sees beta's own memory as a candidate")
    check("ALPHA-CTX-1" not in repeat, "beta's repeat still never sees alpha")
    check(count("alpha") == 1, "alpha is untouched by beta's writes")


def verify_rows(name: str, rows: list[dict], user: str, expect_agent: str, expect_run: str | None) -> None:
    print(f"\n[{name}: persisted rows]")
    memories = [r for r in rows if "data" in r and r.get("user_id") == user]
    entities = [r for r in rows if "linked_memory_ids" in r and r.get("user_id") == user]
    scoped = [m for m in memories if m.get("data") == FACT]
    check(sorted(str(m.get("app_id")) for m in scoped) == ["alpha", "beta"], "exactly one fact row per app")
    check(all(m.get("agent_id") == expect_agent for m in scoped), f"fact rows carry agent_id={expect_agent}")
    check(all(m.get("run_id") == expect_run for m in scoped), f"fact rows carry run_id={expect_run}")
    by_id = {m["_id"]: m.get("app_id") for m in memories}
    check(bool(entities), "entities were extracted (spaCy present, so links are actually exercised)")
    crossed = [e for e in entities for mid in e["linked_memory_ids"]
               if mid in by_id and by_id[mid] != e.get("app_id")]
    check(not crossed, "no entity links a memory from another app")


# --- main --------------------------------------------------------------------


def wait_for(port: int, proc: subprocess.Popen, log: Path, timeout: float = 120) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited rc={proc.returncode}:\n{log.read_text()[-3000:]}")
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.5)
    raise RuntimeError("server did not start listening")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bin-dir", required=True, type=Path, help="bin dir holding mem0-mcp-selfhosted and mem0-hook-*")
    parser.add_argument("--keep", action="store_true", help="keep the temp dir for inspection")
    args = parser.parse_args()

    install = Install(args.bin_dir.resolve())
    root = Path(tempfile.mkdtemp(prefix="mem0-verify-app-scope-"))
    fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenAI)
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{fake.server_address[1]}/v1"
    print(f"install: {install.bin_dir}  (python {install.python})\nworkdir: {root}")

    try:
        # ---- MCP: the packaged server, written to by the tool AND by the hooks
        mcp_root = root / "mcp"
        mcp_root.mkdir()
        port = free_port()
        mcp_url = f"http://127.0.0.1:{port}/mcp"
        users = {"tool": "canary-mcp-tool", "stop": "canary-mcp-stop", "precompact": "canary-mcp-precompact"}
        server_env = base_env(mcp_root) | model_env(base_url, mcp_root / "store", users["tool"]) | {
            "MEM0_TRANSPORT": "streamable-http", "MEM0_HOST": "127.0.0.1", "MEM0_PORT": str(port),
            "PYTHONUNBUFFERED": "1"}
        identity = install.sdk_identity(server_env)
        print(f"\nSDK the install loads: mem0ai {identity['version']} at {identity['file']} patched={identity['patched']}")
        check(identity["patched"], "installed SDK carries the app-scope patch")
        # Seeded in each writer's own user/agent/run, so only app provenance
        # separates the legacy row from what the writer then sees. Hooks write
        # lib-scope's default agent and no run (no workstream is active).
        for key, user in users.items():
            agent, run = (USER_AGENT, RUN) if key == "tool" else (HOOK_AGENT, None)
            install.seed_legacy(server_env | {"MEM0_USER_ID": user}, user, agent, run)

        log = mcp_root / "server.log"
        with open(log, "w") as log_handle:
            server = subprocess.Popen([str(install.bin_dir / "mem0-mcp-selfhosted")], env=server_env,
                                      stdout=log_handle, stderr=subprocess.STDOUT)
        try:
            wait_for(port, server, log)
            client = MCP(mcp_url)
            client.connect()

            def mcp_count(user):
                def count(app):
                    got = client.tool("get_memories", user_id=user, app_id=app, limit=100)
                    rows = got.get("results", got) if isinstance(got, dict) else got
                    return sum(1 for r in rows if r.get("memory") == FACT)
                return count

            scenario("MCP add_memory tool", mcp_writer(client, users["tool"]), mcp_count(users["tool"]), True)

            got = client.tool("add_memory", text="NOAPP-CTX unrelated", user_id=users["tool"], infer=False)
            rows = got.get("results", got) if isinstance(got, dict) else got
            check(bool(rows), "add_memory without app_id still writes (server default applies)")

            mcp_home = make_home(mcp_root, install, {"MEM0_BRADY_STACK": "compose", "MEM0_BRADY_MCP_URL": mcp_url})
            dirs = app_dirs(mcp_root)
            for event, script in (("Stop", "run-stop.sh"), ("PreCompact", "run-precompact.sh")):
                user = users[event.lower()]
                env = base_env(mcp_home) | HOOK_KNOBS | {"MEM0_USER_ID": user}
                scenario(f"{script} over MCP", hook_writer(script, event, mcp_home, env, dirs, mcp_root),
                         mcp_count(user), True)
        finally:
            server.terminate()
            server.wait(timeout=30)
        server_log = log.read_text()
        check("loaded with app-scoped inference" in server_log, "server logs that it loaded the patched SDK")

        rows = install.dump_store(server_env)
        verify_rows("MCP add_memory tool", rows, users["tool"], USER_AGENT, RUN)
        noapp = [r for r in rows if r.get("data", "").startswith("NOAPP-CTX")]
        check([r.get("app_id") for r in noapp] == ["general"], "app-less add_memory lands in app 'general'")
        for event in ("stop", "precompact"):
            # Hooks write agent_id from lib-scope's default and no run_id
            # (no workstream is active) — constant across both apps either way.
            verify_rows(f"{event} over MCP", rows, users[event], HOOK_AGENT, None)

        # ---- in-process: managed-stack hooks drive mem0 themselves
        local_root = root / "inprocess"
        local_root.mkdir()
        local_users = {"Stop": "canary-local-stop", "PreCompact": "canary-local-precompact"}
        local_model = model_env(base_url, local_root / "store", "unused")
        local_home = make_home(local_root, install, {"MEM0_BRADY_STACK": "managed"} | local_model)
        dirs = app_dirs(local_root)
        for event, script in (("Stop", "run-stop.sh"), ("PreCompact", "run-precompact.sh")):
            user = local_users[event]
            env = base_env(local_home) | HOOK_KNOBS | local_model | {"MEM0_USER_ID": user}
            install.seed_legacy(env, user, HOOK_AGENT, None)

            def local_count(app, env=env, user=user):
                return sum(1 for r in install.dump_store(env)
                           if r.get("user_id") == user and r.get("app_id") == app and r.get("data") == FACT)

            scenario(f"{script} in-process", hook_writer(script, event, local_home, env, dirs, local_root),
                     local_count, True)
            verify_rows(f"{script} in-process", install.dump_store(env), user, HOOK_AGENT, None)
    finally:
        fake.shutdown()
        if args.keep or FAILURES:
            print(f"\nkept workdir: {root}")
        else:
            shutil.rmtree(root, ignore_errors=True)

    print(f"\n{'ALL CHECKS PASSED' if not FAILURES else f'{len(FAILURES)} CHECK(S) FAILED'}")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
