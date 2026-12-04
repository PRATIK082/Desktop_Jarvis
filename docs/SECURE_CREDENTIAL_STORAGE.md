# JARVIS secure cloud credential storage

## Purpose

Cloud API credentials must not be stored in JARVIS JSON settings, .env files,
browser storage, logs, telemetry, or conversation history. This implementation
uses the operating-system credential manager through the Rust desktop host.

## Storage design

| Platform | Credential store |
|---|---|
| Windows | Windows Credential Manager |
| macOS | macOS Keychain |
| Linux | Secret Service (for example GNOME Keyring or KWallet via Secret Service) |

The keyring service identifier is com.jarvis.desktop. Provider IDs are
allowlisted: openai, anthropic, gemini, and openai_compatible.

Linux builds require D-Bus development libraries. At runtime, a Secret Service
provider must be available in the user's desktop session. JARVIS deliberately
does not fall back to plaintext files if the credential store is unavailable.

## Native commands

- store_cloud_credential(providerId, secret): validates and stores a secret.
- cloud_credential_status(providerId): returns only whether a credential exists.
- delete_cloud_credential(providerId): removes a credential and returns whether
  an entry was deleted.
- activate_cloud_provider(providerId, baseUrl): retrieves the saved credential
  inside the native host and sends it to the sidecar over authenticated loopback.
- deactivate_cloud_provider(providerId): removes the in-memory provider instance
  from the sidecar. Removal is safe to call when the sidecar is stopped.

No command returns a stored secret to the frontend. Provider IDs are allowlisted
before they are used to construct a keyring entry. Secrets are rejected if empty,
over 8 KiB, or contain control characters. The Rust command wraps the input in a
zeroizing buffer before validation, so rejected inputs are cleared as well. Keyring
operations are serialized to avoid concurrent access to the same credential entry.

## Native-to-sidecar handoff

The Tauri host creates two independent 256-bit random tokens at sidecar startup:
the existing UI token and a native-only bridge token. Only the UI token is
emitted to the frontend. The bridge token is passed to the sidecar through its
process environment and is never returned to the webview.

When the user selects Connect, the native command reads the credential from the
OS vault, wraps temporary Rust-owned buffers with zeroization, and sends the
configuration to a loopback-only sidecar endpoint with the native-only token.
The Python sidecar compares that token in constant time and stores the provider
instance in an in-memory manager. The API response contains only provider ID
and configured status. The API key is never returned to React or included in
the native command result.

The sidecar clears provider references and closes clients when a provider is
removed or the sidecar shuts down. The adapter also clears its authorization
header and in-memory key reference during close.

## User-interface behavior

Settings supports Connect and Remove for OpenAI and OpenAI-compatible providers.
The compatible provider accepts a base URL; remote URLs must use HTTPS. HTTP is
accepted only for loopback development endpoints. Anthropic and Gemini credential
slots remain vault-only until their provider adapters are implemented.

Saving a key does not enable cloud routing. Local-only remains the default.
Provider activation makes the adapter available in the sidecar but does not
automatically send prompts to it.

## Security boundaries and remaining work

- Cloud inference is not yet wired into the chat orchestrator or ModelRouter.
- Per-request consent, data classification, redaction, spend limits, provider
  model selection, audit metadata and safe fallback behavior remain required
  before a cloud provider can process user prompts.
- The loopback bridge protects against accidental frontend access; it is not a
  defense against a fully compromised local user account or malicious process
  running with the same OS privileges.
- Linux availability depends on a configured Secret Service. No insecure
  fallback is permitted.

## Validation

The Rust unit tests cover provider-ID allowlisting and rejection of path-like
identifiers. Full CI must also validate the frontend type/lint/tests, Python
lint/type/tests, and Rust compilation on the GitHub Actions matrix.
