"""
Collection albums: an album folder whose ``info.md`` front matter says which photos to
show, picked from the rest of the gallery by EXIF. Made for gear pages
(``Gear/Lenses/XF23mmF1.4``) that hold no photos of their own::

    ---
    collect:
      model: X-T20                 # str or list, any of them; case-insensitive substring
      lens: [XF16mmF2.8]           # str or list, any of them; case-insensitive substring
      photos:                      # optional: show exactly these, in this order
        - Japan/Osaka/X-T5-2024-11-17 17.47.13.jpg   # relative to the photo dir
    ---
    Markdown text shown above the photos, as in any info.md.

When both ``model`` and ``lens`` are given a photo must match both. Without ``photos`` the
album shows every match, newest first. Photos in secret albums are never collected.
Re-exports of one frame (same EXIF timestamp and camera) count once.

The collected pictures stay children of their own album (thumbnails, cleanup, sitemap,
feed are unaffected); the collection only references them at render time.

Must stay Python 3.9 compatible.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

import frontmatter
import markdown2

from .album_meta import AlbumMetaError
from .defaults import DEFAULT_DATE

COLLECT_KEYS = {"model", "lens", "photos"}


def _str_list(path, key, value) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (str, int, float)):
        return [str(value)]
    if isinstance(value, list) and all(isinstance(v, (str, int, float)) for v in value):
        return [str(v) for v in value]
    raise AlbumMetaError(f"{path}: 'collect.{key}' must be a string or a list of strings")


@dataclass
class CollectSpec:
    source: Path
    models: List[str] = field(default_factory=list)
    lenses: List[str] = field(default_factory=list)
    photos: List[str] = field(default_factory=list)

    @classmethod
    def from_data(cls, path: Path, data) -> "CollectSpec":
        if not isinstance(data, dict):
            raise AlbumMetaError(f"{path}: 'collect' must be a mapping")
        unknown = set(data) - COLLECT_KEYS
        if unknown:
            raise AlbumMetaError(f"{path}: unknown 'collect' keys: {', '.join(sorted(unknown))}")
        spec = cls(
            source=path,
            models=_str_list(path, "model", data.get("model")),
            lenses=_str_list(path, "lens", data.get("lens")),
            photos=_str_list(path, "photos", data.get("photos")),
        )
        if not (spec.models or spec.lenses or spec.photos):
            raise AlbumMetaError(f"{path}: 'collect' needs model, lens or photos")
        return spec

    @staticmethod
    def _any(needles, value) -> bool:
        value = (value or "").lower()
        return any(n.lower() in value for n in needles)

    def matches(self, picture) -> bool:
        context = picture.context or {}
        if self.models and not self._any(self.models, context.get("model")):
            return False
        if self.lenses and not self._any(self.lenses, context.get("lens")):
            return False
        return bool(self.models or self.lenses)


def load_info(info_file: Path) -> Tuple[str, Optional[CollectSpec]]:
    """info.md -> (description html, collect spec or None). Plain markdown files are fine."""
    post = frontmatter.load(info_file)
    html = markdown2.markdown(post.content) if post.content.strip() else ""
    spec = None
    if "collect" in post.metadata:
        spec = CollectSpec.from_data(info_file, post.metadata["collect"])
    return html, spec


def _unique_visible_pictures(gallery):
    """Every picture outside secret albums, re-exports dropped, sorted by path."""
    from .album import Album

    pictures = []
    for album in gallery.children.values():
        if isinstance(album, Album):
            pictures.extend(album.get_all_pictures())

    seen = set()
    result = []
    for pic in sorted(pictures, key=lambda p: str(p.path)):
        if pic.parent.is_hidden():
            continue
        model = (pic.context or {}).get("model")
        taken = pic.get_date()
        if model and taken and taken != DEFAULT_DATE:
            key = (taken, model)
            if key in seen:
                continue
            seen.add(key)
        result.append(pic)
    return result


def collect(spec: CollectSpec, gallery) -> Tuple[list, int]:
    """(pictures to show, number of photos matching model/lens)."""
    pictures = _unique_visible_pictures(gallery)
    matching = [p for p in pictures if spec.matches(p)]

    if not spec.photos:
        return sorted(matching, key=lambda p: p.get_date() or DEFAULT_DATE, reverse=True), len(matching)

    root = Path(gallery.photo_dir)
    by_rel = {}
    for pic in pictures:
        try:
            by_rel[str(Path(pic.path).resolve().relative_to(root))] = pic
        except ValueError:
            continue
    picked = []
    for rel in spec.photos:
        pic = by_rel.get(rel)
        if pic is None:
            raise AlbumMetaError(
                f"{spec.source}: collect.photos: '{rel}' is not a photo in a public album"
            )
        picked.append(pic)
    return picked, len(matching)
