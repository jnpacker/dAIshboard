# Dashboard Transport and TLS Specification

## Purpose and ownership

The dashboard serves its page and APIs over a single HTTPS listener. This
specification owns listener defaults, certificate provisioning, TLS startup
failures, and transport-sensitive session cookies. User setup guidance lives in
the [README HTTPS section](../../README.md#https-and-network-access).

## Sources and entry points

- `server.py`: `DASH_HOST`, `DASH_PORT`, `load_tls_context()`,
  `_tls_subject_alt_names()`, `_generate_self_signed_tls_pair()`, `make_server()`,
  `main()`, and the handler's `_session_cookie()` / `_cleared_cookie()`.
- `systemd/llamacpp-dashboard.service.in`: optional `EnvironmentFile` for
  custom TLS settings.
- `tests/test_dashboard.py`: `TestHttps`.
- `scripts/smoke_test.py`: launches and probes the generated-certificate HTTPS
  default.

## Configuration

| Variable | Default | Contract |
|---|---|---|
| `DASH_HOST` | `0.0.0.0` | Listener bind address. Set to `127.0.0.1` or another address to restrict reachability. |
| `DASH_PORT` | `7860` | Port shared by all dashboard routes. |
| `DASH_TLS_CERT` | unset | Optional operator-provided certificate. Must be set with `DASH_TLS_KEY`. |
| `DASH_TLS_KEY` | unset | Optional operator-provided private key. |
| `DASH_TLS_DIR` | `~/.local/state/llamacpp-dashboard/certs` | Directory for the generated pair when no custom pair is configured. |
| `DASH_TLS_HOSTNAMES` | machine hostname | Additional comma-separated DNS SANs for a generated certificate. |
| `DASH_TLS_IPS` | detected primary local route address | Additional comma-separated IP SANs for a generated certificate. |

Custom certificate paths take precedence over generated-certificate settings.
`DASH_TLS_HOSTNAMES` and `DASH_TLS_IPS` only affect newly generated
certificates; remove both generated PEM files and restart to rotate the pair
after changing SAN settings.

## Runtime flow

1. `main()` calls `load_tls_context()` before initializing the dashboard
   service. The server always requires a valid TLS context.
2. When both custom certificate paths are present, the context loads that pair.
   Supplying only one path, missing files, or an invalid pair raises
   `TlsConfigError`.
3. When neither path is configured, the server creates or reuses
   `dashboard-cert.pem` and `dashboard-key.pem` under `DASH_TLS_DIR`. OpenSSL
   1.1.1 or newer generates an RSA-2048 self-signed certificate with a 10-year
   lifetime. Its SANs include localhost, the machine hostname, the primary
   local route address when detectable, loopback addresses, and configured
   aliases. Reusing an existing generated pair does not require OpenSSL.
4. Generation uses an exclusive file lock and temporary files. The generated
   directory is mode `0700`, the private key and lock file are `0600`, and the
   certificate is `0644`. An incomplete pair or any TLS setup failure aborts
   startup; the server never falls back to HTTP.
5. `make_server()` wraps the listening socket in TLS before serving any route.
   The listener uses `DASH_HOST` and `DASH_PORT`; HTTP is neither served in
   parallel nor redirected.
6. The handler marks session and cleared-session cookies `Secure` when the
   accepted connection is a TLS socket. HTTP-only and `SameSite=Strict`
   attributes remain in force.

## Security and failure handling

- The generated certificate is self-signed and is not trusted automatically.
  Client devices must trust the certificate and use a hostname/IP present in
  its SANs. Never transfer the private key to clients.
- Binding to `0.0.0.0` makes the listener reachable through every configured
  network interface, subject to routing and firewall rules. Operators should
  restrict network access to trusted devices. The dashboard password remains
  required; TLS does not replace authentication.
- First-time certificate generation requires the system `openssl` executable
  (version 1.1.1 or newer). If it is unavailable, startup fails with
  instructions to install OpenSSL or configure a certificate/key pair.
- The Secure cookie decision is based on the direct socket being TLS-wrapped.
  TLS termination by an external reverse proxy is not inferred from forwarded
  headers.

## Invariants and acceptance checks

- Every route served by `main()` uses TLS, including public sign-in routes.
- Invalid or incomplete TLS configuration fails closed.
- Generated private-key material stays outside the repository and is readable
  only by the service user.
- TLS sign-in sets a `Secure` session cookie; TLS sign-out clears it with the
  `Secure` attribute.
- Tests cover certificate generation and reuse, SAN configuration validation,
  supplied certificates, failure paths, TLS requests, cookie attributes, and
  all-interface listener binding. The smoke test exercises the HTTPS default.
