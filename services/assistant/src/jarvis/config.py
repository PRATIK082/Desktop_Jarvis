"""JARVIS sidecar configuration (Pydantic v2).

All settings are loaded from environment variables with sane defaults.
The sidecar binds to 127.0.0.1 only and requires a per-launch ephemeral
auth token passed by the Tauri host.
"""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        env_prefix="JARVIS_",
    )

    # Sidecar network (loopback only, ephemeral port chosen by Tauri host)
    host: str = Field("127.0.0.1", description="Bind address (loopback only)")
    port: int = Field(0, description="0 = ephemeral free port chosen by Tauri")
    auth_token: str = Field("", description="Per-launch UI auth token (set by Tauri host)")
    internal_auth_token: str = Field(
        "", description="Native-only sidecar bridge token (never sent to UI)"
    )

    # Ollama
    ollama_base_url: str = Field("http://127.0.0.1:11434", description="Ollama base URL")
    ollama_chat_model: str = Field(
        "qwen2.5:3b",
        description=(
            "Chat model used when the user has not selected one. A small text "
            "model answers far faster and more coherently than an audio model. "
            "Override with JARVIS_OLLAMA_CHAT_MODEL or the Models screen; an "
            "explicit empty value auto-picks the first installed chat model."
        ),
    )
    ollama_embedding_model: str = Field("", description="User-selected embedding model")
    ollama_timeout_s: float = Field(120.0, description="Ollama request timeout (seconds)")

    # Audio / VAD
    vad_aggressiveness: int = Field(2, description="VAD aggressiveness (0-3)")
    silence_timeout_ms: int = Field(800, description="Automatic silence detection timeout (ms)")
    interruption_enabled: bool = Field(
        True, description="Stop TTS playback when user starts speaking"
    )

    # Wake word (optional)
    wake_word_enabled: bool = Field(False, description="Enable optional local wake-word detection")
    wake_word_sensitivity: float = Field(0.5, description="Wake-word sensitivity (0.0-1.0)")

    # Privacy
    telemetry_enabled: bool = Field(False, description="Telemetry disabled by default")
    retain_raw_audio: bool = Field(False, description="Raw audio not retained by default")

    # Audio devices
    audio_input_device: str | None = Field(
        None, description="Selected microphone device id (None = system default)"
    )
    audio_output_device: str | None = Field(
        None, description="Selected speaker device id (None = system default)"
    )
    audio_sample_rate: int = Field(16000, description="Audio sample rate (Hz)")
    audio_chunk_size: int = Field(1024, description="Audio chunk size (samples)")
    audio_buffer_max_chunks: int = Field(
        100, description="Bounded audio buffer max chunks (backpressure)"
    )

    # STT / TTS provider selection (E2: real local providers are the default;
    # both degrade gracefully when their package/model is not installed)
    stt_provider: str = Field(
        "auto",
        description=(
            "STT provider: auto (OpenWhispr bridge, then Ollama audio model, then "
            "faster-whisper), openwhispr, ollama_audio, faster_whisper or mock"
        ),
    )
    ollama_audio_model: str = Field(
        "lfm3-audio:latest",
        description="Ollama audio model used when stt_provider is ollama_audio/auto",
    )
    ollama_audio_timeout_s: float = Field(
        60.0, description="Timeout for one Ollama audio transcription request"
    )
    openwhispr_stt_model: str = Field(
        "",
        description=(
            "OpenWhispr transcription model id. Empty = use a model the desktop "
            "app has downloaded, preferring openwhispr-ribbon-1"
        ),
    )
    openwhispr_stt_timeout_s: float = Field(
        60.0, description="Timeout for one OpenWhispr bridge transcription request"
    )
    openwhispr_bridge_path: str = Field(
        "~/.openwhispr/cli-bridge.json",
        description="Credentials file for the OpenWhispr desktop app's loopback bridge",
    )
    stt_model: str = Field(
        "small.en", description="faster-whisper model size (tiny/base/small/medium)"
    )
    stt_language: str = Field("en", description="STT recognition language code")
    tts_provider: str = Field("piper", description="TTS provider: piper or mock")
    tts_voice: str | None = Field(None, description="Piper voice model path (None = default voice)")

    # Engine selection (clean-room engine abstraction)
    engine: str = Field("local", description="Active engine: local or cloud")
    llm_routing_mode: str = Field(
        "local_only",
        description="Model routing policy: local_only, ask_before_cloud, cloud_allowed",
    )
    cloud_providers_enabled: bool = Field(
        False, description="Allow configured cloud provider adapters"
    )

    # VAD
    vad_enabled: bool = Field(True, description="Enable voice activity detection")
    vad_threshold: float = Field(0.02, description="VAD energy threshold (0.0-1.0)")

    # Conversation history (one JSONL file of completed turns per session)
    conversations_dir: str = Field(
        "~/.jarvis/conversations",
        description="Directory for per-conversation JSONL turn history",
    )

    # Memory / RAG
    memory_db_path: str = Field(
        ".jarvis/jarvis_memory.db", description="Path to SQLite memory database"
    )
    memory_max_conversations: int = Field(
        1000, description="Maximum stored conversations"
    )
    memory_max_messages_per_conversation: int = Field(
        50, description="Maximum recent messages kept in context"
    )
    memory_chunk_size: int = Field(
        500, description="Document chunk size (characters)"
    )
    memory_chunk_overlap: int = Field(
        50, description="Document chunk overlap (characters)"
    )
    memory_max_search_results: int = Field(
        10, description="Maximum memory/RAG search results"
    )

    # Scheduler (reminders/timers)
    scheduler_db_path: str = Field(
        ".jarvis/jarvis_scheduler.db", description="Path to SQLite scheduler database"
    )
    scheduler_default_timezone: str = Field(
        "local", description="Default timezone for reminders (IANA name or 'local')"
    )
    scheduler_notification_enabled: bool = Field(
        True, description="Enable desktop notifications for reminders/timers"
    )

    # Security
    max_request_body_bytes: int = Field(
        1_048_576, description="Maximum request body size in bytes (default 1 MB)"
    )

    # Logging
    log_level: str = Field("info", description="Structured log level")


settings = Settings()  # type: ignore[call-arg]  # pydantic BaseSettings fields use Field() defaults mypy can't infer
