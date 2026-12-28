"""The streamer's own API, with the few things every part of the test asks of it."""

from __future__ import annotations

import json
import time
from typing import Any, Mapping, Optional

from queue_events import QueueEvents
from server_api import ServerApi
from waiting import describe_stage, scan_finished, stage_settled, wait_until

SOURCE = "localfiles"
_LIBRARY_TIMEOUT_S = 900.0
#: The embedder's first look at its queue comes 300 s after it starts.
_RETRY_AFTER_S = 360.0
_EMBED_TIMEOUT_S = 1800.0
_ENRICHMENT_TIMEOUT_S = 1800.0
_EVERYTHING = 500


class Streamer(ServerApi):
    def change_settings(self, changes: Mapping[str, Any]) -> None:
        """Save settings as the app's settings page does."""
        schema_version = self.get("/server/config")["schema_version"]
        response = self.raw("PUT", "/server/config",
                            json={"schema_version": schema_version, "changes": dict(changes)})
        if response.is_error:
            # The names only: a value may be a password.
            raise RuntimeError(f"saving {sorted(changes)} was refused: {response.status_code} {response.text[:500]}")

    def objections(self, changes: Mapping[str, Any]) -> list[str]:
        """What saving these settings would be answered with. Nothing is saved."""
        response = self.raw("POST", "/server/config/validate", json={"changes": dict(changes)})
        response.raise_for_status()
        return [issue["message"] for issue in response.json()["issues"]]

    def settings(self) -> dict[str, Any]:
        return self.get("/server/config")["values"]

    def module(self, name: str) -> dict[str, Any]:
        modules = self.get("/server/modules")
        return next(m for m in modules["input_modules"] + modules["devices"] if m["name"] == name)

    def own_renderer(self) -> Optional[dict[str, Any]]:
        """The renderer on the streamer itself, once it has connected."""
        renderers = self.get("/renderer/list")["renderers"]
        return next((r for r in renderers if r["local"] and r["status"] == "connected"), None)

    def visiting_renderers(self) -> list[str]:
        """The names of the devices elsewhere that have connected their renderer to this streamer."""
        renderers = self.get("/renderer/list")["renderers"]
        return [r["friendly_name"] or r["renderer_id"] for r in renderers
                if r["kind"] == "native" and not r["local"] and r["status"] == "connected"]

    def await_own_renderer(self, timeout: float = 120.0) -> dict[str, Any]:
        wait_until(lambda: self.own_renderer() is not None, timeout=timeout, what="the streamer's renderer to connect")
        return self.own_renderer()

    def renderer_settings(self, renderer_id: str) -> dict[str, str]:
        page = self.get(f"/renderer/{renderer_id}/config")
        return {field["path"]: field["value"] for section in page["sections"] for field in section["fields"]}

    def change_renderer(self, renderer_id: str, changes: Mapping[str, str]) -> None:
        result = self.put(f"/renderer/{renderer_id}/config", json={"changes": dict(changes)})
        refused = [outcome for outcome in result["outcomes"] if not outcome["applied"]]
        if refused:
            raise RuntimeError(f"the renderer refused {refused}")

    def queue(self) -> dict[str, Any]:
        """The whole queue, the place in it and its modes, as an app connecting now is told."""
        with QueueEvents(self.base_url) as events:
            told = events.replay
        return {"tracks": told["track_list"], "index": told["playback_state"]["index"], "mode": told["playback_mode"]}

    def await_position(self, position_ms: int, *, index: Optional[int] = None) -> int:
        """Wait until playback is that far into the track; events only tell of changes."""
        def reached() -> bool:
            state = self.get("/queue/state")
            return (state["state"] == "PLAYING" and index in (None, state["index"])
                    and (state["position"] or 0) >= position_ms)

        wait_until(reached, timeout=position_ms / 1000 + 20, interval=0.25, what=f"playback to reach {position_ms} ms",
                   progress=lambda: str({key: self.get("/queue/state")[key] for key in ("state", "index", "position")}))
        return self.get("/queue/state")["position"]

    def browse(self, entity_id: str, filter: Optional[Mapping[str, Any]] = None) -> list[dict[str, Any]]:
        """Everything in a listing."""
        params = {"filter": json.dumps(filter)} if filter else {}
        return self.get(f"/browse/{entity_id}", limit=_EVERYTHING, **params)["items"]

    def tracks(self) -> dict[str, dict[str, Any]]:
        """My Library's tracks by title. The test's titles are all different."""
        items = self.browse(f"kalinka:{SOURCE}:catalog:tracks")
        return {item["track"]["title"]: item["track"] for item in items if item.get("track")}

    def content_url(self, track_id: str) -> str:
        """Where a renderer fetches a library track."""
        return f"/content/{SOURCE}/{track_id.rsplit(':', 1)[1]}"

    def name_matches(self, query: str, source: str = SOURCE) -> list[dict[str, Any]]:
        return self.get("/search/matches", query=query, sources=source)["items"]

    def await_library(self, tracks: int) -> None:
        """Wait until ``tracks`` tracks are listed and no scan is under way."""
        def stage(name: str) -> Optional[dict]:
            return self.indexer_status().get(name)

        wait_until(
            lambda: scan_finished(stage("indexing")) and stage_settled(stage("organizing"))
            and len(self.tracks()) >= tracks,
            timeout=_LIBRARY_TIMEOUT_S, what=f"{tracks} tracks to be indexed",
            progress=lambda: f"{len(self.tracks())} listed, {stage('indexing')}",
        )

    def await_smart_search(self, *, retried: bool = False) -> None:
        """Wait until every track has been listened to for Smart Search. The
        other half, which reads the tracks' details, comes with
        :meth:`await_enrichment`.

        @param retried Also give the server the time it takes before it tries
        again what an earlier version could not listen to.
        """
        retry_by = time.monotonic() + (_RETRY_AFTER_S if retried else 0)

        def stage() -> Optional[dict]:
            return self.indexer_status().get("clap_audio")

        def listened() -> bool:
            now = stage()
            return stage_settled(now) and now["total"] > 0 and (not now["failed"] or time.monotonic() > retry_by)

        wait_until(listened, timeout=_EMBED_TIMEOUT_S, interval=5.0,
                   what="Smart Search to analyse the library", progress=lambda: describe_stage(stage()))

    def musicbrainz_status(self) -> str:
        """What the settings page says about the local copy of MusicBrainz."""
        return self.settings()[f"input_modules.{SOURCE}.musicbrainz.status_view"]

    def await_enrichment(self) -> None:
        """Wait until the local copy of MusicBrainz is in use, everything has
        been looked up and Smart Search has read what was found."""
        def settled() -> bool:
            status = self.indexer_status()
            return (self.musicbrainz_status().startswith("**Ready**")
                    and all(stage_settled(status.get(name)) for name in ("enrichment", "clap_text"))
                    and status["clap_text"]["total"] > 0)

        def progress() -> str:
            status = self.indexer_status()
            return (f"{self.musicbrainz_status()} Looked up: {describe_stage(status.get('enrichment'))}."
                    f" Read: {describe_stage(status.get('clap_text'))}")

        wait_until(settled, timeout=_ENRICHMENT_TIMEOUT_S, interval=3.0, what="the library to be looked up", progress=progress)
