"""Cross-folder disc-sibling merge (§5.3 merge rule).

Sibling folders whose names differ only by a disc/volume suffix (``… CD1`` /
``… CD2`` / ``… CD3`` as separate directories — the case
``album_folder_for_path`` does *not* already collapse) are one multi-disc
album. Bare ``CD1``/``Disc 2`` subdirs are handled upstream by
``album_folder_for_path``; this covers disc suffixes carried in the folder
*name*. Descriptive subdirectories such as "Disc 2 Remixes" instead
need a common parent, release tag and compatible artists.
"""

from __future__ import annotations

import os
from collections import defaultdict
from typing import List

from ..utils.name_utils import normalize_for_id
from .classify import strip_disc_number, strip_disc_suffix
from .planner import ClusterPlan, DiscSet


def _merge_key(folder: str):
    """(parent dir, disc-suffix-stripped basename) — the shared album key."""
    parent = os.path.dirname(folder)
    base = os.path.basename(folder.rstrip("/"))
    return parent, normalize_for_id(strip_disc_suffix(base))


def _compatible(clusters: List[ClusterPlan], *, numbered: bool) -> bool:
    """Same album-artist and complementary (disjoint) disc numbers."""
    aa = {c.albumartist_key for c in clusters if c.albumartist_key}
    if len(aa) > 1:
        return False
    # Some discs have no MusicBrainz tags. A missing ID contributes no
    # evidence, while two different releases must never be joined.
    if numbered and len({r for c in clusters for r in c.release_ids}) > 1:
        return False
    if numbered and any(not c.albumartist_key for c in clusters):
        artists = {c.anchor_artist_id for c in clusters}
        if len(artists) != 1 or "unknown_artist" in artists:
            return False
    seen: set = set()
    for c in clusters:
        if c.disc_numbers & seen:
            return False  # a disc number repeats across siblings
        seen |= c.disc_numbers
    return True


def merge_disc_siblings(clusters: List[ClusterPlan]) -> List[ClusterPlan]:
    """Fuse album clusters that are disc-siblings; pass the rest through."""
    # Bare CD1 directories already belong to their parent. Only pull that
    # parent into this rule when a named sibling actually needs it.
    named = {c.disc_set for c in clusters if c.disc_set and c.folder != c.disc_set.parent}
    groups = defaultdict(list)
    for c in clusters:
        if c.disc_set in named:
            groups[c.disc_set].append(c)
        elif c.kind == "album" and c.folder:
            groups[_merge_key(c.folder)].append(c)
        else:
            groups[id(c)].append(c)  # unique key -> never grouped

    out: List[ClusterPlan] = []
    for key, members in groups.items():
        # A single folder or conflicting disc/artist evidence cannot make a set.
        distinct_folders = {m.folder for m in members}
        numbered = isinstance(key, DiscSet)
        if len(distinct_folders) < 2 or not _compatible(members, numbered=numbered):
            out.extend(members)
            continue
        primary = max(members, key=lambda m: len(m.track_ids))
        folder = key.parent if numbered else (os.path.dirname(primary.folder) or primary.folder)
        # "Collection Vol. 2" can itself span several numbered discs.
        title = strip_disc_number(primary.title) if numbered else strip_disc_suffix(primary.title)
        track_ids: List[str] = []
        discs: frozenset = frozenset()
        for m in members:
            track_ids.extend(m.track_ids)
            discs |= m.disc_numbers
        out.append(
            ClusterPlan(
                track_ids=track_ids,
                kind="multi_disc",
                title=title,
                anchor_artist_id=primary.anchor_artist_id,
                grouping_basis={"reason": "disc_sibling_merge",
                                "folders": sorted(distinct_folders)},
                folder=folder,
                disc_numbers=discs,
                albumartist_key=primary.albumartist_key,
                title_source=primary.title_source,
                year=primary.year,
            )
        )
    return out
