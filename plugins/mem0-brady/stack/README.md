# stack — the Docker stack

Qdrant + the mem0 MCP server, in Docker, for the `compose` stack mode. Lives here
rather than in a loose directory so the server image builds from the **vendored
fork at `../server`** — the same source the plugin installs the recall/capture
hooks from.

That is the entire reason this moved. Previously the image installed from
`git+https://github.com/brady-zip/mem0-mcp-selfhosted.git` (unpinned `main`)
while the hooks installed from `../server`. Both happened to be v0.11.0, but
nothing enforced it: a change to `hooks.py` would reach the hooks on the next
`/mem0-brady:setup` and the server only on the next image rebuild. Now there is
one source of truth, by construction.

## Run it

```bash
MEM0_BRADY_STACK=compose /mem0-brady:setup
```

That is the whole procedure. Setup renders `~/.config/mem0-brady/.env`, installs
the vendored server as a host tool for the hooks, then builds and starts this
stack from that same config.

### There is deliberately no `.env` beside this file

Config lives **only** in `~/.config/mem0-brady/.env` — the same file the hooks
`source`. Compose reads it twice: `--env-file` for its own interpolation (the
storage path, the host ports, the project name) and `env_file:` to inject the
server's half into the container.

That is not tidiness. A second copy in the source tree is how a live
`OPENAI_API_KEY` ends up committed-adjacent in a checkout, and how an edit lands
on the copy nothing reads — a failure that looks exactly like the edit not
working. One file cannot drift from itself.

**Quoting is load-bearing**, because two parsers read that one file and they
disagree about bare values. Compose accepts `K=two words`; `source` runs `words`
as a command and leaves `K` empty. Quote anything containing a space, `;`, `*`,
`{` or `#`. Quoted values come back byte-identical from both.

### Rebuild only the MCP server

Run this from the root of the `bradys-marketplace` checkout you want to deploy,
with Qdrant already running. The explicit Compose file selects that checkout's
vendored server as the build source. `--no-deps` keeps the running Qdrant
container and its storage mount in place.

```bash
mem0_config="$HOME/.config/mem0-brady/.env"
MEM0_BRADY_CONFIG_ENV="$mem0_config" docker compose \
  -f "$PWD/plugins/mem0-brady/stack/docker-compose.yml" \
  --env-file "$mem0_config" up -d --build --no-deps mem0-mcp
bash plugins/mem0-brady/scripts/doctor.sh
```

Doctor reports the running containers' Compose files, image IDs, creation and
start times, the installed SDK patch status, and the live Qdrant mount.

Run the same command without `--build` after editing only the server's config.
Compose applies the change by recreating the server container.

## compose vs external

`compose` means *this plugin runs the server*. `external` means *somebody else
does* — a tunnelled server, or a cloud container booting from a shared config —
and the plugin then owns no containers, no storage, and no key. Both drive mem0
over MCP; only `compose` builds and starts anything.

## Qdrant does not need publishing

The plugin's hooks reach mem0 **through this server**, not around it, so the
host never contacts Qdrant. `MEM0_BRADY_QDRANT_HOST_PORT` publishes it on
loopback anyway because it is genuinely useful — `/mem0-brady:migrate` and any
direct inspection (`curl .../collections`) use it — but nothing in normal
operation depends on it. Drop the `ports:` entry from the `qdrant` service if
you would rather it stayed sealed inside the compose network.

Store identity lives here and **only** here: an external plugin install holds no
collection, no `user_id` and no API key, so there is no second copy to drift out
of sync.

## Storage

The current Compose file stores live data in the Docker volume
`<project>_qdrant-storage`. The project defaults to `mem0-host` and changing it
selects a different volume. `MEM0_BRADY_QDRANT_SNAPSHOTS` selects the host path
mounted at `/qdrant/snapshots`. `MEM0_BRADY_QDRANT_STORAGE` selects the old host
directory mounted read-only at `/qdrant/restore`.

Older containers can still use a host bind mount for live storage at
`/qdrant/storage`. A full `docker compose up` from this checkout can recreate
Qdrant with the named volume and start an empty store. Keep the server-only
command above for MCP updates and migrate the live data before recreating
Qdrant with the new layout.

## Tunnel + Access

`cloudflared/config.example.yml` exposes the server to Claude cloud
containers/routines. Gate it with a Cloudflare Access application — the endpoint
holds your OpenAI key and controls shared memory. Two ways in, and they coexist:

- **Service token** (`CF-Access-Client-Id` / `-Secret` headers) for local CLIs.
- **Managed OAuth** for claude.ai connectors, which cannot send those headers.
  Enabling it does not disturb the service-token path. Note that an app whose
  only policy is `decision: non_identity` (service auth) lets no human
  authenticate at all — the OAuth flow reaches the login page and is refused.

## Gotchas

- **DNS-rebinding protection.** The MCP SDK checks the `Host` header; the tunnel
  pins `httpHostHeader: localhost:8081` to satisfy it. Host-validation-looking
  400/403s are this knob.
- **Laptop availability.** Routines run unattended — if this machine is asleep or
  offline the endpoint is dead. `caffeinate`, or move to a small VPS, if
  unattended routines are a hard requirement.
- **Reranker.** Installed (`sentence-transformers`, and the CrossEncoder weights
  are baked at build time). Torch is most of this image's size, so if you don't
  want it, drop `--with sentence-transformers` from the Dockerfile *and* unset
  `MEM0_RERANK_PROVIDER` — `config.py` reads that key whether or not the
  dependency is there, so removing only one of the two breaks startup.
