# Connect an AI client

After [initializing a project and attaching a PDF](independent-projects.md),
run `make web` and `make mcp`. The website starts detached; open
<http://127.0.0.1:8081/connect> for connection details and use `make web-off`
to stop it. Keep the MCP service running in its terminal. It listens on
<http://127.0.0.1:8000/mcp> by default.

For Claude Code, run `make connect` in another terminal. Restart the client and
use `/mcp` to check the connection. `make reconnect` replaces that connection
and its token; `make disconnect` revokes and removes it. To connect a different
existing project, supply `CLIENT_PROJECT=/absolute/path/to/project` consistently.
These commands do not remove papers or evidence.

`PROJECT_ROOT` selects the research data (default: `releases/project`).
`make mcp PROJECT_ROOT=/path/to/project` uses that project's `registry/`
unless `COLLECTION_REGISTRY` is explicitly overridden. The website's connection
page provides a start command with its configured registry, collections and
profile. Use it when serving a non-default project.

`CLIENT_PROJECT` is different: it selects the existing directory where the
Claude Code connection is registered, not the research data being served.
`make connect` registers `HTTP_URL` and a private credential; it does not select
or start an evidence collection. The default connection name is
`research-evidence-http`. `CLIENT_NAME` can override it; use the same
name and credential settings for reconnect and disconnect.
Existing registrations under another name are not renamed or removed
automatically; pass their original `CLIENT_NAME` when managing them.

To check retrieval independently of a model, use a term present in your papers:

```sh
.venv/bin/research-mcp-check \
  --url http://127.0.0.1:8000/mcp \
  --web-url http://127.0.0.1:8081 \
  --token-file releases/http-local/research-papers-claude-token \
  --collection core --query YOUR_SEARCH_TERM
```

The checker compares MCP context with the browser and JSON API. A connection
alone does not verify scientific content. Tokens are secrets; do not commit or
share them. Only connect services authorized to receive your research text.
The web server is intended for local use, not unauthenticated internet exposure.

## Operator-issued credentials

`research-http-token issue` creates a bearer token in a private file and records
its hash in the server's token registry. Tokens expire after 24 hours by default;
`--expires-in` sets a lifetime in seconds (up to 30 days). To explicitly issue a
non-expiring token, use `--no-expiry` instead. For example, on the MCP server:

```sh
.venv/bin/research-http-token issue \
  --registry /path/to/private/tokens.json \
  --token-file /path/to/private/team-member-token \
  --audience https://mcp.example.org/mcp \
  --profile private_context --no-expiry
```

Replace the paths and audience with the server's actual private registry, a new
token-file path, and its exact HTTPS MCP URL. Keep the returned token ID for
revocation. Deliver the token through an approved secure channel; never put it in
a URL, repository, or log. A non-expiring token remains usable until revoked and
therefore increases the impact of a leak. Issue one per person, review access
regularly, and revoke it when no longer needed:

```sh
.venv/bin/research-http-token revoke \
  --registry /path/to/private/tokens.json --token-id TOKEN_ID
```

The server reads the registry on each authentication attempt. Keep the registry
private and ensure the running server can read it after updates. Token
administration uses an exclusive lock in the registry directory. Do not delete,
replace, or share that lock file between unrelated registries, and ensure all
administrators use these commands rather than editing the registry directly.
Issue, initialization and revocation must all use the same registry path and
filesystem; network filesystem locking must be verified before use.
Stop older application versions before administering a shared registry: they
do not use this lock and cannot read non-expiring token records.

## Linux service and reverse proxy: staging

The current-state MCP endpoint remains experimental and testing-only. The
examples below prepare a staging deployment; they are not production approval.
Do not expose private evidence until the deployment, recovery, authorization
and operating procedures have been validated and the experimental status has
been resolved.

[research-mcp.service](../deploy/research-mcp.service) and
[nginx-mcp.conf](../deploy/nginx-mcp.conf) are templates for one Linux host:
Nginx terminates HTTPS and forwards only MCP and its protected-resource
metadata to a loopback-only process. The web editor is not proxied. Replace
the example hostname, paths, account and TLS certificate with the actual
deployment values in both files. The exact public URL must match both
`--base-url` and each token's audience. Configure firewall and default Nginx
virtual hosts separately; the templates do not enforce a VPN or prevent
other configurations from exposing the editor.

Install the application in a dedicated virtual environment with its build
dependencies (`.[build]`): current-state imports require PyMuPDF. The runtime
container example uses `--store`, not `--current-state`, and its runtime
dependencies do not include PyMuPDF; do not use it as-is for this store.
Run a single MCP process: session state and rate limits are process-local.
Create a dedicated unprivileged service account and private credentials
directory, and issue at least one test credential as that account before
starting the service. The registry file is atomically replaced on changes:
the account must be able to read the replacement, not merely the original.

Provision the current-state directory and its sibling
`.paper-state.writer.lock` before starting the unit. The service needs read
access to the store and write access to that existing lock file; the template
allows writes only to the lock file under `ProtectSystem=strict`. An editor
and all readers must access the same store and the **same lock inode**, with
permissions allowing them to lock it. Do not delete or replace the lock while
any process is running. Stop all cooperating processes before moving the
store. Test the actual filesystem's locking semantics; independent copies or
mounts of the lock do not coordinate. Concurrent edits may temporarily cause
readiness or retrieval errors, and publishing or applying RAG changes makes
older pinned requests unavailable: clients must start a new search.

For staging, first create and verify a full backup including the project,
current-state store and PDFs, then restore to a separate private location using
the full [backup and recovery commands](independent-projects.md#manage-core-papers).
Stop writers as required by those commands. Confirm the restored store contains
the intended published text and active RAG settings; the normal project and
the current-state store do not synchronize. Git exports are not a full backup.
Use synthetic or explicitly authorized data for staging and verify the rights
of each recipient and any AI provider before retrieval.

Before any production decision:

1. Review the experimental-store limitations, complete a security review,
   document ownership and incident response, and verify service-account,
   filesystem, network and client compatibility requirements.
2. Check Nginx configuration with `nginx -t`, then test HTTPS certificate and
   hostname, exact routing, the backend's loopback-only bind, and that the
   editor and internal health endpoints are not exposed. The app expects the
   exact configured host header. The example uses buffered JSON responses;
   it does not proxy MCP GET requests.
3. Locally check `/readyz` with the public Host header. Through HTTPS, verify
   missing and invalid credentials are rejected, an authorized test client can
   initialize and retrieve known synthetic evidence, and revocation takes
   effect on its next request. Ensure logs contain neither tokens nor text.
4. Restart the service and reconnect the client; exercise publishing, stale
   pinned requests and concurrent access on a staging copy. Test the intended
   number of users and expected data size; local synthetic tests are not a
   production capacity guarantee.
5. Restore a fresh, complete backup on a separate host or path and repeat
   retrieval checks. Schedule encrypted private backups, restoration drills,
   monitoring for readiness failures and rejected requests, credential
   rotation and revocation, and operating-system and dependency updates.

The server does not provide an OAuth login or interactive token issuance.
Verify that each chosen client supports operator-issued bearer headers; do not
put bearer tokens in URLs or access logs. Network restrictions such as a VPN
are recommended in addition to HTTPS and authentication. Browser-based clients
may also need an explicitly authorized `--allow-origin`; test only origins
and AI providers approved to receive the evidence.
