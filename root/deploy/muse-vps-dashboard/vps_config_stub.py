"""config.py tối giản dành riêng cho worker render 24/7 chạy trên VPS Linux (/opt/muse-dash)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


@dataclass
class _VpsConfig:
    base_dir: str = field(default_factory=lambda: os.environ.get("VPS_RENDER_HOME", "/var/lib/shopapi/muse/vps-render"))
    video_timeout: int = 360

    @property
    def data_dir(self) -> str:
        return self.base_dir

    @property
    def media_dir(self) -> str:
        return os.path.join(self.base_dir, "tmp_media")

    @property
    def download_dir(self) -> str:
        return os.path.join(self.base_dir, "tmp_dl")

    def ensure_dirs(self) -> None:
        for d in (self.base_dir, self.media_dir, self.download_dir):
            os.makedirs(d, exist_ok=True)


CFG = _VpsConfig()
CFG.ensure_dirs()
