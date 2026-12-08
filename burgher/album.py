import json
import os
from datetime import datetime, timedelta
from pathlib import Path

import markdown2

from .album_meta import apply_order, load_album_meta, load_alt_texts
from .collection import collect, load_info
from .defaults import DEFAULT_DATE, THUMB_SIZES
from .picture import Picture
from .template_nodes import TemplateNode
from .utils import get_name, is_pic, summarize


class AlbumError(Exception):
    pass


class Album(TemplateNode):
    name: str
    path: Path
    description = None
    template_node_name = "album"
    show_progress = True
    indexable = True

    # Embedded albums are directly rendered to the album but they also have
    # their own page. This is useful for making descriptions for parts of the album.
    is_embedded = False

    def __init__(self, name, path, description=None, thumb_sizes=THUMB_SIZES, **kwargs):
        super().__init__(template_name="album.html", **kwargs)
        self.name = name
        self.path = path
        self.description = description
        self.thumb_sizes = thumb_sizes
        self.thumb_galleries = []
        self.pictures = {}
        self.sub_albums = {}
        self.embedded = {}

        self.is_embedded = name.startswith("_")
        if self.is_embedded:
            self.name = name[1:]

        # Optional album.yaml: explicit ordering, cover, per-photo descriptions.
        self.meta = load_album_meta(Path(path))
        self.alt_texts = load_alt_texts(Path(path))
        self.is_secret = (Path(path) / ".secret").exists() or self.meta.secret

        # Collection album (see collection.py): set by load_info() from info.md front matter.
        self.collect_spec = None
        self._collected = None
        self._cover = None

    def load_info(self, info_file: Path):
        """Read info.md: markdown description, plus an optional `collect` front matter."""
        self.description, self.collect_spec = load_info(info_file)

    @property
    def is_collection(self):
        return self.collect_spec is not None

    def get_gallery(self):
        node = self
        while isinstance(node, Album):
            node = node.parent
        return node

    def _resolve_collection(self):
        if self._collected is None:
            self._collected = collect(self.collect_spec, self.get_gallery())
        return self._collected

    def get_collected(self):
        """Pictures a collection album shows (references into other albums)."""
        return self._resolve_collection()[0] if self.is_collection else []

    def get_collected_total(self):
        """How many photos match the collection's model/lens, picked or not."""
        return self._resolve_collection()[1] if self.is_collection else 0

    def get_output_folder(self):
        return super().get_output_folder() / self.get_output_name()

    def get_output_path(self):
        return self.get_output_folder() / "index.html"

    def get_output_name(self):
        return self.get_name()

    def get_name(self):
        return self.name

    def get_title(self):
        """
        <title> / og:title without the site name: the album first, then its parents
        innermost first, e.g. "Porto, 2019, Portugal" or "Jiriho z podebrad, Prague, Czechnya".
        """
        parents = list(self.parents_reversed())  # top level first
        return ", ".join([self.get_name()] + [p.get_name() for p in reversed(parents)])

    def is_hidden(self):
        """Secret itself or inside a secret album."""
        node = self
        while isinstance(node, Album):
            if node.is_secret:
                return True
            node = node.parent
        return False

    def get_seo_description(self):
        """
        <meta name="description">: the info.md text when there is one, otherwise a
        sentence built from the photo count, the place and the dates.
        """
        if self.description:
            return summarize(self.description)

        pictures = self.get_collected() if self.is_collection else self.get_all_pictures()
        dates = [p.get_date() for p in pictures if p.get_date() and p.get_date().year > 2000]
        when = ""
        if dates:
            lo, hi = min(dates), max(dates)
            if (lo.year, lo.month) == (hi.year, hi.month):
                when = lo.strftime("%B %Y")
            else:
                when = f"{lo.strftime('%B %Y')} to {hi.strftime('%B %Y')}"
        n = len(pictures)
        text = f"{n} photo{'s' if n != 1 else ''} from {self.get_title()}"
        if when:
            text += f", taken {when}"
        return text + ". Part of Tintinburgh, Martin's travel photo gallery."

    def get_breadcrumb_jsonld(self):
        """schema.org BreadcrumbList for the album page."""
        domain = self.get_config("domain", "")
        trail = list(self.parents_reversed()) + [self]
        items = [{"@type": "ListItem", "position": 1, "name": "Tintinburgh", "item": domain + "/"}]
        for i, node in enumerate(trail, start=2):
            items.append({"@type": "ListItem", "position": i, "name": node.get_name(),
                          "item": node.get_absolute_link()})
        return {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": items}

    def get_extra_context(self) -> dict:
        c = super().get_extra_context()
        c["description"] = self.get_seo_description()
        return c

    def get_long_name(self):
        if self.get_name().isnumeric():
            return f"{self.parent.get_name()} / {self.get_name()}"
        return self.name

    def best_photo(self) -> Picture:
        good_ratio = 16 / 9
        candidates = []

        if self.is_collection_tree():
            return self._collection_cover()

        if not self.pictures and self.sub_albums:
            candidates.extend([a.best_photo() for a in self.sub_albums.values()])
        if not self.pictures and self.embedded:
            candidates.extend([a.best_photo() for a in self.embedded.values()])

        if candidates:
            for c in candidates:
                if c.get_name() == "main":
                    return c

            by_ratio = sorted(candidates, key=lambda p: good_ratio - p.ratio)
            return by_ratio[0]

        if self.meta.cover:
            for p in self.pictures.values():
                if p.path.name == self.meta.cover:
                    return p

        if "main" in self.pictures:
            return self.pictures["main"]

        good_ratio = 16 / 9
        by_ratio = sorted(self.pictures.values(), key=lambda p: good_ratio - p.ratio)

        if not by_ratio:
            raise AlbumError(f"Album {{ self.get_output_folder() }} might be empty!")

        return by_ratio[0]

    # ------------------------------------------------------------------
    # Covers of collection albums (gear pages) and of folders holding only those:
    # the newest photo that is wide enough for a tile, never reused by another
    # album of the same tree, so sibling tiles do not all show one picture.
    # ------------------------------------------------------------------

    COVER_MIN_RATIO = 1.4  # landscape (3:2 is 1.5, 4:3 is 1.33)
    COVER_MAX_RATIO = 2.0  # no panoramas, the tile would crop them badly

    def is_collection_tree(self):
        """A collection, or a folder whose sub albums are all collection trees."""
        if self.is_collection:
            return not self.pictures
        return (not self.pictures and not self.embedded and bool(self.sub_albums)
                and all(a.is_collection_tree() for a in self.sub_albums.values()))

    def _collection_pool(self):
        if self.is_collection:
            return list(self.get_collected())
        pool = []
        for a in self.get_sub_albums_sorted():
            pool.extend(a._collection_pool())
        return pool

    def _pick_cover(self, used):
        pool = sorted(self._collection_pool(), key=lambda p: p.get_date() or DEFAULT_DATE, reverse=True)
        if not pool:
            source = self.collect_spec.source if self.is_collection else self.path
            raise AlbumError(f"{source}: collects no photos")
        fresh = [p for p in pool if p not in used] or pool
        wide = [p for p in fresh if self.COVER_MIN_RATIO <= p.ratio <= self.COVER_MAX_RATIO]
        return (wide or fresh)[0]

    def _collection_cover(self):
        if getattr(self, "_cover", None) is None:
            top = self
            while isinstance(top.parent, Album) and top.parent.is_collection_tree():
                top = top.parent
            used = set()
            level = [top]
            while level:
                next_level = []
                for album in level:
                    album._cover = album._pick_cover(used)
                    used.add(album._cover)
                    if not album.is_collection:
                        next_level.extend(album.get_sub_albums_sorted())
                level = next_level
        return self._cover

    def skip_generation_paths(self):
        if self.is_collection:
            # Depends on every photo in the gallery, not just its own folder.
            return [Path(self.path), Path(self.get_gallery().photo_dir)]
        return [Path(self.path)]

    def get_latest_date(self):
        dates = [DEFAULT_DATE]
        dates.extend(filter(None, map(Picture.get_date, self.pictures.values())))
        # Collections: their newest photo, so gear pages sort newest first.
        dates.extend(filter(None, map(Picture.get_date, self.get_collected())))
        dates.extend(filter(None, map(Album.get_latest_date, self.sub_albums.values())))
        dates.extend(filter(None, map(Album.get_latest_date, self.embedded.values())))

        return max(dates)

    def get_own_latest_date(self):
        """
        Freshness of the album's own content: its pictures and embedded parts,
        ignoring sub albums. Used to rank the "Latest" tiles on the index, so a
        parent such as /Light Shows does not surface next to its new sub album
        just because it holds a couple of loose photos.
        """
        dates = [DEFAULT_DATE]
        dates.extend(filter(None, map(Picture.get_date, self.pictures.values())))
        dates.extend(filter(None, map(Album.get_latest_date, self.embedded.values())))

        return max(dates)

    def get_pictures_sorted(self):
        if self.is_collection and not self.pictures:
            return self.get_collected()
        if not self.pictures:
            return []

        ascending = list(
            sorted(self.pictures.values(), key=Picture.get_date, reverse=False)
        )
        difference: timedelta = ascending[-1].get_date() - ascending[0].get_date()

        by_date = list(reversed(ascending)) if difference.days > 10 else ascending
        return apply_order(by_date, self.meta.photo_order, key=lambda p: p.path.name)

    def get_sub_albums_sorted(self):
        if not self.sub_albums:
            return []

        by_date = sorted(self.sub_albums.values(), key=Album.get_latest_date, reverse=True)
        return apply_order(by_date, self.meta.subalbum_order, key=Album.get_dir_name)

    def get_embedded_sorted(self):
        if not self.embedded:
            return []

        by_date = sorted(self.embedded.values(), key=Album.get_latest_date, reverse=False)
        return apply_order(by_date, self.meta.embedded_order, key=Album.get_dir_name)

    def get_dir_name(self):
        """Folder name on disk, including the "_" of embedded albums."""
        return Path(self.path).name

    def grow(self):
        # find all picture extensions
        self.pictures.update(
            {
                get_name(p.name): Picture(path=Path(p.path), parent=self, app=self.app)
                for p in os.scandir(self.path)
                if is_pic(p.path)
            }
        )
        for pic in self.pictures.values():
            pic.description = self.meta.description(pic.path.name)
            pic.alt = self.alt_texts.get(pic.path.name)

        for gal in [f for f in os.scandir(self.path) if f.is_dir()]:
            album = Album(name=gal.name, path=gal.path, parent=self, app=self.app)
            info_file = Path(gal) / "info.md"
            if info_file.exists():
                album.load_info(info_file)

            if album.is_embedded:
                self.embedded[gal.name] = album
            else:
                self.sub_albums[gal.name] = album

        self.children.update(self.pictures)
        self.children.update(self.sub_albums)
        self.children.update(self.embedded)
        super().grow()

    def generate(self):
        super().generate()

    def get_all_pictures(self):
        pics = list(self.pictures.values())
        for c in self.sub_albums.values():
            pics.extend(c.get_all_pictures())
        for c in self.embedded.values():
            pics.extend(c.get_all_pictures())
        return pics

    def feed_photos(self, limit):
        """
        Photos for this album's RSS item: the cover first, then the album's own
        photos in display order, then the embedded parts', capped at `limit`.
        """
        cover = self.best_photo()
        photos = [cover]
        photos.extend(p for p in self.get_pictures_sorted() if p is not cover)
        for part in self.get_embedded_sorted():
            photos.extend(p for p in part.get_pictures_sorted() if p is not cover)
        return photos[:limit]

    def parents_reversed(self):
        """
        Essentially returns the breadcrumbs of the album.
        """
        parents = []
        n = self

        while True:
            parent = n.parent
            if parent:
                if not isinstance(parent, Album):
                    break
                parents.append(parent)
                n = parent
            else:
                break
        return reversed(parents)

    def show_in_fresh(self):
        """
        Candidate for the "Latest" tiles on the index.

        for example: /London/2024
        I want only 2024 to be displayed - not London.
        But for /Studio we have one album that only contains
        embedded - so we should display it.
        Candidates are ranked by get_own_latest_date(), so a parent with loose
        photos of its own only shows up when those photos are the new thing.
        """

        if self.is_secret:
            return False

        embedded_children = any([k.startswith("_") for k in self.children.keys()])

        return (self.pictures or embedded_children) and not self.is_embedded

    # ------------------------------------------------------------------
    # Previous / next navigation.
    #
    # Albums are walked depth-first in the same order they are displayed:
    # an album, then its sub albums (newest first), then the next sibling.
    # "next" therefore descends into the first sub album when there is one,
    # and "previous" is the exact inverse, so the two links always mirror
    # each other. Secret and embedded albums are skipped.
    # ------------------------------------------------------------------

    def get_nav_children(self):
        return [a for a in self.get_sub_albums_sorted() if not a.is_secret]

    def get_nav_siblings(self):
        parent = self.parent
        if isinstance(parent, Album):
            return parent.get_nav_children()
        if hasattr(parent, "get_albums_sorted"):
            return parent.get_albums_sorted()
        return []

    def get_last_descendant(self):
        node = self
        while True:
            children = node.get_nav_children()
            if not children:
                return node
            node = children[-1]

    def get_next_album(self):
        children = self.get_nav_children()
        if children:
            return children[0]

        node = self
        while isinstance(node, Album):
            siblings = node.get_nav_siblings()
            if node in siblings:
                index = siblings.index(node)
                if index + 1 < len(siblings):
                    return siblings[index + 1]
            node = node.parent
        return None

    def get_previous_album(self):
        siblings = self.get_nav_siblings()
        if self in siblings:
            index = siblings.index(self)
            if index > 0:
                return siblings[index - 1].get_last_descendant()

        if isinstance(self.parent, Album):
            return self.parent
        return None

    def get_path_name(self):
        """
        Name including parents, e.g. "Portugal / 2019 / Porto".
        """
        parts = [p.get_name() for p in self.parents_reversed()]
        parts.append(self.get_name())
        return " / ".join(parts)
