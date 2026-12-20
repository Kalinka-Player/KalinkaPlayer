"""The local renderer's settings: copied while it runs, restored to the renderer
a reinstall puts in its place, and never anyone else's."""

import asyncio
import io
import logging
import os

import pytest

from kalinka_server.local_renderer_settings import (
    NEVER_RESTORED,
    LocalRendererSettings,
    restorable,
)
from kalinka_server.renderer_core_settings import DEVICE_MODULE_PATH, REPLAYGAIN_PATH
from kalinka_server.renderer_prefs import RendererPreferences, RendererSettingsCopy
from kalinka_server.renderer_proto import renderer_pb2 as pb
from kalinka_server.renderer_registry import RendererRegistry, RendererUnavailable

OLD = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
NEW = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
DEFAULTS = {
    "output.device": "default",
    "output.dsd_mode": "auto",
    "output.volume_mode": "auto",
    "output.session_start_volume_ceiling_percent": "30",
    "dsp.enabled": "false",
}
TUNED = {
    "output.device": "hw:CARD=DAC,DEV=0",
    "output.dsd_mode": "native",
    "output.volume_mode": "fixed",
    "output.session_start_volume_ceiling_percent": "90",
    "dsp.enabled": "true",
}
RESTORED = {
    "output.device": "hw:CARD=DAC,DEV=0",
    "output.dsd_mode": "native",
    "dsp.enabled": "true",
}


def _field(path, value, default, **extra) -> dict:
    return {"path": path, "value": value, "default": default, "type": "string", **extra}


def _snapshot(values: dict) -> dict:
    return {
        "sections": [
            {
                "path": "output",
                "fields": [
                    _field(path, values[path], default)
                    for path, default in DEFAULTS.items()
                ],
            }
        ]
    }


class Page:
    """Renderers' settings pages, as the Core's routes read and write them."""

    def __init__(self):
        self.values: dict[str, dict] = {}
        self.writes: list[tuple[str, dict]] = []
        self.refuse: set[str] = set()
        self.failures: list[Exception] = []

    async def read(self, renderer_id: str) -> dict:
        return _snapshot(self.values[renderer_id])

    async def write(self, renderer_id: str, changes) -> dict:
        self.writes.append((renderer_id, dict(changes)))
        if self.failures:
            raise self.failures.pop(0)
        outcomes = []
        for path, value in changes.items():
            applied = path not in self.refuse
            if applied:
                self.values[renderer_id][path] = value
            outcomes.append(
                {
                    "path": path,
                    "applied": applied,
                    "value": self.values[renderer_id][path],
                    "error": "" if applied else "not one of the offered options",
                }
            )
        return {"outcomes": outcomes}


@pytest.fixture
def prefs(tmp_path):
    return RendererPreferences(str(tmp_path / "renderers.json"))


@pytest.fixture
def registry(prefs):
    return RendererRegistry(offline_timeout_s=0.05, prefs=prefs)


@pytest.fixture
def page():
    return Page()


@pytest.fixture
async def settings(registry, prefs, page):
    synced = LocalRendererSettings(registry, prefs, page.read, page.write)
    yield synced
    await synced.shutdown()


def _connect(
    registry,
    page,
    renderer_id,
    values=None,
    *,
    kind="native",
    local=True,
    compatible=True,
):
    page.values[renderer_id] = dict(values or DEFAULTS)
    session = object()
    registry.register(
        renderer_id=renderer_id,
        instance_id="inst",
        friendly_name=f"Renderer {renderer_id[:4]}",
        software_version="0.21.0",
        kind=kind,
        platform={"os": "linux"},
        session=session,
        local=local,
        compatible=compatible,
    )
    return session


async def _settle():
    current = asyncio.current_task()
    pending = [t for t in asyncio.all_tasks() if t is not current]
    await asyncio.wait_for(asyncio.gather(*pending), timeout=5)


def test_only_settings_someone_changed_and_could_set_again_are_copied():
    snapshot = {
        "sections": [
            {
                "fields": [
                    _field("output.device", "hw:1", "default"),
                    _field("output.dsd_mode", "auto", "auto"),
                    _field("output.latency_ms", "200", "160", read_only=True),
                    _field("dsp.reset", "", "", type="trigger"),
                    _field("renderer.name", "Study", "Kalinka Renderer on box"),
                ]
            },
            {
                "path": "core.output",
                "fields": [_field(REPLAYGAIN_PATH, "album", "disabled", type="enum")],
            },
        ]
    }
    assert restorable(snapshot) == (
        ("output.device", "hw:1"),
        ("renderer.name", "Study"),
        (REPLAYGAIN_PATH, "album"),
    )


def test_volume_control_is_never_copied():
    snapshot = {
        "sections": [
            {
                "fields": [
                    _field("output.volume_mode", "fixed", "auto"),
                    _field("output.session_start_volume_ceiling_percent", "100", "30"),
                    _field(DEVICE_MODULE_PATH, "musiccast", ""),
                ]
            }
        ]
    }
    assert restorable(snapshot) == ()
    assert {
        "output.volume_mode",
        "output.session_start_volume_ceiling_percent",
        DEVICE_MODULE_PATH,
    } <= NEVER_RESTORED


async def test_the_local_renderers_settings_are_copied_when_it_is_ready(
    registry, prefs, page, settings
):
    _connect(registry, page, OLD, TUNED)
    settings.ready(OLD)
    await _settle()

    assert prefs.local_renderer == RendererSettingsCopy(OLD, tuple(RESTORED.items()))
    assert page.writes == []


@pytest.mark.parametrize(
    "record",
    [{"local": False}, {"kind": "web"}, {"compatible": False}],
    ids=["elsewhere", "browser", "incompatible"],
)
async def test_other_renderers_are_neither_read_nor_written(
    registry, prefs, page, settings, record
):
    prefs.set_local_renderer(RendererSettingsCopy(OLD, tuple(RESTORED.items())))
    _connect(registry, page, NEW, **record)
    settings.ready(NEW)
    settings.changed(NEW)
    await _settle()

    assert page.writes == []
    assert prefs.local_renderer.renderer_id == OLD


async def test_an_offline_renderer_is_not_asked(registry, prefs, page, settings):
    session = _connect(registry, page, OLD, TUNED)
    registry.disconnect(OLD, session, clean=False)

    async def unreachable(renderer_id):
        raise AssertionError("an offline renderer was asked for its settings")

    page.read = unreachable
    settings.changed(OLD)
    await _settle()
    assert prefs.local_renderer is None
    await registry.shutdown()


async def test_a_replacement_gets_the_copy_and_takes_over_the_selection(
    registry, prefs, page, settings
):
    _connect(registry, page, OLD, TUNED)
    settings.ready(OLD)
    await _settle()
    registry.select(OLD)
    registry.disconnect(OLD, registry.get(OLD).session, clean=True)

    _connect(registry, page, NEW)
    settings.ready(NEW)
    await _settle()

    assert page.writes == [(NEW, RESTORED)]
    assert page.values[NEW]["output.volume_mode"] == "auto"
    assert prefs.local_renderer == RendererSettingsCopy(NEW, tuple(RESTORED.items()))
    assert registry.selected_id == NEW
    assert registry.get(OLD) is None


async def test_a_selection_of_another_renderer_stays(registry, prefs, page, settings):
    prefs.set_local_renderer(RendererSettingsCopy(OLD, tuple(RESTORED.items())))
    _connect(registry, page, "living-room", local=False)
    registry.select("living-room")

    _connect(registry, page, NEW)
    settings.ready(NEW)
    await _settle()

    assert page.writes == [(NEW, RESTORED)]
    assert registry.selected_id == "living-room"


async def test_volume_control_in_an_older_copy_is_not_restored(
    registry, prefs, page, settings
):
    prefs.set_local_renderer(RendererSettingsCopy(OLD, tuple(TUNED.items())))
    _connect(registry, page, NEW)
    settings.ready(NEW)
    await _settle()

    assert page.writes == [(NEW, RESTORED)]


async def test_the_renderer_the_copy_came_from_keeps_what_it_has(
    registry, prefs, page, settings
):
    prefs.set_local_renderer(RendererSettingsCopy(OLD, tuple(RESTORED.items())))
    _connect(registry, page, OLD)
    settings.ready(OLD)
    await _settle()

    assert page.writes == []
    assert prefs.local_renderer == RendererSettingsCopy(OLD, ())


async def test_a_second_renderer_here_is_not_given_one_still_connected(
    registry, prefs, page, settings
):
    _connect(registry, page, OLD, TUNED)
    settings.ready(OLD)
    await _settle()

    _connect(registry, page, NEW)
    settings.ready(NEW)
    await _settle()

    assert page.writes == []
    assert prefs.local_renderer.renderer_id == NEW


@pytest.mark.parametrize(
    "failure",
    [asyncio.TimeoutError(), RendererUnavailable("Renderer bbbb is not connected")],
)
async def test_a_failed_restore_is_tried_again_next_time(
    registry, prefs, page, settings, failure, caplog
):
    copy = RendererSettingsCopy(OLD, tuple(RESTORED.items()))
    prefs.set_local_renderer(copy)
    _connect(registry, page, NEW)
    page.failures.append(failure)

    with caplog.at_level(logging.WARNING):
        settings.ready(NEW)
        await _settle()
    assert prefs.local_renderer == copy
    assert "not synced" in caplog.text

    settings.ready(NEW)
    await _settle()
    assert RESTORED.items() <= page.values[NEW].items()
    assert prefs.local_renderer.renderer_id == NEW


async def test_a_setting_the_replacement_refuses_is_reported_and_dropped(
    registry, prefs, page, settings, caplog
):
    prefs.set_local_renderer(RendererSettingsCopy(OLD, tuple(RESTORED.items())))
    _connect(registry, page, NEW)
    page.refuse.add("output.device")

    with caplog.at_level(logging.WARNING):
        settings.ready(NEW)
        await _settle()

    assert "kept output.device: not one of the offered options" in caplog.text
    assert dict(prefs.local_renderer.settings) == {
        "output.dsd_mode": "native",
        "dsp.enabled": "true",
    }


async def test_a_change_refreshes_the_copy_without_restoring_it(
    registry, prefs, page, settings
):
    prefs.set_local_renderer(RendererSettingsCopy(OLD, tuple(RESTORED.items())))
    _connect(registry, page, NEW, DEFAULTS | {"dsp.enabled": "true"})
    settings.changed(NEW)
    await _settle()

    assert page.writes == []
    assert prefs.local_renderer == RendererSettingsCopy(NEW, (("dsp.enabled", "true"),))


async def test_shutdown_cancels_work_in_flight(registry, prefs, page):
    started, never = asyncio.Event(), asyncio.Event()

    async def slow(renderer_id):
        started.set()
        await never.wait()

    synced = LocalRendererSettings(registry, prefs, slow, page.write)
    _connect(registry, page, OLD, TUNED)
    synced.ready(OLD)
    await started.wait()

    await asyncio.wait_for(synced.shutdown(), timeout=1)
    assert prefs.local_renderer is None


class FakeRenderer:
    """A renderer on this machine that keeps its settings as the real one does."""

    def __init__(self, configs, renderer_id: str, values: dict):
        self.configs = configs
        self.renderer_id = renderer_id
        self.values = dict(values)
        self.updates: list[dict] = []
        self._message_id = 0

    def connect(self, registry) -> None:
        registry.register(
            renderer_id=self.renderer_id,
            instance_id="inst",
            friendly_name="Study",
            software_version="0.21.0",
            kind="native",
            platform={"os": "linux"},
            session=self,
            local=True,
        )

    def next_message_id(self) -> int:
        self._message_id += 1
        return self._message_id

    async def send_config_request(self, message_id: int) -> None:
        snapshot = pb.ConfigSnapshot()
        section = snapshot.sections.add()
        section.path = "output"
        for path, default in DEFAULTS.items():
            field = section.fields.add()
            field.path = path
            field.type = pb.CONFIG_FIELD_TYPE_STRING
            field.value = self.values[path]
            field.default_value = default
        self.configs.handle_reply(self.renderer_id, self, message_id, snapshot)

    async def send_config_update(self, message_id: int, changes: dict) -> None:
        self.updates.append(dict(changes))
        result = pb.ConfigResult()
        for path, value in changes.items():
            self.values[path] = value
            outcome = result.outcomes.add()
            outcome.path = path
            outcome.applied = True
            outcome.value = value
        self.configs.handle_reply(self.renderer_id, self, message_id, result)

    async def replace(self) -> None:
        pass


async def _eventually(predicate) -> None:
    for _ in range(500):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


async def test_a_full_backup_brings_the_settings_to_a_reflashed_box(
    monkeypatch, tmp_path
):
    from kalinka_server import server
    from kalinka_server.backup.archive import Reader
    from kalinka_server.backup.storage import Installation
    from kalinka_server.config_model import KalinkaConfig
    from kalinka_server.config_overrides import save_overrides
    from tests.app_harness import isolate_app, running

    key = os.urandom(32)

    async def boot(box):
        box.config.parent.mkdir(parents=True, exist_ok=True)
        box.state.mkdir(parents=True, exist_ok=True)
        isolate_app(monkeypatch, box.root)
        return await server.create_app(
            str(box.root / "overrides.json"), KalinkaConfig(), {}
        )

    old_box = Installation(tmp_path / "old")
    app = await boot(old_box)
    old = FakeRenderer(app.state.renderer_configs, OLD, TUNED)
    async with running(app):
        old.connect(app.state.renderer_registry)
        app.state.renderer_registry.select(OLD)
        app.state.local_renderer.ready(OLD)
        saved = str(old_box.state / "renderers.json")
        await _eventually(lambda: RendererPreferences(saved).local_renderer is not None)

    save_overrides(str(old_box.config), {})
    archive = io.BytesIO()
    with old_box.exclusive():
        old_box.create(archive, key)

    new_box = Installation(tmp_path / "new")
    new_box.config.parent.mkdir(parents=True)
    new_box.state.mkdir(parents=True)
    with new_box.exclusive():
        new_box.restore(Reader(io.BytesIO(archive.getvalue()), key))

    app = await boot(new_box)
    new = FakeRenderer(app.state.renderer_configs, NEW, DEFAULTS)
    async with running(app):
        new.connect(app.state.renderer_registry)
        app.state.local_renderer.ready(NEW)
        await _eventually(lambda: app.state.renderer_registry.selected_id == NEW)

    assert new.updates == [RESTORED]
    assert new.values["output.volume_mode"] == "auto"
    assert new.values["output.session_start_volume_ceiling_percent"] == "30"
