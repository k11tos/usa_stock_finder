# Private KRW flow management

The Korean management screen uses the [operator flow register](krw_operator_flow_register.md) for preview, confirmation, audit, recovery and offline report regeneration. Register proofs reference the operator's private evidence. Use the same stable transaction ID for each event.

On the management page, choose the exact opening and closing observations, enter the actual KST time or date and review the signed KRW amount. Boundary timing requires independent confirmation of the order of valuation and cash movement. Record uncertain order as 미확인. A confirmed save can leave the report pending or failed. Refresh the list to see the current state, or choose 보고서 재생성 to recover an interrupted change and regenerate. A successfully generated report can still contain unavailable interval returns, benchmarks or excess returns. The management screen recognizes a scheduled report when root and latest match the captured policy, inputs and ledger revision. A report built from earlier evidence requires regeneration.

## Reconcile an interval

1. Open **확인이 필요한 구간**. Entries show incomplete attestations and trades whose evidence is pending or whose selected observations have changed. Correct or delete each unresolved trade after checking private evidence. The correction's audit entry retains the old values, and affected completeness evidence stays pending until review.
2. Open **구간 검토**. Check both current observation timestamps and run IDs against the evidence, then compare every registered trade with the source. Review each contribution and withdrawal even when their net amount is zero. For an empty interval, confirm zero external trades against the full interval evidence.
3. Enter an internal evidence reference and the correction reason, check the whole-interval review, and preview. Check the exact observation identities, reviewed event IDs, reference and reason again before approving. **구간 증빙 저장 완료** confirms the ledger write. The report status below it shows publication success, pending generation or failure. Use **보고서 재생성** to retry a failed report. Intraday and unknown timing still leave exact TWR unavailable.

Valid assumed-zero intervals need no routine review. If a previously reconciled attestation's selected run changes, the page shows the previous binding and requires review against the current pair. When an exact timestamp shifts, review uses the current consecutive pair for the same opening and closing KST dates. Existing overlapping records, superseded trade evidence, missing observations and unverified calendar coverage block confirmation until the underlying evidence is corrected. Each successful review preserves the previous attestation and observation binding in the private journal.

## Hosting and access

The recorded Pi setup serves the private port-8091 report as static files. Before any rollout, use the [inventory steps](krw_rollout_readiness.md#1-inventory-the-existing-service) to verify the actual server, document root, container paths and mounts. The management service publishes through the existing report disk contract and links to the configured existing report URL. Give management its own HTTPS origin on a private interface. Restrict network access to authorized operator devices and require the separate operator credential for all management reads and writes.

The [standalone Compose example](examples/krw-flow-management.compose.yaml) runs the reviewed stock image with the management module as its command, a read-only root filesystem, no network, a temporary cache directory and no inherited stock environment. Its HTTP socket lives in a dedicated directory that only the service owner can write. Give the TLS proxy group traversal on that directory and access to the mode-0660 socket. On Linux, a service-owned setgid directory with mode `2750` and the proxy group provides that inheritance. Create a service-owned password file with mode `0600` on a private filesystem. Generate its contents with `python -c 'import secrets; print(secrets.token_urlsafe(36))'`, redirecting directly into the private file under `umask 077`. Use username `operator` in the browser's HTTPS Basic Auth dialog. Rotate the password by replacing the file and restarting the service. Use a private browser session on shared machines and close it after operating the register.

At the reverse proxy, preserve the original Host, Origin, and Authorization headers. Use a TLS certificate trusted by the operator's browser. This example uses a reserved name and a documentation-only IP. Set the origin in Compose to the exact private HTTPS origin and substitute the approved private interface, names, certificate files and socket path.

On restart, the service reclaims its abandoned socket after checking for a listener. Keep the adjacent `flows.sock.lock` file in the socket directory across restarts so concurrent instances share the same lock inode.

```nginx
# In http context:
limit_req_zone $binary_remote_addr zone=krw_flows:1m rate=4r/s;
limit_conn_zone $binary_remote_addr zone=krw_flow_clients:1m;

server {
    listen 192.0.2.10:443 ssl;
    server_name flows.example.test;
    ssl_certificate /path/to/private-origin-fullchain.pem;
    ssl_certificate_key /path/to/private-origin-key.pem;
    client_max_body_size 48k;
    client_body_timeout 8s;
    client_header_timeout 8s;
    access_log off;
    error_log /var/log/nginx/krw-flow-errors.log crit;

    if ($http_host != flows.example.test) { return 403; }

    location / {
        limit_req zone=krw_flows burst=24 nodelay;
        limit_req_status 429;
        limit_conn krw_flow_clients 8;
        limit_conn_status 429;
        proxy_set_header Host $http_host;
        proxy_set_header Origin $http_origin;
        proxy_set_header Authorization $http_authorization;
        proxy_set_header Connection close;
        proxy_pass http://unix:/private/krw-flow-socket/flows.sock:;
        proxy_cache off;
        proxy_request_buffering on;
        proxy_next_upstream off;
        proxy_read_timeout 120s;
    }
}
```

The service checks the expected host, exact HTTPS Origin and a CSRF token. A second form approves the validated change and its version-bound plan. The token key lives in memory, so an outstanding form must be opened again after a restart. Each save uses a stable request ID and can be safely replayed after a lost response while the form is still valid. If a proxy times out, refresh the list before initiating another action. Keep proxy logs private.

## Evidence mounts and publication prerequisites

- Use dedicated bind directories for snapshot and calendar inputs. Mount them read-only to the service and keep unrelated account files out of these mounts. Bind directories expose current inodes across atomic file replacements. Precreate the private, empty calendar sidecar through an existing reviewed writer and preserve its inode. The management process takes a read-only shared lock on the same inode that calendar writers lock exclusively.
- Mount a dedicated writable directory for the canonical ledger, its sidecar and journal. The service and scheduled publisher must see the same underlying ledger and lock inodes. Use compatible ownership for their actual numeric UIDs. The service needs ownership of the private journal and sufficient rights for CSV replacement. If an existing operator journal is present, use the exact same resolved input/output paths *inside the operator environment* and the same cutover policy recorded there. The example container paths can be changed to fit that binding. Initialize a missing ledger from the reviewed Step 2 CLI in the same operator path namespace beforehand. For an existing ledger, use the CLI to list the ledger and establish its sidecar before serving GET requests.
- Mount only the report publication directory, with write access for the service. Both publishers must share its `scheduled-report.lock` inode. Verify ownership, reader permissions, available space, and atomic directory exchange and fsync support using the synthetic mount layout. Ensure the static reader follows the `latest` path from its parent and serves the existing report only to its intended private audience. Exclude dot directories, temporary paths, locks, credentials, raw inputs, audit files and staging from static routes.
- If the actual Pi layout co-locates unrelated files in live or report directories, review a narrow mount layout during rollout planning before enabling the service. A copied CSV or a file-level bind of a replaceable ledger would stop the service and scheduled publisher from sharing the live revision. Keep the actual stock container invocation and schedule in place during this stage.

## Local verification

Use the synthetic exercise in the register docs to generate observations, calendar and ledger in a temporary tree. Run the standalone example with that tree and a private local TLS proxy. At a 390 px viewport, check the list, review detail, preview and confirmation without horizontal overflow. Exercise both reviewed zero and offsetting trades. Check unauthorized reads and writes, a failed generation and retry, and the report link. Verify that the service cannot write to the observation and calendar mounts and cannot reach the network. Verify that both report entry points show the same operator report identity, and that a concurrent scheduled report uses the same publication lock.

On a test host with Chromium or Chrome and Node.js Playwright, run `python -m pytest -q tests/test_krw_flow_web.py -k 390px` to repeat the layout regression. It measures the served reconciliation pages at a 390 px mobile viewport using synthetic evidence.

For an approved future installation, verify the actual private interface, image digest, permissions, mounted paths, report contract and cutover before opening access. Stopping the standalone service and removing its proxy route withdraws management access. Keep the ledger and audit journal together and use the register's compensating-change or recovery procedure for any already recorded change.
