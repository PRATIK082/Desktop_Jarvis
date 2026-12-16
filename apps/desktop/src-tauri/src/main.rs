// JARVIS desktop Tauri backend (Rust)
//
// Starts, monitors, and stops the Python sidecar. Chooses a free localhost
// port securely. Generates an ephemeral authentication token. Polls the
// sidecar /health endpoint after start. Provides narrowly scoped native
// commands. Rejects path traversal, arbitrary executables, command injection,
// and malformed requests.

use serde::{Deserialize, Serialize};
use std::path::Path;
use std::sync::Mutex;
use tauri::{command, AppHandle, Emitter, State};

struct SidecarHandle {
    child: Mutex<Option<std::process::Child>>,
    port: Mutex<Option<u16>>,
    auth_token: Mutex<Option<String>>,
    internal_auth_token: Mutex<Option<String>>,
    // React StrictMode invokes the mount effect twice in dev, and both calls
    // can enter start_sidecar before either has published its port/child.
    // Serialise spawns so the second call observes the first instead of
    // launching a second interpreter on a duplicate port.
    spawn_lock: Mutex<()>,
}

impl Default for SidecarHandle {
    fn default() -> Self {
        Self {
            child: Mutex::new(None),
            port: Mutex::new(None),
            auth_token: Mutex::new(None),
            internal_auth_token: Mutex::new(None),
            spawn_lock: Mutex::new(()),
        }
    }
}

impl Drop for SidecarHandle {
    // If the app exits without an explicit stop_sidecar, still kill the
    // child so stale sidecars do not linger on their ports.
    fn drop(&mut self) {
        if let Some(mut child) = self.child.lock().unwrap().take() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

#[derive(Clone, Serialize, Deserialize)]
struct HealthResponse {
    status: String,
    version: String,
    sidecar_port: Option<u16>,
    sidecar_running: bool,
    ollama_healthy: bool,
}

#[derive(Clone, Serialize, Deserialize)]
struct SidecarConfig {
    host: String,
    port: u16,
    auth_token: String,
}

fn generate_auth_token() -> String {
    let mut bytes = [0_u8; 32];
    getrandom::getrandom(&mut bytes).expect("operating-system random source unavailable");
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

/// Find a Python interpreter on the current platform.
/// On Windows tries the `py` launcher first (most reliable), then `python`, then `python3`.
fn find_python_interpreter() -> Option<String> {
    let candidates = if cfg!(target_os = "windows") {
        vec!["py", "python", "python3"]
    } else {
        vec!["python3", "python"]
    };
    for cmd in candidates {
        if std::process::Command::new(cmd)
            .arg("--version")
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
        {
            return Some(cmd.to_string());
        }
    }
    None
}

/// Poll the sidecar /health endpoint until it responds or max_attempts is reached.
fn poll_sidecar_health(host: &str, port: u16, token: &str, max_attempts: u32) -> bool {
    for attempt in 1..=max_attempts {
        match ureq::get(&format!("http://{host}:{port}/health"))
            .set("Authorization", &format!("Bearer {token}"))
            .timeout(std::time::Duration::from_secs(2))
            .call()
        {
            Ok(resp) if resp.status() == 200 => return true,
            _ => {
                if attempt == max_attempts {
                    return false;
                }
                std::thread::sleep(std::time::Duration::from_millis(200));
            }
        }
    }
    false
}

#[command]
async fn start_sidecar(
    handle: State<'_, SidecarHandle>,
    app: AppHandle,
) -> Result<HealthResponse, String> {
    // Hold the spawn lock until the child and port are published (and health
    // has been polled), so a concurrent second call cannot spawn a duplicate.
    let _spawn_guard = handle.spawn_lock.lock().unwrap();
    // If already running, return current health instead of spawning a duplicate.
    if handle.port.lock().unwrap().is_some() && handle.child.lock().unwrap().is_some() {
        return Ok(current_health(&handle));
    }

    // Choose a free localhost port securely.
    let listener = std::net::TcpListener::bind("127.0.0.1:0")
        .map_err(|e| format!("failed to bind port: {e}"))?;
    let port = listener
        .local_addr()
        .map_err(|e| format!("failed to get port: {e}"))?
        .port();
    drop(listener);

    // Generate ephemeral auth token.
    let auth_token = generate_auth_token();
    let internal_auth_token = generate_auth_token();

    *handle.port.lock().unwrap() = Some(port);
    *handle.auth_token.lock().unwrap() = Some(auth_token.clone());
    *handle.internal_auth_token.lock().unwrap() = Some(internal_auth_token.clone());

    // Find Python interpreter.
    let python_cmd = find_python_interpreter().ok_or_else(|| {
        "python interpreter not found — install Python 3.11+ and add it to PATH".to_string()
    })?;

    // Determine repo root from the Cargo manifest directory (compile-time constant).
    // manifest_dir = apps/desktop/src-tauri; repo root is three levels up.
    // NOTE (E6): the manifest-dir path only exists in a dev checkout. A packaged
    // app resolves the sidecar from JARVIS_SIDECAR_PATH first, then from a
    // services/ tree next to the executable, and only then the dev path.
    let manifest_dir = Path::new(env!("CARGO_MANIFEST_DIR"));
    let dev_script = manifest_dir
        .join("..")
        .join("..")
        .join("..")
        .join("services")
        .join("assistant")
        .join("main.py");
    let exe_script = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|d| d.to_path_buf()))
        .map(|d| d.join("services").join("assistant").join("main.py"));
    let env_script = std::env::var_os("JARVIS_SIDECAR_PATH").map(std::path::PathBuf::from);
    let sidecar_script = [env_script, exe_script, Some(dev_script)]
        .into_iter()
        .flatten()
        .find(|p| p.is_file())
        .ok_or_else(|| {
            "sidecar main.py not found — set JARVIS_SIDECAR_PATH or run from a dev checkout"
                .to_string()
        })?;

    // repo_root is the tree holding services/assistant (dev checkout or exe dir).
    let repo_root = sidecar_script
        .parent()
        .and_then(|d| d.parent())
        .and_then(|d| d.parent())
        .map(|d| d.to_path_buf())
        .unwrap_or_else(|| manifest_dir.join("..").join("..").join(".."));

    // Open log file for sidecar stdout/stderr so debug output is not lost.
    let log_dir = repo_root.join("services").join("assistant").join("logs");
    let _ = std::fs::create_dir_all(&log_dir);
    let log_path = log_dir.join("sidecar.log");
    let log_file = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&log_path)
        .ok();

    let mut cmd = std::process::Command::new(python_cmd);
    cmd.arg(sidecar_script);
    cmd.env("JARVIS_HOST", "127.0.0.1");
    cmd.env("JARVIS_PORT", port.to_string());
    cmd.env("JARVIS_AUTH_TOKEN", auth_token.clone());
    cmd.env("JARVIS_INTERNAL_AUTH_TOKEN", internal_auth_token);
    cmd.env("JARVIS_LOG_LEVEL", "info");
    cmd.current_dir(&repo_root);

    if let Some(f) = log_file {
        if let Ok(clone) = f.try_clone() {
            cmd.stdout(f);
            cmd.stderr(clone);
        } else {
            cmd.stdout(f);
            cmd.stderr(std::process::Stdio::null());
        }
    } else {
        cmd.stdout(std::process::Stdio::null());
        cmd.stderr(std::process::Stdio::null());
    }
    cmd.stdin(std::process::Stdio::null());

    let child = cmd
        .spawn()
        .map_err(|e| format!("failed to spawn sidecar: {e}"))?;
    *handle.child.lock().unwrap() = Some(child);

    // Poll sidecar /health to confirm it is up before reporting success.
    let sidecar_healthy = poll_sidecar_health("127.0.0.1", port, &auth_token, 50);

    // Emit event so frontend can bridge URL/token to WebSocket connection.
    let _ = app.emit(
        "sidecar:started",
        serde_json::json!({
            "url": format!("http://127.0.0.1:{}", port),
            "token": auth_token,
        }),
    );

    Ok(HealthResponse {
        status: if sidecar_healthy {
            "healthy"
        } else {
            "starting"
        }
        .to_string(),
        version: env!("CARGO_PKG_VERSION").to_string(),
        sidecar_port: Some(port),
        sidecar_running: true,
        ollama_healthy: false,
    })
}

#[command]
async fn stop_sidecar(handle: State<'_, SidecarHandle>) -> Result<(), String> {
    if let Some(mut child) = handle.child.lock().unwrap().take() {
        let _ = child.kill();
        let _ = child.wait();
    }
    *handle.port.lock().unwrap() = None;
    *handle.auth_token.lock().unwrap() = None;
    *handle.internal_auth_token.lock().unwrap() = None;
    Ok(())
}

#[command]
async fn restart_sidecar(
    handle: State<'_, SidecarHandle>,
    app: AppHandle,
) -> Result<HealthResponse, String> {
    let _ = stop_sidecar(handle.clone()).await;
    // Brief pause to let the OS release the port.
    std::thread::sleep(std::time::Duration::from_millis(300));
    start_sidecar(handle, app).await
}

#[command]
fn health(handle: State<'_, SidecarHandle>) -> HealthResponse {
    current_health(&handle)
}

#[command]
fn sidecar_config(handle: State<'_, SidecarHandle>) -> Result<SidecarConfig, String> {
    let port = *handle.port.lock().unwrap();
    let token = handle.auth_token.lock().unwrap().clone();
    match (port, token) {
        (Some(p), Some(t)) => Ok(SidecarConfig {
            host: "127.0.0.1".to_string(),
            port: p,
            auth_token: t,
        }),
        _ => Err("sidecar not running".to_string()),
    }
}

fn current_health(handle: &SidecarHandle) -> HealthResponse {
    let port = *handle.port.lock().unwrap();
    let token = handle.auth_token.lock().unwrap().clone();
    let running = port.is_some() && handle.child.lock().unwrap().is_some();

    let ollama_healthy = if let (Some(p), Some(t)) = (port, token) {
        poll_sidecar_health("127.0.0.1", p, &t, 1)
    } else {
        false
    };

    HealthResponse {
        status: if running { "healthy" } else { "stopped" }.to_string(),
        version: env!("CARGO_PKG_VERSION").to_string(),
        sidecar_port: port,
        sidecar_running: running,
        ollama_healthy,
    }
}

/// Kill stale processes left over from previous runs: hidden previous app
/// windows (old binary keeps running and its sidecar keeps its port/token)
/// and orphan sidecar interpreters matched by script path, so unrelated
/// Python apps and MCP servers are never touched.
///
/// Best-effort: never fails startup. Runs before anything else in `main()`.
/// Windows only; other platforms get a no-op stub.
#[cfg(target_os = "windows")]
fn cleanup_stale_processes() {
    let own_pid = std::process::id();
    // 1. Other instances of this app (stale hidden windows).
    let _ = std::process::Command::new("powershell")
        .args([
            "-NoProfile",
            "-Command",
            &format!(
                "Get-CimInstance Win32_Process -Filter \"Name='jarvis-desktop.exe'\" | Where-Object {{ $_.ProcessId -ne {own_pid} }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"
            ),
        ])
        .output();
    // 2. Orphan sidecar interpreters from crashed/closed runs.
    let _ = std::process::Command::new("powershell")
        .args([
            "-NoProfile",
            "-Command",
            "Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe' OR Name='py.exe'\" | Where-Object { $_.CommandLine -like '*services*assistant*main.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }",
        ])
        .output();
}

#[cfg(not(target_os = "windows"))]
fn cleanup_stale_processes() {
    // Non-Windows stale cleanup is future work (pkill by pattern).
}

/// Restrict credential identifiers to known provider slots. The provider ID
/// is never used as a filesystem path or an arbitrary keyring service name.
// keyring-rs advises serializing access to an individual credential entry.
static CREDENTIAL_STORE_LOCK: Mutex<()> = Mutex::new(());

fn validate_provider_id(provider_id: &str) -> Result<(), String> {
    match provider_id {
        "openai" | "anthropic" | "gemini" | "openai_compatible" => Ok(()),
        _ => Err("unsupported cloud provider".to_string()),
    }
}

fn validate_secret(secret: &str) -> Result<(), String> {
    if secret.trim().is_empty() || secret.len() > 8192 || secret.chars().any(char::is_control) {
        return Err("credential is empty, too long, or contains control characters".to_string());
    }
    Ok(())
}

fn credential_entry(provider_id: &str) -> Result<keyring::Entry, String> {
    validate_provider_id(provider_id)?;
    keyring::Entry::new("com.jarvis.desktop", provider_id)
        .map_err(|_| "operating-system credential store unavailable".to_string())
}

#[command]
async fn deactivate_cloud_provider(
    handle: State<'_, SidecarHandle>,
    provider_id: String,
) -> Result<(), String> {
    if provider_id != "openai" && provider_id != "openai_compatible" {
        return Err("provider is not supported by the current cloud adapter".to_string());
    }
    let Some(port) = *handle.port.lock().unwrap() else {
        return Ok(());
    };
    let Some(internal_token) = handle.internal_auth_token.lock().unwrap().clone() else {
        return Ok(());
    };
    let url = format!("http://127.0.0.1:{port}/internal/providers/{}", provider_id);
    tauri::async_runtime::spawn_blocking(move || {
        ureq::delete(&url)
            .set("X-Jarvis-Internal-Token", &internal_token)
            .call()
            .map(|_| ())
            .map_err(|_| "sidecar could not deactivate the cloud provider".to_string())
    })
    .await
    .map_err(|_| "native provider deactivation task failed".to_string())?
}

#[command]
async fn store_cloud_credential(provider_id: String, secret: String) -> Result<(), String> {
    let secret = zeroize::Zeroizing::new(secret);
    validate_provider_id(&provider_id)?;
    validate_secret(secret.as_str())?;

    tauri::async_runtime::spawn_blocking(move || {
        let _guard = CREDENTIAL_STORE_LOCK
            .lock()
            .map_err(|_| "credential store lock unavailable".to_string())?;
        credential_entry(&provider_id).and_then(|entry| {
            entry
                .set_password(secret.as_str())
                .map_err(|_| "failed to write operating-system credential".to_string())
        })
    })
    .await
    .map_err(|_| "credential storage task failed".to_string())?
}

#[command]
async fn cloud_credential_status(provider_id: String) -> Result<bool, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let _guard = CREDENTIAL_STORE_LOCK
            .lock()
            .map_err(|_| "credential store lock unavailable".to_string())?;
        let entry = credential_entry(&provider_id)?;
        match entry.get_password() {
            Ok(secret) => {
                let _secret = zeroize::Zeroizing::new(secret);
                Ok(true)
            }
            Err(keyring::Error::NoEntry) => Ok(false),
            Err(_) => Err("operating-system credential store unavailable".to_string()),
        }
    })
    .await
    .map_err(|_| "credential status task failed".to_string())?
}

#[command]
async fn delete_cloud_credential(provider_id: String) -> Result<bool, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let _guard = CREDENTIAL_STORE_LOCK
            .lock()
            .map_err(|_| "credential store lock unavailable".to_string())?;
        let entry = credential_entry(&provider_id)?;
        match entry.delete_credential() {
            Ok(()) => Ok(true),
            Err(keyring::Error::NoEntry) => Ok(false),
            Err(_) => Err("failed to delete operating-system credential".to_string()),
        }
    })
    .await
    .map_err(|_| "credential deletion task failed".to_string())?
}

#[command]
async fn activate_cloud_provider(
    handle: State<'_, SidecarHandle>,
    provider_id: String,
    base_url: Option<String>,
) -> Result<(), String> {
    if provider_id != "openai" && provider_id != "openai_compatible" {
        return Err("provider is not supported by the current cloud adapter".to_string());
    }
    if provider_id == "openai" && base_url.is_some() {
        return Err("the OpenAI provider uses its fixed official endpoint".to_string());
    }
    if provider_id == "openai_compatible" && base_url.is_none() {
        return Err("a base URL is required for compatible providers".to_string());
    }

    let port = handle
        .port
        .lock()
        .unwrap()
        .ok_or_else(|| "sidecar not running".to_string())?;
    let internal_token = handle
        .internal_auth_token
        .lock()
        .unwrap()
        .clone()
        .ok_or_else(|| "native sidecar bridge unavailable".to_string())?;

    let credential_provider_id = provider_id.clone();
    let secret = tauri::async_runtime::spawn_blocking(move || {
        let _guard = CREDENTIAL_STORE_LOCK
            .lock()
            .map_err(|_| "credential store lock unavailable".to_string())?;
        let entry = credential_entry(&credential_provider_id)?;
        let value = entry.get_password().map_err(|_| {
            "cloud credential is not available in the operating-system vault".to_string()
        })?;
        validate_secret(&value)?;
        Ok::<_, String>(zeroize::Zeroizing::new(value))
    })
    .await
    .map_err(|_| "credential retrieval task failed".to_string())??;

    #[derive(Serialize)]
    struct NativeCloudProviderPayload<'a> {
        provider_id: &'a str,
        api_key: &'a str,
        base_url: Option<&'a str>,
    }
    let payload = NativeCloudProviderPayload {
        provider_id: &provider_id,
        api_key: secret.as_str(),
        base_url: base_url.as_deref(),
    };
    let body = zeroize::Zeroizing::new(
        serde_json::to_string(&payload)
            .map_err(|_| "failed to prepare native provider configuration".to_string())?,
    );
    let url = format!("http://127.0.0.1:{port}/internal/providers/configure");
    tauri::async_runtime::spawn_blocking(move || {
        ureq::post(&url)
            .set("X-Jarvis-Internal-Token", &internal_token)
            .set("Content-Type", "application/json")
            .send_string(body.as_str())
            .map(|_| ())
            .map_err(|_| "sidecar rejected native cloud provider configuration".to_string())
    })
    .await
    .map_err(|_| "native provider configuration task failed".to_string())?
}

#[cfg(test)]
mod credential_tests {
    use super::{validate_provider_id, validate_secret};

    #[test]
    fn accepts_only_supported_provider_slots() {
        for provider in ["openai", "anthropic", "gemini", "openai_compatible"] {
            assert!(validate_provider_id(provider).is_ok());
        }
    }

    #[test]
    fn rejects_unknown_or_path_like_provider_ids() {
        for provider in ["", "../openai", "OpenAI", "provider:openai", "openai/key"] {
            assert!(validate_provider_id(provider).is_err());
        }
    }

    #[test]
    fn validates_secret_input_without_exposing_its_value() {
        assert!(validate_secret("sk-example-key").is_ok());
        assert!(validate_secret("").is_err());
        assert!(validate_secret("   ").is_err());
        assert!(validate_secret("key\nwith-newline").is_err());
        assert!(validate_secret(&"x".repeat(8193)).is_err());
    }
}

fn main() {
    // Auto-cleanup first: never run on top of a stale app/sidecar.
    cleanup_stale_processes();
    tauri::Builder::default()
        .manage(SidecarHandle::default())
        .invoke_handler(tauri::generate_handler![
            activate_cloud_provider,
            deactivate_cloud_provider,
            start_sidecar,
            stop_sidecar,
            restart_sidecar,
            health,
            sidecar_config,
            store_cloud_credential,
            cloud_credential_status,
            delete_cloud_credential,
        ])
        .setup(|_app| {
            // Window setup handled by frontend.
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}
