"""Settings, read once from environment variables.

Every setting has a default that works inside the containers from compose.yml.
Secrets (MEMORIES_SECRET_KEY) have no default and must come from an env file
with mode 600, never from the repo.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _int(name: str, default: int) -> int:
    return int(_env(name, str(default)))  # type: ignore[arg-type]


def _float(name: str, default: float) -> float:
    return float(_env(name, str(default)))  # type: ignore[arg-type]


def _bool(name: str, default: bool) -> bool:
    return (_env(name, "1" if default else "0") or "").lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    # Seafile. SEAFILE_URL is the address the phone uses (download links are
    # handed to the app). SEAFILE_INTERNAL_URL is how the service reaches
    # Seafile from inside Docker; it defaults to SEAFILE_URL.
    seafile_url: str = field(default_factory=lambda: (_env("SEAFILE_URL", "http://seafile") or "").rstrip("/"))
    seafile_internal_url: str = field(
        default_factory=lambda: (_env("SEAFILE_INTERNAL_URL") or _env("SEAFILE_URL", "http://seafile") or "").rstrip("/")
    )
    seafile_timeout: float = field(default_factory=lambda: _float("SEAFILE_TIMEOUT", 30.0))

    # Storage
    data_dir: Path = field(default_factory=lambda: Path(_env("DATA_DIR", "/opt/memories/data")))  # type: ignore[arg-type]
    cache_dir: Path = field(default_factory=lambda: Path(_env("CACHE_DIR", "/opt/memories/cache")))  # type: ignore[arg-type]
    models_dir: Path = field(default_factory=lambda: Path(_env("MODELS_DIR", "/opt/memories/models")))  # type: ignore[arg-type]
    backup_dir: Path = field(default_factory=lambda: Path(_env("BACKUP_DIR", "/backup")))  # type: ignore[arg-type]
    backup_keep_days: int = field(default_factory=lambda: _int("BACKUP_KEEP_DAYS", 14))

    # Security
    secret_key: str | None = field(default_factory=lambda: _env("MEMORIES_SECRET_KEY"))
    token_cache_seconds: int = field(default_factory=lambda: _int("TOKEN_CACHE_SECONDS", 300))
    login_rate_per_minute: int = field(default_factory=lambda: _int("LOGIN_RATE_PER_MINUTE", 10))
    # Seafile accounts that may open the admin page (/memories/admin). Empty: the page is off.
    admin_emails: frozenset[str] = field(default_factory=lambda: frozenset(
        e.strip().lower() for e in (_env("ADMIN_EMAILS", "") or "").split(",") if e.strip()))
    # On the admin page, photos, captions, text in photos and stories of every user (1), or only
    # the admin's own (0, default). Queues, counts and ids are shown for everyone either way.
    admin_content_all: bool = field(default_factory=lambda: _bool("ADMIN_CONTENT_ALL", False))

    # Thumbnails: when set, the API answers thumbnail requests with an
    # X-Accel-Redirect header and the reverse proxy serves the file from disk.
    thumb_accel: bool = field(default_factory=lambda: _bool("THUMB_ACCEL", False))

    # Dates: used to turn UTC-only video timestamps into local wall-clock time.
    default_tz: str = field(default_factory=lambda: _env("DEFAULT_TZ", "UTC") or "UTC")

    # Worker
    crawl_interval_seconds: int = field(default_factory=lambda: _int("CRAWL_INTERVAL_SECONDS", 600))
    idle_load_threshold: float = field(default_factory=lambda: _float("IDLE_LOAD_THRESHOLD", 2.0))
    max_job_attempts: int = field(default_factory=lambda: _int("MAX_JOB_ATTEMPTS", 3))
    # Delete the apps' recycle-bin folders older than this many days, nightly. 0 (default)
    # keeps the service read-only; the apps purge the bin themselves when they start.
    trash_purge_days: int = field(default_factory=lambda: _int("TRASH_PURGE_DAYS", 0))
    # Read text inside documents up to this size for file search; 0 turns it off.
    doc_text_max_mb: int = field(default_factory=lambda: _int("DOC_TEXT_MAX_MB", 25))
    nightly_hour: int = field(default_factory=lambda: _int("NIGHTLY_HOUR", 2))
    # Story music: a weekly fetch of CC0 / CC BY instrumental clips from archive.org (memories.music).
    music_enabled: bool = field(default_factory=lambda: _bool("MUSIC_ENABLED", True))
    music_dir_env: str = field(default_factory=lambda: _env("MUSIC_DIR", "") or "")  # default: DATA_DIR/music
    music_every_days: int = field(default_factory=lambda: _int("MUSIC_EVERY_DAYS", 7))
    music_per_style: int = field(default_factory=lambda: _int("MUSIC_PER_STYLE", 3))
    music_first_per_style: int = field(default_factory=lambda: _int("MUSIC_FIRST_PER_STYLE", 5))
    music_max_per_style: int = field(default_factory=lambda: _int("MUSIC_MAX_PER_STYLE", 10))
    min_free_disk_gb: float = field(default_factory=lambda: _float("MIN_FREE_DISK_GB", 2.0))
    disk_alert_percent: float = field(default_factory=lambda: _float("DISK_ALERT_PERCENT", 85.0))
    # OneDrive import (admin console): one batch is staged here before it goes into Seafile.
    # Put it on the big disk (IMPORT_PATH in compose.yml).
    import_dir: Path = field(default_factory=lambda: Path(_env("IMPORT_DIR", "/import")))  # type: ignore[arg-type]
    import_reserve_gb: float = field(default_factory=lambda: _float("IMPORT_RESERVE_GB", 20.0))
    # 1: the staging folder is on Seafile's disk, so a batch needs twice its size free there.
    import_uploads: int = field(default_factory=lambda: _int("IMPORT_UPLOADS", 4))  # files sent to Seafile at once
    import_same_disk: bool = field(default_factory=lambda: _bool("IMPORT_SAME_DISK", True))
    rclone_bin: str = field(default_factory=lambda: _env("RCLONE_BIN", "rclone") or "rclone")
    alert_webhook_url: str | None = field(default_factory=lambda: _env("ALERT_WEBHOOK_URL"))

    # AI (Phase 3). Each model is optional: if its file is missing the stage is skipped.
    ai_threads: int = field(default_factory=lambda: _int("AI_THREADS", 3))
    accel: str = field(default_factory=lambda: _env("ACCEL", "cpu") or "cpu")  # cpu | npu (Phase 5)
    clip_image_model: str = field(default_factory=lambda: _env("CLIP_IMAGE_MODEL", "mobileclip_s0/vision_model.onnx") or "")
    clip_text_model: str = field(default_factory=lambda: _env("CLIP_TEXT_MODEL", "mobileclip_s0/text_model.onnx") or "")
    clip_tokenizer: str = field(default_factory=lambda: _env("CLIP_TOKENIZER", "mobileclip_s0/tokenizer.json") or "")
    clip_image_size: int = field(default_factory=lambda: _int("CLIP_IMAGE_SIZE", 256))
    # MobileCLIP expects pixels in [0, 1] with no mean/std normalisation.
    # For OpenAI-style CLIP use 0.4815,0.4578,0.4082 / 0.2686,0.2613,0.2758.
    clip_mean: str = field(default_factory=lambda: _env("CLIP_MEAN", "0,0,0") or "0,0,0")
    clip_std: str = field(default_factory=lambda: _env("CLIP_STD", "1,1,1") or "1,1,1")
    clip_context_length: int = field(default_factory=lambda: _int("CLIP_CONTEXT_LENGTH", 77))
    clip_model_version: str = field(default_factory=lambda: _env("CLIP_MODEL_VERSION", "mobileclip_s0-v1") or "")
    face_det_model: str = field(default_factory=lambda: _env("FACE_DET_MODEL", "faces/det_500m.onnx") or "")
    face_rec_model: str = field(default_factory=lambda: _env("FACE_REC_MODEL", "faces/w600k_mbf.onnx") or "")
    face_model_version: str = field(default_factory=lambda: _env("FACE_MODEL_VERSION", "scrfd500m-mbf-v1") or "")
    face_min_size: int = field(default_factory=lambda: _int("FACE_MIN_SIZE", 40))
    face_det_threshold: float = field(default_factory=lambda: _float("FACE_DET_THRESHOLD", 0.5))
    face_assign_similarity: float = field(default_factory=lambda: _float("FACE_ASSIGN_SIMILARITY", 0.45))
    # LAION aesthetic predictor (CLIP ViT-B/32 image encoder + linear head).
    aesthetic_image_model: str = field(default_factory=lambda: _env("AESTHETIC_IMAGE_MODEL", "aesthetic/vision_model.onnx") or "")
    aesthetic_head: str = field(default_factory=lambda: _env("AESTHETIC_HEAD", "aesthetic/sa_0_4_vit_b_32_linear.pth") or "")
    aesthetic_model_version: str = field(default_factory=lambda: _env("AESTHETIC_MODEL_VERSION", "laion-sa-b32-v1") or "")
    ocr_det_model: str = field(default_factory=lambda: _env("OCR_DET_MODEL", "ocr/det.onnx") or "")
    ocr_rec_model: str = field(default_factory=lambda: _env("OCR_REC_MODEL", "ocr/rec.onnx") or "")
    ocr_dict: str = field(default_factory=lambda: _env("OCR_DICT", "ocr/dict.txt") or "")
    ocr_model_version: str = field(default_factory=lambda: _env("OCR_MODEL_VERSION", "ppocr-det3-latin5-v1") or "")

    # Curator: a local vision language model (Qwen-VL through Ollama or llama.cpp's server, any
    # OpenAI-compatible /v1/chat/completions). Empty LLM_URL turns it off.
    llm_url: str = field(default_factory=lambda: (_env("LLM_URL", "") or "").rstrip("/"))
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL", "qwen3-vl:4b-instruct") or "")
    llm_model_version: str = field(default_factory=lambda: _env("LLM_MODEL_VERSION", "") or "")  # default: LLM_MODEL
    llm_window: str = field(default_factory=lambda: _env("LLM_WINDOW", "01:00-06:30") or "")  # local time, or "always"
    llm_max_cpu: float = field(default_factory=lambda: _float("LLM_MAX_CPU", 80.0))           # % of the whole board
    llm_min_free_mb: int = field(default_factory=lambda: _int("LLM_MIN_FREE_MB", 1024))
    llm_max_temp_c: float = field(default_factory=lambda: _float("LLM_MAX_TEMP_C", 80.0))
    llm_batch_size: int = field(default_factory=lambda: _int("LLM_BATCH_SIZE", 4))
    llm_batch_pause: int = field(default_factory=lambda: _int("LLM_BATCH_PAUSE", 20))         # seconds between batches
    llm_hibernate_seconds: int = field(default_factory=lambda: _int("LLM_HIBERNATE_SECONDS", 300))
    llm_timeout: int = field(default_factory=lambda: _int("LLM_TIMEOUT", 1800))  # a slow board needs minutes per photo
    llm_image_size: int = field(default_factory=lambda: _int("LLM_IMAGE_SIZE", 448))
    # Threads for the model (Ollama): set it to the number of cores in the llm container's cpuset.
    # 0 lets Ollama choose, and it counts all the board's cores, not the container's.
    llm_threads: int = field(default_factory=lambda: _int("LLM_THREADS", 0))
    # Outside LLM_WINDOW: work only while the Pi is idle, more gently than at night.
    llm_idle: bool = field(default_factory=lambda: _bool("LLM_IDLE", True))
    llm_wait_for_import: bool = field(default_factory=lambda: _bool("LLM_WAIT_FOR_IMPORT", True))  # rest while OneDrive imports
    llm_idle_max_cpu: float = field(default_factory=lambda: _float("LLM_IDLE_MAX_CPU", 25.0))  # % of the whole board
    llm_idle_after: int = field(default_factory=lambda: _int("LLM_IDLE_AFTER", 600))  # seconds idle before starting
    llm_idle_batch_size: int = field(default_factory=lambda: _int("LLM_IDLE_BATCH_SIZE", 1))
    llm_idle_batch_pause: int = field(default_factory=lambda: _int("LLM_IDLE_BATCH_PAUSE", 180))
    llm_idle_threads: int = field(default_factory=lambda: _int("LLM_IDLE_THREADS", 0))  # 0: same as LLM_THREADS
    llm_auto_pull: bool = field(default_factory=lambda: _bool("LLM_AUTO_PULL", True))  # Ollama: download LLM_MODEL if missing
    llm_language: str = field(default_factory=lambda: _env("LLM_LANGUAGE", "English") or "English")
    # Where the family lives: the curator writes seasons and weather by its calendar. Empty: not said.
    llm_home: str = field(default_factory=lambda: _env("LLM_HOME", "Mozambique") or "")

    @property
    def llm_version(self) -> str:
        return self.llm_model_version or self.llm_model

    @property
    def db_path(self) -> Path:
        return self.data_dir / "memories.db"

    @property
    def thumbs_dir(self) -> Path:
        return self.cache_dir / "thumbs"

    @property
    def stories_dir(self) -> Path:
        return self.cache_dir / "stories"

    @property
    def music_dir(self) -> Path:
        return Path(self.music_dir_env) if self.music_dir_env else self.data_dir / "music"

    @property
    def geonames_dir(self) -> Path:
        return self.data_dir / "geonames"

    def model_path(self, rel: str) -> Path:
        p = Path(rel)
        return p if p.is_absolute() else self.models_dir / p


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def reset_settings() -> None:
    """Re-read the environment (used by tests)."""
    global _settings
    _settings = None
