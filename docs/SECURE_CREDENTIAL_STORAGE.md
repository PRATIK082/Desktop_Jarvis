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

No command returns a stored secret to the frontend. Provider IDs are allowlisted
before they are used to construct a keyring entry. Secrets are rejected if empty,
over 8 KiB, or contain control characters. The Rust command wraps the input in a
zeroizing buffer before validation, so rejected inputs are cleared as well. Keyring
operations are serialized to avoid concurrent access to the same credential entry.

## User-interface behavior

Settings accepts a key in a password input, sends it directly to a Tauri native
command, clears the input after every save attempt, and shows presence-only
status. Remove is explicit. No key is written to localStorage or application
settings. Saving a key does not enable cloud routing; local-only remains the
default and cloud routing still needs its independent policy/consent gates.

## Security boundaries and remaining work

- This vault is a storage layer, not a provider adapter.
- The Python sidecar does not yet retrieve credentials from the OS vault.
- No cloud inference request is sent by this change.
- The next integration must keep retrieval inside the trusted native/backend
  boundary; never return a key to React, Zustand, browser storage, or logs.
- Per-provider model selection, request-level consent, data classification,
  redaction, spend limits, revocation and audit metadata remain separate policy
  requirements.
- Linux availability depends on a configured Secret Service. No insecure
  fallback is permitted.

## Validation

The Rust unit tests cover provider-ID allowlisting and rejection of path-like
identifiers. Full CI must also validate the frontend type/lint/tests, Python
lint/type/tests, and Rust compilation on the GitHub Actions matrix.
