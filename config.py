from __future__ import annotations
import json
from dataclasses import dataclass, field, asdict
from pathlib import Path
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"

@dataclass
class Config:
    data_dir: Path = BASE_DIR / "data"
    host: str = "127.0.0.1"
    port: int = 8765
    thumb_size: int = 320
    workers: int = 2
    follow_symlinks: bool = False
    skip_hidden: bool = True
    extra_exclude_dirs: list = field(default_factory=list)
    auth_token: str | None = None
    tesseract_cmd: str | None = None
    ocr_languages: str = "rus+eng"
    ocr_timeout_seconds: int = 180
    embedding_api_base: str = "http://127.0.0.1:8791"
    embedding_model_id: str = "embeddinggemma-2"
    embedding_model_revision: str = "embeddinggemma-2"
    embedding_backend: str = "llama.cpp-b12864"
    embedding_dimension: int = 768
    embedding_timeout_seconds: int = 120

    def validate(self) -> None:
        def integer(name: str, minimum: int, maximum: int) -> None:
            value = getattr(self, name)
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"config '{name}' must be an integer from {minimum} to {maximum}")
        def string(name: str, optional: bool = False) -> None:
            value = getattr(self, name)
            if optional and value is None:
                return
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"config '{name}' must be a non-empty string")
        integer("port", 1, 65535)
        integer("thumb_size", 32, 4096)
        integer("workers", 1, 16)
        integer("ocr_timeout_seconds", 1, 3600)
        integer("embedding_timeout_seconds", 1, 3600)
        integer("embedding_dimension", 1, 8192)
        for name in ("follow_symlinks", "skip_hidden"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"config '{name}' must be a boolean")
        string("host")
        string("tesseract_cmd", optional=True)
        string("ocr_languages")
        string("embedding_api_base")
        string("embedding_model_id")
        string("embedding_model_revision")
        string("embedding_backend")
        if self.auth_token is not None and not isinstance(self.auth_token, str):
            raise ValueError("config 'auth_token' must be a string or null")
        if (not isinstance(self.extra_exclude_dirs, list)
                or any(not isinstance(item, str) or not item.strip()
                       for item in self.extra_exclude_dirs)):
            raise ValueError("config 'extra_exclude_dirs' must be a list of non-empty strings")
        parsed = urlparse(self.embedding_api_base)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("config 'embedding_api_base' must be an absolute http(s) URL")
    @property
    def db_path(self) -> Path: return self.data_dir / "imagevault.db"
    @property
    def thumbs_dir(self) -> Path: return self.data_dir / "thumbnails"
    @property
    def logs_dir(self) -> Path: return self.data_dir / "logs"
    @property
    def backups_dir(self) -> Path: return self.data_dir / "backups"

    def save(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        d = asdict(self); d.pop("data_dir")
        (self.data_dir / "config.json").write_text(
            json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")

def load_config(data_dir: Path | None = None) -> Config:
    dd = Path(data_dir) if data_dir else BASE_DIR / "data"
    cfg = Config(data_dir=dd)
    f = dd / "config.json"
    if f.exists():
        try:
            values = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"cannot read ImageVault config {f}: {exc}") from exc
        if not isinstance(values, dict):
            raise ValueError(f"ImageVault config {f} must contain a JSON object")
        for k, v in values.items():
            if hasattr(cfg, k) and k != "data_dir":
                setattr(cfg, k, v)
    cfg.validate()
    for p in (cfg.data_dir, cfg.thumbs_dir, cfg.logs_dir, cfg.backups_dir):
        p.mkdir(parents=True, exist_ok=True)
    return cfg