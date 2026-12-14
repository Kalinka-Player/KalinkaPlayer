"""What a kept track keeps of its format.

A queue or a collection keeps a track as it was when it was added, and no
module is asked again. A format that follows a module's settings, as a
streaming service's quality does, would go on being shown there after the
setting changed. So a kept track keeps its format only where its module says
the format is the track's own, as a file's is.
"""

from typing import Callable, Dict, List, Optional, Sequence

from kalinka_plugin_sdk.datamodel import Track
from kalinka_plugin_sdk.inputmodule import InputModule, ModuleCapability
from kalinka_plugin_sdk.track_format import FIELDS

from .module_capabilities import capabilities_of

_NO_FORMAT = dict.fromkeys(FIELDS)


def format_is_fixed(module: Optional[InputModule]) -> bool:
    """Whether the format a module's tracks state is each track's own.

    @param module The module that owns a track, or None where none is set up.
    @return True only where the module reports ``FIXED_TRACK_FORMAT``.
    """
    return (
        module is not None
        and ModuleCapability.FIXED_TRACK_FORMAT.value in capabilities_of(module)
    )


def as_kept(
    tracks: Sequence[Track], is_fixed: Callable[[str], bool]
) -> List[Track]:
    """Tracks as a queue or a collection keeps them.

    @param tracks Tracks as their modules listed them.
    @param is_fixed Whether a source's format is its tracks' own, by the
        source's name. Asked once for each source among ``tracks``.
    @return The tracks in order, each without its format unless its source's
        is fixed.
    """
    fixed: Dict[str, bool] = {}
    out: List[Track] = []
    for track in tracks:
        source = track.id.source
        if source not in fixed:
            fixed[source] = is_fixed(source)
        out.append(track if fixed[source] else track.model_copy(update=_NO_FORMAT))
    return out
