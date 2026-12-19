import logging
from pathlib import Path
import httpx
from typing import Dict, List, Optional, Tuple

from ..config_model import LocalFilesConfig
from ..input_module_db import fold_for_match
from ..utils.artwork_store import save_artwork_images
from .enricher_plugin import (
    EnricherPlugin,
    EntityEnrichmentError,
    TransientEnrichmentError,
    best_search_name,
    raise_if_service_unavailable,
)
from .folder_artist_plugin import is_folder_image


logger = logging.getLogger(__name__.split(".")[-1])

# Outbound requests in flight at once. The enricher processes several
# entities concurrently; this keeps a burst from reaching the service
# all at once without needing a limiter at each call site.
_MAX_CONCURRENT_REQUESTS = 4

# Waiting for one of those connections is queueing, not a service problem, so
# it gets a long budget of its own: the plugins report a timeout as "service
# unreachable", which ends the whole enrichment pass.
_TIMEOUT = httpx.Timeout(5.0, pool=120.0)

_WIKIDATA_API = "https://www.wikidata.org/w/api.php"

#: Wikidata's "MusicBrainz artist ID" property, and its "image".
_MB_ARTIST = "P434"
_IMAGE = "P18"

#: Items a name search reads. A name more items carry than this is not
#: checked for being unique, and is declined.
_NAME_CANDIDATES = 50

#: Appended to an artist's id to name a picture found by its name alone. An
#: id may yet find the artist's own, so the enricher keeps asking.
NAME_MATCH_SUFFIX = "-named"


def is_name_match(image_url: Optional[str]) -> bool:
    """Whether an artist's ``image_url`` names a picture matched by name."""
    return bool(image_url) and image_url.removesuffix(".jpg").endswith(
        NAME_MATCH_SUFFIX
    )

#: Width asked of Commons: originals run to tens of megabytes, and the
#: largest size stored is 600 px. One of Wikimedia's standard thumbnail steps.
_THUMB_WIDTH = 960


class WikidataPlugin(EnricherPlugin):
    """Wikidata enrichment plugin for artist images"""

    # 2: image lookups never completed at all — the module called
    # raise_if_service_unavailable without importing it — so every artist
    # this plugin was asked about deserves another attempt.
    # 3: looks the artist up on Wikidata itself, by MusicBrainz id or by an
    # exact name, so a MusicBrainz outage no longer leaves it without one.
    ENRICHER_VERSION = 3

    def __init__(self, config: LocalFilesConfig, db_manager):
        self.config = config
        self.db_manager = db_manager
        self.artwork_path = Path(config.artwork_path).expanduser().resolve()

        # Wikimedia answers an unidentified client with 403.
        user_agent = config.enricher.plugins.user_agent

        # The connection cap is the rate limit now that entities are enriched
        # concurrently: requests past it queue rather than hitting Wikimedia
        # all at once.
        self.async_client = httpx.AsyncClient(
            headers={"User-Agent": user_agent},
            limits=httpx.Limits(max_connections=_MAX_CONCURRENT_REQUESTS),
            timeout=_TIMEOUT,
        )

    def can_enrich_artist(self) -> bool:
        return True

    def can_enrich_album(self) -> bool:
        return False

    def can_enrich_track(self) -> bool:
        return False

    async def enrich_artist(self, artist: Dict) -> Optional[Dict]:
        """A picture of the artist from Wikidata: the item carrying its
        MusicBrainz id, or failing one, the only musician of its name.

        A picture matched by name gives way once the artist has an id: every
        candidate a name search reads carries an id, so when the artist's own
        names no item, the namesake was somebody else.
        """
        current = artist.get("image_url")
        if is_folder_image(current):
            return None
        try:
            mbid = artist.get("mbid") or artist.get("tag_artist_id")
            if mbid:
                image_filename = await self._picture_by_mbid(mbid, artist["name"])
                key = artist["id"]
            else:
                image_filename = await self._picture_by_name(
                    await self._search_name(artist)
                )
                key = f"{artist['id']}{NAME_MATCH_SUFFIX}"
            if not image_filename:
                logger.debug(f"No image found in Wikidata for artist: {artist['name']}")
                if mbid and is_name_match(current):
                    return {"updates": {"image_url": None}}
                return None

            # Get proper image URL using the MediaWiki API
            image_url = await self._get_wikimedia_image_url(image_filename)
            if not image_url:
                raise EntityEnrichmentError(
                    f"Wikidata names an image for {artist['name']} that Commons "
                    f"would not resolve: {image_filename}"
                )

            # Download the image
            image_response = await self.async_client.get(image_url)
            raise_if_service_unavailable(image_response.status_code, "Wikimedia")
            if image_response.status_code != 200:
                raise EntityEnrichmentError(
                    f"Commons returned {image_response.status_code} for "
                    f"{artist['name']}'s image"
                )

            # Save the image in different sizes
            image_data = image_response.content
            if not self._save_images(image_data, key, "artist"):
                raise EntityEnrichmentError(
                    f"Commons image for {artist['name']} could not be stored"
                )

            return {"updates": {"image_url": key}}

        except (TransientEnrichmentError, EntityEnrichmentError):
            raise
        except httpx.TransportError as e:
            raise TransientEnrichmentError(
                f"Wikidata is unreachable: {type(e).__name__} {e}".rstrip()
            ) from e
        except Exception as e:
            # Reporting nothing would read as "no picture" and let a guessing
            # source fill the space this one was still entitled to.
            raise EntityEnrichmentError(
                f"Wikidata lookup for {artist['name']} failed: {e}"
            ) from e

    async def _search_name(self, artist: Dict) -> str:
        if self.db_manager is None:
            return artist["name"]
        return await best_search_name(
            self.db_manager, "artist", artist["id"], "name", artist["name"]
        )

    async def _picture_by_mbid(self, mbid: str, name: str) -> Optional[str]:
        """The image file of the item carrying ``mbid``. Two items carrying
        one id are a duplicate awaiting a merge; only one of them with a
        picture is taken."""
        ids, _ = await self._search(f"haswbstatement:{_MB_ARTIST}={mbid}", 3)
        pictures = [p for p in [await self._picture_of(i) for i in ids] if p]
        if len(pictures) > 1:
            logger.info(
                "Wikidata has %d items for MusicBrainz artist %s (%s); "
                "declining to guess",
                len(pictures), mbid, name,
            )
            return None
        return pictures[0] if pictures else None

    async def _picture_by_name(self, name: str) -> Optional[str]:
        """The image file of the only musician Wikidata knows by exactly
        ``name``, in any language. A shared name is declined: which namesake
        a library holds is what the MusicBrainz id is for.

        Only labels and aliases are searched, or a band's members, whose
        descriptions name it, would crowd a namesake out of the results; and
        a name is unique only when every item carrying it was seen.
        """
        wanted = fold_for_match(name)
        if not wanted:
            return None
        phrase = name.replace('"', " ").strip()
        ids, total = await self._search(
            f'inlabel:"{phrase}" haswbstatement:{_MB_ARTIST}', _NAME_CANDIDATES
        )
        if total > len(ids):
            logger.info(
                "Wikidata has %d musicians with '%s' in their name; too many to "
                "tell whether one is the only one",
                total, name,
            )
            return None
        items = [
            item for item in await self._names(ids)
            if wanted in _names_of(item)
        ]
        if len(items) != 1:
            if items:
                logger.info(
                    "Wikidata has %d musicians named '%s'; declining to guess",
                    len(items), name,
                )
            return None
        return await self._picture_of(items[0]["id"])

    async def _search(self, query: str, limit: int) -> Tuple[List[str], int]:
        """The items a search finds, up to ``limit``, and how many it found
        in all."""
        response = await self.async_client.get(
            _WIKIDATA_API,
            params={
                "action": "query",
                "list": "search",
                "srsearch": query,
                "srnamespace": 0,
                "srlimit": limit,
                "srinfo": "totalhits",
                "srprop": "",
                "format": "json",
            },
        )
        raise_if_service_unavailable(response.status_code, "Wikidata")
        if response.status_code != 200:
            raise EntityEnrichmentError(
                f"Wikidata search returned {response.status_code}"
            )
        query = response.json().get("query", {})
        ids = [hit["title"] for hit in query.get("search", []) if hit.get("title")]
        return ids, query.get("searchinfo", {}).get("totalhits", len(ids))

    async def _picture_of(self, qid: str) -> Optional[str]:
        """The image file an item names, if any."""
        response = await self.async_client.get(
            _WIKIDATA_API,
            params={
                "action": "wbgetclaims",
                "entity": qid,
                "property": _IMAGE,
                "format": "json",
            },
        )
        raise_if_service_unavailable(response.status_code, "Wikidata")
        if response.status_code != 200:
            raise EntityEnrichmentError(
                f"Wikidata returned {response.status_code} for {qid}'s image"
            )
        claims = response.json().get("claims", {}).get(_IMAGE, [])
        if not claims:
            return None
        return claims[0]["mainsnak"]["datavalue"]["value"]

    async def _names(self, ids: List[str]) -> List[Dict]:
        """The items ``ids`` name, in that order, with their labels and
        aliases."""
        if not ids:
            return []
        response = await self.async_client.get(
            _WIKIDATA_API,
            params={
                "action": "wbgetentities",
                "ids": "|".join(ids),
                "props": "labels|aliases",
                "format": "json",
            },
        )
        raise_if_service_unavailable(response.status_code, "Wikidata")
        if response.status_code != 200:
            raise EntityEnrichmentError(
                f"Wikidata returned {response.status_code} for {ids}"
            )
        entities = response.json().get("entities", {})
        return [entities[i] for i in ids if i in entities and "missing" not in entities[i]]

    async def _get_wikimedia_image_url(self, image_filename: str) -> Optional[str]:
        """Get the proper URL for a Wikimedia Commons image using the MediaWiki API"""
        try:
            # Use the MediaWiki API to get the proper URL
            commons_api_url = "https://commons.wikimedia.org/w/api.php"
            params = {
                "action": "query",
                "titles": f"File:{image_filename}",
                "prop": "imageinfo",
                "iiprop": "url",
                "iiurlwidth": _THUMB_WIDTH,
                "format": "json",
            }

            response = await self.async_client.get(commons_api_url, params=params)
            raise_if_service_unavailable(response.status_code, "Wikimedia")
            if response.status_code != 200:
                logger.error(
                    f"Failed to query MediaWiki API for image {image_filename}: {response.status_code}"
                )
                return None

            data = response.json()

            # Extract image URL from response
            pages = data.get("query", {}).get("pages", {})
            if not pages:
                return None

            # Get the first (and only) page
            page = next(iter(pages.values()))

            if "imageinfo" not in page or not page["imageinfo"]:
                return None

            info = page["imageinfo"][0]
            return info.get("thumburl") or info["url"]

        except (httpx.TransportError, TransientEnrichmentError):
            raise
        except Exception as e:
            logger.error(
                f"Error getting Wikimedia image URL for {image_filename}: {str(e)}"
            )
            return None

    async def enrich_album(self, album: Dict) -> Optional[Dict]:
        """Placeholder for album enrichment - not implemented"""
        return None

    async def enrich_track(self, track: Dict) -> Optional[Dict]:
        """Placeholder for track enrichment - not implemented"""
        return None

    def _save_images(self, image_data: bytes, entity_id: str, entity_type: str):
        return save_artwork_images(
            self.artwork_path, image_data, entity_id, entity_type
        )


def _names_of(item: Dict) -> set:
    """Every label and alias of a Wikidata item, folded for matching."""
    names = {fold_for_match(v.get("value")) for v in item.get("labels", {}).values()}
    for aliases in item.get("aliases", {}).values():
        names.update(fold_for_match(a.get("value")) for a in aliases)
    names.discard("")
    return names
