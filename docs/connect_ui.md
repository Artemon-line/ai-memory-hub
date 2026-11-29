# Connect UI and OAuth Setup

<section class="amh-connect-hero">
  <p class="amh-eyebrow">Local MCP setup</p>
  <h2>Connect clients to one memory endpoint</h2>
  <p>The Connect UI is the user-facing setup page for MCP clients. It shows the active MCP URL and renders copyable URL-only client setup snippets with a style that matches the app page.</p>
  <a href="http://127.0.0.1:8000/connect">Open local Connect UI</a>
</section>

Open it at:

```text {.amh-copy-block}
http://127.0.0.1:8000/connect
```

## Responsibility Boundary

<div class="amh-connect-grid">
<section class="amh-connect-card">
<h3>Connect page</h3>

The MCP client owns sign-in, reauthentication, and token storage:

- `/connect` renders setup and client snippets.
- `/connect/import` provides the signed-in conversation-file import workflow.
- `/connect` does not ask humans to sign in or copy bearer tokens.
- Clients should use the MCP OAuth metadata and authorization flow when auth is
  needed.

Connected agents see exactly two memory tools: `memory_save` and `memory_ask`.
The importer is an explicit operator workflow and posts selected files to
`/operator/memory/import`; it is not advertised as an agent memory tool.

</section>
<section class="amh-connect-card">
<h3>Protected resource</h3>

The MCP endpoint remains a protected resource server:

- `/mcp` and `/memory/*` require a valid bearer token when
  `api.auth: oauth_resource_server` is enabled.
- The hub exposes protected-resource metadata and OAuth authorization-server
  metadata for compliant MCP clients.
- Client account switching is client-driven: use the client's reauth/logout
  flow rather than copying tokens from `/connect`.

</section>
</div>

## Access Modes

`/connect` renders whenever `api.connect.enabled: true`. The page adapts to the
configured auth mode:

<div class="amh-client-matrix">
<article>
<h3>No auth <span class="pending">Local</span></h3>
<code>api.auth: none</code>
<p>Shows the endpoint and client snippets for loopback or trusted-network development. Do not expose this mode to untrusted networks.</p>
</article>
<article>
<h3>Bearer/API key <span>Protected</span></h3>
<code>api.auth: bearer_token</code>
<p>Shows setup guidance without rendering configured secrets. Client header support still needs client-specific verification.</p>
</article>
<article>
<h3>OAuth resource server <span>Preferred</span></h3>
<code>api.auth: oauth_resource_server</code>
<p>Shows OAuth-oriented setup. MCP clients own sign-in, reauthentication, and token storage.</p>
</article>
</div>

## Safe Diagnostics

The Connect UI includes a small diagnostics panel for setup and support. It is
intentionally allowlisted:

- Service readiness mode.
- Metadata, vector, and embedding provider names.
- Vector fallback state.
- Structured logging state.
- OpenTelemetry tracing and metrics state.
- Whether an OTLP endpoint is in use.

The panel does not render memory counts, user identities, bearer tokens, API
keys, DSNs, raw queries, embeddings, or request payloads.

## Supported Providers

Current live support is Google OpenID Connect.

The config model also includes `meta` and `x` provider slots so the Connect UI
can stay provider-shaped, but those providers are not marked supported until
their provider-specific authorization, callback, claim mapping, and tests are
implemented. Treat them as disabled placeholders.

| Provider | Status | Notes |
| --- | --- | --- |
| Google | Supported | Verifies OIDC ID tokens with JOSE/JWKS through the `oauth` extra. |
| Meta | Placeholder | Config slot exists; keep disabled. |
| X | Placeholder | Config slot exists; keep disabled. |

## Packages

Base installs include the server-rendered UI dependencies:

- `jinja2`
- `itsdangerous`

Live provider sign-in requires the OAuth extra:

```bash {.amh-copy-block}
uv sync --extra oauth
```

For package installs:

```bash {.amh-copy-block}
pip install "ai-memory-hub[oauth]"
```

The `oauth` extra installs HTTPX and JOSE/OIDC token verification dependencies.
Without it, the Connect UI can render, but live OAuth sign-in returns a
configuration error.

## Google Setup

Create an OAuth client in Google Cloud and add the exact redirect URI used by
your hub config. For the local example:

```text {.amh-copy-block}
http://127.0.0.1:8000/auth/google/callback
```

Export these secrets before starting the hub:

```bash {.amh-copy-block}
export GOOGLE_CLIENT_ID="your-google-client-id"
export GOOGLE_CLIENT_SECRET="your-google-client-secret"
export AMH_OAUTH_JWT_SECRET="$(openssl rand -base64 48)"
export AMH_SESSION_SECRET="$(openssl rand -base64 48)"
```

`AMH_OAUTH_JWT_SECRET` signs hub-issued MCP bearer tokens returned by the
OAuth token endpoint. Keep it stable while you want existing tokens to remain
valid.

`AMH_SESSION_SECRET` signs browser session state. Keep it stable while you want
browser sign-in sessions to survive restarts.

## Dynamic MCP Clients

MCP clients can dynamically register with the hub's local authorization server.
Dynamic registration is intentionally limited to loopback redirect URIs such as
`http://127.0.0.1:<port>/callback`, `http://localhost:<port>/callback`, or
`http://[::1]:<port>/callback`. Remote hosts, fragments, userinfo, relative
paths, and non-HTTP schemes are rejected.

When a browser is already signed in, `/oauth/authorize` still starts the
configured provider flow for a newly registered dynamic client instead of
silently issuing an authorization code from the existing hub browser session.
Google sign-in is launched with `prompt=select_account` so client logout and
reauthentication can switch to a different Google account.

Because the MCP endpoint exposes both read and write tools, its initial OAuth
challenge advertises the configured `api.oauth.scopes_supported` values. Generic
MCP clients such as OpenCode and Hermes can then request `memory:read` and
`memory:write` during first auth instead of discovering the missing write scope
only after a tool call.

Registered dynamic clients are stored in the configured metadata backend and
expire after `api.oauth.client_registration_ttl_seconds`. Unredeemed
authorization codes stay short-lived and process-local, so abandoned browser
authorization attempts still disappear quickly.

The token endpoint returns hub access tokens plus rotating refresh tokens.
Refresh-token reuse revokes the whole refresh-token family and every linked hub
access token. `/oauth/revoke` accepts either a refresh token or a hub access
token and revokes the matching refresh-token family plus linked access tokens.

Run the built-in local authorization server as a single hub process. Startup
fails when `api.auth: oauth_resource_server` is paired with common multi-worker
deployment hints such as `WEB_CONCURRENCY=2`, `UVICORN_WORKERS=2`, or
`GUNICORN_WORKERS=2`. This keeps the first local MCP setup simple; use a
durable/shared authorization component before relying on dynamic client state
across multiple hub processes.

## Hub Config

User-facing MCP setup should use `api.auth: oauth_resource_server`, set
`api.public_base_url`, and enable `api.connect`.

```yaml {.amh-copy-block}
api:
  host: 127.0.0.1
  port: 8000
  auth: oauth_resource_server
  public_base_url: http://127.0.0.1:8000
  oauth:
    authorization_servers:
      - http://127.0.0.1:8000
    resource: http://127.0.0.1:8000/mcp
    jwt_secret_env: AMH_OAUTH_JWT_SECRET
    client_registration_ttl_seconds: 86400
    refresh_token_ttl_seconds: 2592000
    scopes_supported:
      - memory:read
      - memory:write
  connect:
    enabled: true
    session_secret_env: AMH_SESSION_SECRET
    session_ttl_seconds: 43200
    token_ttl_seconds: 3600
    passport:
      providers: [google]
      google:
        enabled: true
        client_id_env: GOOGLE_CLIENT_ID
        client_secret_env: GOOGLE_CLIENT_SECRET
        callback_url: http://127.0.0.1:8000/auth/google/callback
        allowed_domains: []
        allowed_emails: []
      meta:
        enabled: false
        client_id_env: META_CLIENT_ID
        client_secret_env: META_CLIENT_SECRET
      x:
        enabled: false
        client_id_env: X_CLIENT_ID
        client_secret_env: X_CLIENT_SECRET
```

`allowed_domains` and `allowed_emails` are optional allow-lists for Google
identities. Leave both empty for local testing.

## Local Run

From the repository root:

```bash {.amh-copy-block}
uv sync --extra oauth
export GOOGLE_CLIENT_ID="your-google-client-id"
export GOOGLE_CLIENT_SECRET="your-google-client-secret"
export AMH_OAUTH_JWT_SECRET="$(openssl rand -base64 48)"
export AMH_SESSION_SECRET="$(openssl rand -base64 48)"
uv run aim serve --config examples/google-oauth-connect/config.yaml --host 127.0.0.1 --port 8000
```

Then open:

```text {.amh-copy-block}
http://127.0.0.1:8000/connect
```

## Docker Compose

The main Docker example combines Postgres, PGVector, Ollama embeddings, Google
OAuth, and a public HTTPS URL for agents running off the local host. It
installs the `postgres`, `tokenizer`, and `oauth` extras in the hub image and
binds the hub service to loopback:

```bash {.amh-copy-block}
export GOOGLE_CLIENT_ID="your-google-client-id"
export GOOGLE_CLIENT_SECRET="your-google-client-secret"
export AMH_OAUTH_JWT_SECRET="$(openssl rand -base64 48)"
export AMH_SESSION_SECRET="$(openssl rand -base64 48)"
cd examples/local-stack
export PUBLIC_BASE_URL="https://YOUR-CUSTOM-DOMAIN.app"
sed "s#https://YOUR-CUSTOM-DOMAIN.app#${PUBLIC_BASE_URL}#g" \
  config.oauth-public.yaml > config.oauth-local.yaml
export AMH_CONFIG_FILE=config.oauth-local.yaml
docker compose up --build
```

Open:

```text {.amh-copy-block}
https://YOUR-CUSTOM-DOMAIN.app/connect
```

Any stable HTTPS tunnel or reverse proxy works if the public base URL and Google
redirect URI match. Before starting Compose, generate a local config from
`examples/local-stack/config.oauth-public.yaml` with the active HTTPS URL and
register the matching Google redirect URI:

```text {.amh-copy-block}
https://YOUR-CUSTOM-DOMAIN.app/auth/google/callback
```

After startup, `/connect` should display the active public MCP URL, not
`YOUR-CUSTOM-DOMAIN`. If the placeholder is still visible, the hub will advertise
the wrong OAuth metadata to clients and Google token exchange can fail because
the callback URL no longer matches the OAuth client.

Restart behavior:

- Identities and web sessions persist while the Compose volume and
  `AMH_SESSION_SECRET` stay the same.
- Hub bearer tokens remain valid until expiry or logout while the metadata
  volume and `AMH_OAUTH_JWT_SECRET` stay the same.
- Changing either secret invalidates the matching session or token class.

## Client Verification Matrix

The Connect UI can render snippets before every client has been verified
against the current local release. Keep untested snippets labeled `Unverified`
until the exact command or config has been tested.

<div class="amh-client-matrix">
<article>
<h3>Codex <span>Verified</span></h3>
<code>codex mcp add ai-memory-hub-local --url &lt;mcp-url&gt;</code>
<p>Verified for streamable HTTP setup. Use the MCP URL shown by `/connect`.</p>
</article>
<article>
<h3>Copilot CLI <span>Verified</span></h3>
<code>copilot mcp add --transport http ai-memory-hub http://127.0.0.1:8000/mcp</code>
<p>Verified for streamable HTTP setup.</p>
</article>
<article>
<h3>Claude CLI <span>Verified</span></h3>
<code>claude mcp add --transport http ai-memory-hub-local &lt;mcp-url&gt;</code>
<p>Verified for streamable HTTP setup. Use the MCP URL shown by `/connect`.</p>
</article>
<article>
<h3>Gemini CLI <span>Verified</span></h3>
<code>gemini mcp add ai-memory-hub-local &lt;mcp-url&gt; -t http</code>
<p>After adding it, run `/mcp auth` inside Gemini CLI.</p>
</article>
<article>
<h3>OpenCode <span>Verified</span></h3>
<code>opencode mcp add ai-memory-hub-local --url &lt;mcp-url&gt;</code>
<p>After adding it, run `opencode mcp add ai-memory-hub-local auth`.</p>
</article>
<article>
<h3>Pi <span>Verified</span></h3>
<code>pi install npm:pi-mcp-adapter</code>
<p>Install the adapter, export an existing MCP config from Codex or OpenCode, then run `/mcp auth` inside Pi.</p>
</article>
<article>
<h3>Hermes <span>Verified</span></h3>
<code>hermes mcp add ai-memory-hub-local --url &lt;mcp-url&gt; --auth oauth</code>
<p>Verified for OAuth-backed streamable HTTP setup.</p>
</article>
<article>
<h3>OpenClaw <span class="pending">Unverified</span></h3>
<code>openclaw mcp add ai-memory-hub-local --url &lt;mcp-url&gt; --transport streamable-http --auth oauth</code>
<p>Then run `openclaw mcp login ai-memory-hub-local`. After approval, run `openclaw mcp login ai-memory-hub-local --code &lt;code&gt;`.</p>
</article>
<article>
<h3>Droid <span>Verified</span></h3>
<code>droid mcp add ai-memory-hub-local &lt;mcp-url&gt; --type http</code>
<p>Verified locally for streamable HTTP setup with Droid's HTTP MCP add command.</p>
</article>
<article>
<h3>DeepSeek Harness <span class="pending">Unverified</span></h3>
<pre><code>- id: ai-memory-hub-local
  name: '@deepseek-ai/dsh-mcp-client'
  config:
    serverName: ai-memory-hub-local
    transport: streamable-http
    url: &lt;mcp-url&gt;
    headers:
      Authorization: !!js '`Bearer ${process.env.MCP_TOKEN}`'</code></pre>
<p>Use an environment variable for the token if the harness requires a bearer header.</p>
</article>
<article>
<h3>Qwen Code <span class="pending">Unverified</span></h3>
<code>qwen mcp add --transport http ai-memory-hub-local &lt;mcp-url&gt;</code>
<p>Based on the <a href="https://qwenlm.github.io/qwen-code-docs/en/users/features/mcp/#adding-a-server-qwen-mcp-add">Qwen Code documented HTTP MCP command form</a>; keep labeled unverified until tested against ai-memory-hub.</p>
</article>
</div>

Do not commit OAuth client secrets or captured bearer tokens.

## Zero-token Import Hook Matrix

The Connect page has a separate **Zero-token import hooks** section for moving
completed conversation artifacts into the hub without adding their contents to
model context. These cards do not install or enable hooks and are intentionally
separate from the live MCP client setup snippets.

Each card shows the recipe state, pinned client version (or **Pending
verification**), trigger boundary, registered parser, and a link to the exact
client section in the published import-hook guide. Planned recipes also link to
their tracking issue and do not show copyable commands.

| Client | State | Version | Trigger | Parser |
| --- | --- | --- | --- | --- |
| Codex CLI and app | Implemented | `0.152.0` | `SessionEnd` hook | `codex-rollout-jsonl` |
| Claude Code | Implemented | `2.1.288` | `SessionEnd` hook | `claude-code-session-jsonl` |
| OpenCode | Implemented | `1.19.0` | Explicit post-session export | `opencode-session-json` |
| Gemini CLI | Implemented | `0.57.0` | Explicit export and upload | `gemini-cli-session-json` |
| Pi | Planned | Pending verification | To be verified | `pi-session-jsonl` with `source=pi` |
| Hermes Agent | Planned | Pending verification | To be verified | `hermes-session-jsonl` |
| DeepSeek Harness | Planned | Pending verification | Explicit downloaded export | `deepseek-harness-session-jsonl` |
| OpenClaw | Planned | Pending verification | Coordinated export/backup | `pi-session-jsonl` with `source=openclaw` |

Recipe status is a compatibility claim independent of each client's MCP setup
status. When a planned recipe is verified, its implementation PR must update the
version, trigger, documentation section, and matrix state together.
