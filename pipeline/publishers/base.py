"""Shared publisher protocol and result dataclasses."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


@dataclass
class PublishItem:
    clip_id: str
    video_path: Path
    title: str
    description: str
    tags: list[str] = field(default_factory=list)
    caption: str = ""
    category_id: str = "22"
    privacy: str = "private"
    publish_at: str | None = None


@dataclass
class PublishResult:
    clip_id: str
    platform: str
    status: str
    remote_id: str | None = None
    url: str | None = None
    output_dir: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


class Publisher(Protocol):
    platform: str

    def publish(self, item: PublishItem, dry_run: bool = False) -> PublishResult:
        ...
