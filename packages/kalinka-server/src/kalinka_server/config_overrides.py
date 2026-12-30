"""User configuration overrides.

A single JSON file holds only the values the user has explicitly set.
Plugin and credential settings share an encrypted record. In memory they are
keyed by the same dotted paths the ``/server/config`` PUT endpoint
accepts (``base_config.*``, ``input_modules.<name>.*``,
``devices.<name>.*``). Everything not in this file falls back to the
code defaults, so default-value changes ship cleanly with a new release.

Loaded once at startup and rewritten whenever the PUT endpoint mutates
state. Atomic-write via tempfile + ``os.replace`` so a crash mid-write
cannot leave a half-written file in place.
"""

import enum
import json
import logging
import os
import stat
import tempfile
import types
from pathlib import Path
from time import monotonic
from typing import (
    Annotated,
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    MutableMapping,
    Union,
    get_args,
    get_origin,
)

from kalinka_plugin_sdk.module_config import ModuleConfig
from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo

from .device_secrets import DeviceKeyError, ENVELOPE, seal, sync_directory, unseal

logger = logging.getLogger(__name__.split(".")[-1])


def coerce_field_value(owner: BaseModel, field: str, value: Any) -> Any:
    """``value`` as the declared type of ``owner.field``, constraints and all.

    A plain setattr would silently store a type-invalid value (e.g.
    port="abc") as the wrong type and blow it up later in unrelated code.
    Coercion also normalises JSON-decoded values ("9001" -> 9001), which is
    what every value arriving from the overrides file or the config PUT has
    been through.

    @note The bounds declared with ``Field(ge=..., max_length=...)`` and a
        union's discriminator live beside the annotation rather than in it,
        so they are put back before validating — no config model sets
        ``validate_assignment``, which makes this the only thing standing
        between a PUT and an out-of-range value on the live configuration.
    @note A part written without its discriminator takes the shape its field
        defaults to (:func:`with_default_variants`).

    @raise pydantic.ValidationError If the value is not that type and
        cannot be made into it.
    """
    fields = getattr(type(owner), "model_fields", None)
    if fields is None or field not in fields:
        return value
    info = fields[field]
    if info.annotation is None:
        return value
    metadata = list(info.metadata)
    if info.discriminator is not None:
        metadata.append(Field(discriminator=info.discriminator))
    declared = (
        Annotated[tuple([info.annotation, *metadata])]
        if metadata
        else info.annotation
    )
    return TypeAdapter(declared).validate_python(
        with_default_variants(info.annotation, value, info)
    )


def discriminator_of(annotation: Any, field: FieldInfo | None = None) -> str | None:
    """The field that tells the shapes of a union apart, where one is declared
    — on the field, or on the ``Annotated`` union a list holds."""
    declared = getattr(field, "discriminator", None)
    if isinstance(declared, str):
        return declared
    if get_origin(annotation) is Annotated:
        for meta in get_args(annotation)[1:]:
            declared = getattr(meta, "discriminator", None)
            if isinstance(declared, str):
                return declared
    return None


def default_variant(field: FieldInfo, discriminator: str) -> Any:
    """The shape a part declared by ``field`` takes while its discriminator is
    unset: the one its default holds, or None where it has no default."""
    try:
        default = field.get_default(call_default_factory=True)
    except ValueError:
        return None
    return getattr(default, discriminator, None)


def with_default_variants(
    annotation: Any, value: Any, field: FieldInfo | None = None
) -> Any:
    """``value`` with each part whose discriminator is left out or null given
    the shape its field defaults to.

    The schema tells a client that is the shape such a part takes
    (``GroupSpec.default``), so a client may leave the discriminator out,
    which validation alone would refuse. Only where a default is declared:
    an entry of a list has none, and still has to say what it is.

    @note Never changes ``value`` itself: what the client sent is read again
        after the write, to see which credentials it left out.
    """
    if isinstance(value, list):
        item = _list_item(annotation)
        if item is None:
            return value
        return [with_default_variants(item, v) for v in value]
    if not isinstance(value, dict):
        return value
    discriminator = discriminator_of(annotation, field)
    if (
        discriminator is not None
        and value.get(discriminator) is None
        and field is not None
    ):
        default = default_variant(field, discriminator)
        if default is not None:
            value = {**value, discriminator: default}
    model = _shape_named(annotation, discriminator, value)
    if model is None:
        return value
    fields = model.model_fields
    return {
        name: (
            with_default_variants(fields[name].annotation, v, fields[name])
            if name in fields
            else v
        )
        for name, v in value.items()
    }


def _list_item(annotation: Any) -> Any:
    """What a list ``annotation`` holds, still wrapped as declared, or None
    for anything but a list."""
    while get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]
    if get_origin(annotation) is not list:
        return None
    return get_args(annotation)[0]


def _shape_named(
    annotation: Any, discriminator: str | None, value: Mapping[str, Any]
) -> type[BaseModel] | None:
    """The model ``value`` is written as: the one its discriminator names, or
    the only one ``annotation`` can hold."""
    shapes = _shapes(annotation)
    if discriminator is None:
        return shapes[0] if len(shapes) == 1 else None
    named = value.get(discriminator)
    for shape in shapes:
        tag = shape.model_fields.get(discriminator)
        if tag is not None and named in get_args(tag.annotation):
            return shape
    return None


def _shapes(annotation: Any) -> tuple[type[BaseModel], ...]:
    """The models one value of ``annotation`` can be, through ``Optional``,
    unions and ``Annotated`` but never into a container."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return (annotation,)
    origin = get_origin(annotation)
    if origin is Annotated:
        return _shapes(get_args(annotation)[0])
    if origin in (Union, types.UnionType):
        return tuple(shape for arg in get_args(annotation) for shape in _shapes(arg))
    return ()


def describe_failure(exc: Exception) -> str:
    """Why a value could not be stored, in words that never quote the value.

    A ValidationError's own text does quote it, and the value may be a
    credential.
    """
    if isinstance(exc, ValidationError):
        return "; ".join(e["msg"] for e in exc.errors(include_input=False))
    return str(exc)


def set_by_path(model: BaseModel, attrs: List[str], value: Any) -> None:
    """Write ``value`` at a dotted path, as the declared type of the field it
    lands on.

    @raise pydantic.ValidationError If the value is not that type.
    @raise AttributeError If a component of the path names no attribute.
    @raise ValueError If the last component names no field on the model it
        lands on — which is what pydantic raises for that, not
        ``AttributeError``.
    """
    current: Any = model
    for part in attrs[:-1]:
        current = getattr(current, part)
    field = attrs[-1]
    setattr(current, field, coerce_field_value(current, field, value))


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict:
    # Migration must not silently discard an earlier value with the same name.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate configuration field.")
    return fields


def read_settings(path: Path) -> dict:
    """Only an absent file means defaults. Preserve unreadable settings for recovery."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise DeviceKeyError("Expected a regular configuration file.")
            data = json.load(f, object_pairs_hook=_unique_fields)
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError):
        raise DeviceKeyError("Invalid configuration file.") from None
    if not isinstance(data, dict):
        raise DeviceKeyError("Invalid configuration file.")
    return data


def load_overrides(path: str) -> Dict[str, Any]:
    """Migrate legacy settings only after the whole file has been read successfully."""
    config = Path(path)
    stored = read_settings(config)
    values, migrate = unseal(config, stored)
    if migrate:
        save_overrides(path, values)
    return values


def encode_settings(config: Path, overrides: Mapping[str, Any], *, create: bool) -> bytes:
    """Serialize overrides under the destination installation's key."""
    sealed = seal(config, overrides, create=create)
    return json.dumps(sealed, indent=2, sort_keys=True, allow_nan=False).encode()


def save_overrides(path: str, overrides: Mapping[str, Any]) -> None:
    """Atomically rewrite the configuration, refusing to replace unreadable secrets."""
    started = monotonic()
    config = Path(path)
    stage = "preparation"
    tmp_path = None
    try:
        config.parent.mkdir(parents=True, exist_ok=True)
        previous = read_settings(config)
        if ENVELOPE in previous:
            unseal(config, previous)
        data = encode_settings(config, overrides, create=ENVELOPE not in previous)
        stage = "temporary file write"
        fd, tmp_path = tempfile.mkstemp(
            prefix=".overrides-", suffix=".tmp", dir=config.parent
        )
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            written = monotonic()
            stage = "file sync"
            os.fsync(f.fileno())
            synced = monotonic()
        stage = "replace"
        os.replace(tmp_path, config)
    except BaseException:
        logger.warning(
            "Settings write failed during %s after %.1f ms",
            stage,
            (monotonic() - started) * 1000,
        )
        if tmp_path is not None:
            Path(tmp_path).unlink(missing_ok=True)
        raise
    replaced = monotonic()
    try:
        sync_directory(config.parent)
    except OSError:
        # The rename is visible already. Keep the running configuration in sync.
        logger.warning(
            "Settings saved, but the directory could not be synced after %.1f ms",
            (monotonic() - replaced) * 1000,
        )
    finished = monotonic()
    log = logger.warning if finished - started >= 0.25 else logger.debug
    log(
        "Settings write took %.1f ms (prepare and write %.1f ms, file sync %.1f ms, "
        "replace %.1f ms, directory sync %.1f ms)",
        (finished - started) * 1000,
        (written - started) * 1000,
        (synced - written) * 1000,
        (replaced - synced) * 1000,
        (finished - replaced) * 1000,
    )


def store_override(
    overrides: MutableMapping[str, Any], key: str, value: Any
) -> None:
    """Keep ``value`` at ``key``, and nothing kept beneath it: a whole value
    supersedes its parts, and a part applied after it would undo it."""
    for stale in [k for k in overrides if k.startswith(f"{key}.")]:
        del overrides[stale]
    overrides[key] = value


def reconcile_config(config: ModuleConfig, written: Iterable[str]) -> Dict[str, Any]:
    """Let a plugin's configuration bring its dependent fields back in line
    after ``written`` were set (``ModuleConfig.reconcile``).

    @return Each top-level field that changed, as the overrides file keeps
        it, for the caller to keep alongside what was written.
    """
    before = _top_level_values(config)
    config.reconcile(frozenset(written))
    return {
        name: value
        for name, value in _top_level_values(config).items()
        if value != before[name]
    }


def _top_level_values(model: BaseModel) -> Dict[str, Any]:
    return {
        name: to_override_value(getattr(model, name))
        for name in type(model).model_fields
    }


def _read_path(model: BaseModel, attrs: List[str]) -> Any:
    current: Any = model
    for part in attrs:
        current = getattr(current, part)
    return current


def to_override_value(value: Any) -> Any:
    """``value`` as the overrides file stores it: plain JSON, an enum as its
    token and a model as its fields."""
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, (list, tuple)):
        return [to_override_value(v) for v in value]
    if isinstance(value, dict):
        return {k: to_override_value(v) for k, v in value.items()}
    return value


def models_in(annotation: Any) -> tuple[type[BaseModel], ...]:
    """Every model class an annotation can hold, through ``Optional``,
    unions, ``Annotated`` and containers."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return (annotation,)
    found: list[type[BaseModel]] = []
    for arg in get_args(annotation):
        for model in models_in(arg):
            if model not in found:
                found.append(model)
    return tuple(found)


def is_record_list(annotation: Any) -> bool:
    """Whether a field is a list of models rather than of plain values."""
    return get_origin(annotation) is list and bool(models_in(annotation))


def model_from_annotation(annotation: Any) -> type[BaseModel] | None:
    """Resolve a field annotation to its BaseModel class, unwrapping
    Optional/Union (e.g. ``SubModel | None`` → ``SubModel``). None if the
    annotation isn't (or doesn't wrap) a BaseModel."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    for arg in get_args(annotation):
        if isinstance(arg, type) and issubclass(arg, BaseModel):
            return arg
    return None


def field_info(model_cls: type[BaseModel], attrs: List[str]) -> FieldInfo | None:
    """The declaration of the field at dotted ``attrs`` on ``model_cls``, or
    None when the path names no field. Walks nested pydantic models
    (including Optional ones) so ``sub.flag`` works too."""
    cls: Any = model_cls
    info = None
    for part in attrs:
        fields = getattr(cls, "model_fields", None)
        if not fields or part not in fields:
            return None
        info = fields[part]
        cls = model_from_annotation(info.annotation)
    return info


def is_one_shot_field(model_cls: type[BaseModel], attrs: List[str]) -> bool:
    """True if the field at dotted ``attrs`` on ``model_cls`` is declared a
    one-shot trigger via ``json_schema_extra={"one_shot": True}``.

    A one-shot field is a "do X once" toggle: set via the normal config PUT,
    acted on a single time when the plugin is next set up, then reset by the
    framework.
    """
    info = field_info(model_cls, attrs)
    if info is None:
        return False
    extra = info.json_schema_extra
    return isinstance(extra, dict) and bool(extra.get("one_shot"))


def is_immediate_action_field(model_cls: type[BaseModel], attrs: List[str]) -> bool:
    """Whether a one-shot field is consumed on save instead of at setup."""
    info = field_info(model_cls, attrs)
    extra = info.json_schema_extra if info is not None else None
    return (
        isinstance(extra, dict)
        and bool(extra.get("one_shot"))
        and bool(extra.get("apply_immediately"))
    )


def find_one_shot_overrides(
    model_cls: type[BaseModel],
    prefix: str,
    config: BaseModel,
    overrides: Mapping[str, Any],
) -> List[str]:
    """Return the override keys under ``prefix`` that target a one-shot field
    and are currently *armed* — i.e. their value on ``config`` differs from
    the field's default.

    Pure (no mutation): the caller resets these persist-first before the
    plugin acts, so an armed trigger fires at most once and never repeats on
    the following boot.
    """
    default = model_cls()
    armed: List[str] = []
    for key in overrides:
        if not key.startswith(prefix):
            continue
        attrs = key[len(prefix):].split(".")
        if not is_one_shot_field(model_cls, attrs):
            continue
        try:
            if _read_path(config, attrs) != _read_path(default, attrs):
                armed.append(key)
        except (AttributeError, IndexError, TypeError):
            continue
    return armed


def apply_overrides_with_prefix(
    model: BaseModel,
    overrides: Mapping[str, Any],
    prefix: str,
) -> None:
    """Apply every override whose key starts with ``prefix`` to ``model``.

    Invalid paths or values are logged and skipped — the overrides file
    can outlive schema renames, and we'd rather start with the wrong
    value missing than refuse to boot.
    """
    for key, value in overrides.items():
        if not key.startswith(prefix):
            continue
        suffix = key[len(prefix):]
        if not suffix:
            continue
        attrs = suffix.split(".")
        try:
            set_by_path(model, attrs, value)
        except (AttributeError, IndexError, TypeError, ValueError) as exc:
            logger.warning(
                "Ignoring override '%s' (cannot apply): %s",
                key,
                describe_failure(exc),
            )
