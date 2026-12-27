from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from utils.paths import FILES_ROOT

from .asset_catalog import catalog_entries

IMAGE_ASSETS_ROOT = FILES_ROOT / "images"
IMAGE_ASSETS_CATALOG = IMAGE_ASSETS_ROOT / "catalog.json"
IMAGE_ASSET_EXTENSIONS = frozenset({".apng", ".gif", ".jpeg", ".jpg", ".png", ".webp"})


@dataclass(frozen=True, slots=True)
class ImageAsset:
    id: int
    name: str
    display_name: str
    category: str
    path: Path
    format: str
    animated: bool
    width: int
    height: int

    @property
    def label(self) -> str:
        return f"{self.display_name} ({self.category})"


@lru_cache(maxsize=1)
def image_asset_catalog() -> tuple[ImageAsset, ...]:
    catalog: list[ImageAsset] = []
    for entry, path in catalog_entries(
        IMAGE_ASSETS_CATALOG,
        IMAGE_ASSETS_ROOT,
        "assets",
        "image-asset",
        IMAGE_ASSET_EXTENSIONS,
    ):
        try:
            catalog.append(
                ImageAsset(
                    id=int(entry["id"]),
                    name=str(entry["name"]),
                    display_name=str(entry["display_name"]),
                    category=str(entry["category"]),
                    path=path,
                    format=str(entry["format"]),
                    animated=bool(entry["animated"]),
                    width=int(entry["width"]),
                    height=int(entry["height"]),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue

    if not catalog:
        raise RuntimeError("No bundled image assets are available.")
    return tuple(sorted(catalog, key=lambda asset: asset.id))
