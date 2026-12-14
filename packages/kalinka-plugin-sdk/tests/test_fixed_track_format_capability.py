from kalinka_plugin_sdk.inputmodule import InputModule, ModuleCapability
from kalinka_plugin_sdk.track_format import FIELDS, track_format


class _Plain(InputModule):
    def module_name(self) -> str:
        return "plain"


def test_a_module_promises_nothing_of_its_format_unless_it_says_so():
    assert ModuleCapability.FIXED_TRACK_FORMAT not in _Plain().capabilities()


def test_the_capability_is_named_as_clients_read_it():
    assert ModuleCapability.FIXED_TRACK_FORMAT.value == "fixed_track_format"


def test_the_format_fields_are_the_ones_the_helper_fills():
    assert set(FIELDS) == set(track_format())
