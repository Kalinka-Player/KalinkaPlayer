"""Per-renderer selection, volume ownership, ReplayGain policy and transcoding, and
a copy of the local renderer's own settings.

Deliberately not part of the config-overrides file. Entries are keyed by
renderer ids that appear and vanish at runtime, so they would churn the config
schema; writes must take effect immediately, without a ``schema_version``
handshake or a module restart; and these policies belong to individual renderers.
The same reasoning already keeps renderer settings out of ``/server/config``
(see :mod:`renderer_config`).

The copy is here because this file is in a full backup and the renderer's own
state directory is not (see :mod:`local_renderer_settings`).

A store built without a path keeps everything in memory.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass
from typing import Any, Optional

from .transcoding_settings import TranscodingSettings

logger = logging.getLogger(__name__.split(".")[-1])

REPLAYGAIN_MODES = ("disabled", "album", "track")


@dataclass(frozen=True)
class RendererSettingsCopy:
    """A renderer's settings as this Core last read them, in the renderer's order."""

    renderer_id: str
    settings: tuple[tuple[str, str], ...]
    card_model: Optional[str] = None


class RendererPreferences:
    def __init__(self, path: Optional[str] = None):
        self._path = path
        self._selected_renderer_id: Optional[str] = None
        self._selected_renderer_name: Optional[str] = None
        self._renderers: dict[str, dict[str, Any]] = {}
        self._local_renderer: Optional[RendererSettingsCopy] = None
        if path:
            self._load()

    # ---------------------------------------------------------------- reading
    @property
    def selected_renderer_id(self) -> Optional[str]:
        return self._selected_renderer_id

    @property
    def selected_renderer_name(self) -> Optional[str]:
        """What the selected renderer last called itself; None if never heard."""
        return self._selected_renderer_name

    def volume_control(self, renderer_id: str) -> Optional[str]:
        """Plugin id of the module that owns this renderer's volume, or None
        when the renderer controls its own."""
        return self._renderers.get(renderer_id, {}).get("volume_control")

    @property
    def local_renderer(self) -> Optional[RendererSettingsCopy]:
        """The settings last read from the renderer on this machine."""
        return self._local_renderer

    def to_dict(self) -> dict:
        data: dict[str, Any] = {
            "selected_renderer_id": self._selected_renderer_id,
            "selected_renderer_name": self._selected_renderer_name,
            "renderers": {k: dict(v) for k, v in self._renderers.items()},
        }
        if self._local_renderer is not None:
            # Pairs: sort_keys would reorder an object, and order matters to a renderer.
            data["local_renderer"] = {
                "renderer_id": self._local_renderer.renderer_id,
                "settings": [list(pair) for pair in self._local_renderer.settings],
            }
            if self._local_renderer.card_model:
                data["local_renderer"]["card_model"] = self._local_renderer.card_model
        return data

    def replaygain(self, renderer_id: str) -> str:
        value = self._renderers.get(renderer_id, {}).get("replaygain", "disabled")
        return value if value in REPLAYGAIN_MODES else "disabled"

    def set_replaygain(self, renderer_id: str, mode: str) -> None:
        if mode not in REPLAYGAIN_MODES:
            raise ValueError("ReplayGain must be disabled, album or track")
        if self.replaygain(renderer_id) != mode:
            self._renderers.setdefault(renderer_id, {})["replaygain"] = mode
            self._save()

    def transcoding(self, renderer_id: str) -> TranscodingSettings:
        saved = self._renderers.get(renderer_id, {}).get("transcoding")
        return TranscodingSettings.from_saved(saved if isinstance(saved, dict) else {})

    # ---------------------------------------------------------------- writing
    def set_selected(
        self, renderer_id: Optional[str], name: Optional[str] = None
    ) -> None:
        if renderer_id is None:
            name = None
        if (renderer_id, name) == (
            self._selected_renderer_id,
            self._selected_renderer_name,
        ):
            return
        self._selected_renderer_id = renderer_id
        self._selected_renderer_name = name
        self._save()

    def set_volume_control(self, renderer_id: str, module: Optional[str]) -> None:
        if self.volume_control(renderer_id) == module:
            return
        self._put(renderer_id, "volume_control", module)

    def set_transcoding(self, renderer_id: str, settings: TranscodingSettings) -> None:
        if self.transcoding(renderer_id) != settings:
            self._put(renderer_id, "transcoding", settings.to_saved() or None)

    def dsd_carried_over(self, renderer_id: str) -> bool:
        return self._renderers.get(renderer_id, {}).get("dsd_carried_over") is True

    def carry_over_dsd(self, renderer_id: str, settings: TranscodingSettings) -> None:
        """Set ``settings``, and never carry any over for this renderer again."""
        self.set_transcoding(renderer_id, settings)
        self._put(renderer_id, "dsd_carried_over", True)

    def _put(self, renderer_id: str, key: str, value: Any) -> None:
        """None removes the key."""
        entry = self._renderers.setdefault(renderer_id, {})
        if value is None:
            entry.pop(key, None)
        else:
            entry[key] = value
        if not entry:
            del self._renderers[renderer_id]
        self._save()

    def set_local_renderer(self, copy: RendererSettingsCopy) -> None:
        if copy == self._local_renderer:
            return
        self._local_renderer = copy
        self._save()

    # -------------------------------------------------------------- on disk
    def _load(self) -> None:
        assert self._path is not None
        try:
            with open(self._path, "r") as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(
                "Cannot read renderer preferences %s: %s. Starting empty.",
                self._path,
                exc,
            )
            return
        if not isinstance(data, dict):
            logger.warning("Ignoring malformed renderer preferences %s", self._path)
            return
        selected = data.get("selected_renderer_id")
        self._selected_renderer_id = selected if isinstance(selected, str) else None
        name = data.get("selected_renderer_name")
        self._selected_renderer_name = (
            name if isinstance(name, str) and self._selected_renderer_id else None
        )
        renderers = data.get("renderers")
        if isinstance(renderers, dict):
            self._renderers = {
                key: dict(value)
                for key, value in renderers.items()
                if isinstance(key, str) and isinstance(value, dict)
            }
        if "local_renderer" in data:
            self._local_renderer = _settings_copy(data["local_renderer"])
            if self._local_renderer is None:
                logger.warning(
                    "Ignoring the malformed local renderer settings in %s", self._path
                )

    def _save(self) -> None:
        if not self._path:
            return
        state_dir = os.path.dirname(self._path)
        if state_dir:
            os.makedirs(state_dir, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix=".renderers-", suffix=".tmp", dir=state_dir or "."
        )
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(self.to_dict(), f, indent=2, sort_keys=True)
            os.replace(tmp_path, self._path)
        except OSError as exc:
            logger.error("Failed to persist renderer preferences: %s", exc)
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _settings_copy(data: Any) -> Optional[RendererSettingsCopy]:
    if not isinstance(data, dict):
        return None
    renderer_id, settings = data.get("renderer_id"), data.get("settings")
    if not isinstance(renderer_id, str) or not isinstance(settings, list):
        return None
    if not all(
        isinstance(pair, list)
        and len(pair) == 2
        and all(isinstance(part, str) for part in pair)
        for pair in settings
    ):
        return None
    model = data.get("card_model")
    return RendererSettingsCopy(
        renderer_id,
        tuple((p, v) for p, v in settings),
        model if isinstance(model, str) else None,
    )
