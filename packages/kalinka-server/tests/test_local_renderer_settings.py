"""The local renderer's settings: copied while it runs, restored to the renderer
a reinstall puts in its place, and never anyone else's."""

import asyncio
import io
import logging
import os

import pytest

from kalinka_server import local_renderer_settings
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
    "output.direct_mode": "false",
    "output.format_change_delay_ms": "0",
    "output.reopen_on_format_change": "false",
    "output.volume_mode": "auto",
    "output.session_start_volume_ceiling_percent": "30",
    "dsp.enabled": "false",
}
CARD_SETTINGS = {
    "output.dsd_mode": "native",
    "output.direct_mode": "true",
    "output.format_change_delay_ms": "220",
    "output.reopen_on_format_change": "true",
}
TUNED = {
    "output.device": "hw:CARD=DAC,DEV=0",
    **CARD_SETTINGS,
    "output.volume_mode": "fixed",
    "output.session_start_volume_ceiling_percent": "90",
    "dsp.enabled": "true",
}
DEVICE = {"output.device": TUNED["output.device"]}
PORTABLE = {"dsp.enabled": "true"}
RESTORED = {**DEVICE, **CARD_SETTINGS, **PORTABLE}


@pytest.fixture(autouse=True)
def sound_card(tmp_path, monkeypatch):
    """A local USB card. ALSA can reuse both its index and its short id."""
    root = tmp_path / "asound"
    root.mkdir()
    monkeypatch.setattr(local_renderer_settings, "_ASOUND", root)

    def attach(index=1, name="Studio DAC", usb_id="1234:abcd"):
        (root / "cards").write_text(
            f" {index} [DAC            ]: USB-Audio - {name}\n"
            f"                      {name} at usb-machine-{index}, high speed\n"
        )
        card = root / f"card{index}"
        card.mkdir(exist_ok=True)
        (card / "usbid").write_text(f"{usb_id}\n")

    attach()
    return attach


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


async def _back_up(registry, page, settings, values=None):
    session = _connect(registry, page, OLD, values or TUNED)
    settings.ready(OLD)
    await _settle()
    registry.disconnect(OLD, session, clean=True)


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

    assert prefs.local_renderer.renderer_id == OLD
    assert prefs.local_renderer.settings == tuple(RESTORED.items())
    assert prefs.local_renderer.card_model
    stored = str(prefs.to_dict())
    assert "Studio DAC" not in stored
    assert "usb-machine" not in stored
    assert "1234:abcd" not in stored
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
    registry, prefs, page, settings, sound_card
):
    _connect(registry, page, OLD, TUNED)
    settings.ready(OLD)
    await _settle()
    registry.select(OLD)
    registry.disconnect(OLD, registry.get(OLD).session, clean=True)

    sound_card(index=3)
    _connect(registry, page, NEW)
    settings.ready(NEW)
    await _settle()

    assert page.writes == [(NEW, DEVICE), (NEW, CARD_SETTINGS | PORTABLE)]
    assert page.values[NEW]["output.volume_mode"] == "auto"
    assert prefs.local_renderer.renderer_id == NEW
    assert prefs.local_renderer.settings == tuple(RESTORED.items())
    assert registry.selected_id == NEW
    assert registry.get(OLD) is None


@pytest.mark.parametrize("mode", ["native", "dop", "pcm", "disabled"])
async def test_a_different_model_can_reuse_the_same_card_id(
    registry, prefs, page, settings, sound_card, mode
):
    await _back_up(registry, page, settings, TUNED | {"output.dsd_mode": mode})
    sound_card(name="Other DAC")
    current = DEFAULTS | {"output.device": "hw:CARD=Headphones,DEV=0"}
    _connect(registry, page, NEW, current)
    settings.ready(NEW)
    await _settle()

    expected = dict(PORTABLE)
    if mode in ("pcm", "disabled"):
        expected["output.dsd_mode"] = mode
    assert page.writes == [(NEW, expected)]
    assert page.values[NEW] == current | expected
    assert (
        dict(prefs.local_renderer.settings)["output.device"] == current["output.device"]
    )


async def test_a_reused_card_id_does_not_redirect_even_a_plain_output_selection(
    registry, page, settings, sound_card
):
    await _back_up(registry, page, settings, DEFAULTS | DEVICE | PORTABLE)
    sound_card(usb_id="5678:abcd")
    _connect(registry, page, NEW)
    settings.ready(NEW)
    await _settle()

    assert page.writes == [(NEW, PORTABLE)]


@pytest.mark.parametrize(
    ("device", "expected"),
    [
        ("default", "default"),
        ("hw:1,0", "default"),
        ("hw:CARD=1,DEV=0", "default"),
        ('plughw:CARD="1",DEV=0', "default"),
        ('hw:DEV=0,CARD="1"', "default"),
        ("pipewire", "pipewire"),
    ],
)
async def test_an_output_without_a_stable_card_cannot_carry_card_settings(
    registry, page, settings, device, expected
):
    await _back_up(registry, page, settings, TUNED | {"output.device": device})
    _connect(registry, page, NEW)
    settings.ready(NEW)
    await _settle()

    assert page.values[NEW] == DEFAULTS | PORTABLE | {"output.device": expected}


@pytest.mark.parametrize("missing", ["cards", "card1/usbid"])
async def test_an_output_with_missing_card_information_is_not_selected(
    registry, page, settings, missing
):
    await _back_up(registry, page, settings)
    (local_renderer_settings._ASOUND / missing).unlink()
    _connect(registry, page, NEW)
    settings.ready(NEW)
    await _settle()

    assert page.writes == [(NEW, PORTABLE)]
    assert page.values[NEW] == DEFAULTS | PORTABLE


@pytest.mark.parametrize(
    "device", ["hw:CARD=DACPro,DEV=0", 'hw:DEV=0,CARD="DACPro"', "plughw:DACPro,0"]
)
async def test_a_pi_sound_card_needs_no_usb_id(registry, page, settings, device):
    (local_renderer_settings._ASOUND / "cards").write_text(
        " 2 [DACPro         ]: RPi-simple - RPi DAC Pro\n"
    )
    values = TUNED | {"output.device": device, "output.dsd_mode": "dop"}
    await _back_up(registry, page, settings, values)
    _connect(registry, page, NEW)
    settings.ready(NEW)
    await _settle()

    assert page.values[NEW] == DEFAULTS | {k: values[k] for k in RESTORED}


async def test_a_selection_of_another_renderer_stays(registry, prefs, page, settings):
    prefs.set_local_renderer(RendererSettingsCopy(OLD, tuple(RESTORED.items())))
    _connect(registry, page, "living-room", local=False)
    registry.select("living-room")

    _connect(registry, page, NEW)
    settings.ready(NEW)
    await _settle()

    assert page.writes == [(NEW, PORTABLE)]
    assert registry.selected_id == "living-room"


async def test_an_older_copy_restores_neither_volume_control_nor_card_overrides(
    registry, prefs, page, settings
):
    prefs.set_local_renderer(RendererSettingsCopy(OLD, tuple(TUNED.items())))
    _connect(registry, page, NEW)
    settings.ready(NEW)
    await _settle()

    assert page.writes == [(NEW, PORTABLE)]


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
    await _back_up(registry, page, settings)
    copy = prefs.local_renderer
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
    await _back_up(registry, page, settings)
    _connect(registry, page, NEW)
    page.refuse.add("output.device")

    with caplog.at_level(logging.WARNING):
        settings.ready(NEW)
        await _settle()

    assert "kept output.device: not one of the offered options" in caplog.text
    assert page.writes == [(NEW, DEVICE), (NEW, PORTABLE)]
    assert dict(prefs.local_renderer.settings) == PORTABLE


@pytest.mark.parametrize("change", ["normalised", "switched", "unplugged"])
async def test_the_renderer_must_still_have_the_confirmed_output(
    registry, prefs, page, settings, change
):
    await _back_up(registry, page, settings)
    _connect(registry, page, NEW)

    async def select(renderer_id, changes):
        result = await page.write(renderer_id, changes)
        if "output.device" in changes:
            if change == "unplugged":
                (local_renderer_settings._ASOUND / "cards").write_text("")
            else:
                # Another controller can select a new output after the reply.
                page.values[renderer_id]["output.device"] = "default"
                if change == "normalised":
                    result["outcomes"][0]["value"] = "default"
        return result

    replacement = LocalRendererSettings(registry, prefs, page.read, select)
    replacement.ready(NEW)
    await _settle()

    assert page.writes == [(NEW, DEVICE), (NEW, PORTABLE)]
    expected = DEVICE if change == "unplugged" else {}
    assert page.values[NEW] == DEFAULTS | PORTABLE | expected


async def test_reconnect_during_selection_requires_a_fresh_match(
    registry, prefs, page, settings
):
    await _back_up(registry, page, settings)
    saved = prefs.local_renderer
    session = _connect(registry, page, NEW)

    async def reconnect(renderer_id, changes):
        result = await page.write(renderer_id, changes)
        registry.disconnect(renderer_id, session, clean=True)
        _connect(registry, page, renderer_id)
        return result

    replacement = LocalRendererSettings(registry, prefs, page.read, reconnect)
    replacement.ready(NEW)
    await _settle()
    assert page.writes == [(NEW, DEVICE)]
    assert prefs.local_renderer == saved

    settings.ready(NEW)
    await _settle()
    assert page.values[NEW] == DEFAULTS | RESTORED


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


@pytest.mark.parametrize("same_card", [True, False])
async def test_a_full_backup_brings_the_settings_to_a_reflashed_box(
    monkeypatch, tmp_path, sound_card, same_card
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

    if not same_card:
        sound_card(usb_id="5678:abcd")
    app = await boot(new_box)
    new = FakeRenderer(app.state.renderer_configs, NEW, DEFAULTS)
    async with running(app):
        new.connect(app.state.renderer_registry)
        app.state.local_renderer.ready(NEW)
        await _eventually(lambda: app.state.renderer_registry.selected_id == NEW)

    assert new.updates == (
        [DEVICE, CARD_SETTINGS | PORTABLE] if same_card else [PORTABLE]
    )
    assert new.values["output.volume_mode"] == "auto"
    assert new.values["output.session_start_volume_ceiling_percent"] == "30"
