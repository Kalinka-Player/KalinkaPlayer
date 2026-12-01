import asyncio
import subprocess
from unittest.mock import Mock

import pytest

from kalinka_plugin_bluetooth.device_type import (
    DeviceType,
    apply_request,
    set_device_type,
)


@pytest.mark.parametrize(
    "device_type,minor",
    [(DeviceType.LOUDSPEAKERS, "20"), (DeviceType.HEADPHONES, "24")],
)
async def test_socket_client_and_helper_agree_on_controller_command(
    tmp_path, monkeypatch, device_type, minor
):
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    path = tmp_path / "helper.sock"

    async def serve(reader, writer):
        try:
            apply_request(await reader.readline())
            writer.write(b"OK\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_unix_server(serve, path):
        await set_device_type(path, "hci12", device_type)
    assert run.call_args.args == (["/usr/bin/btmgmt", "-i", "12", "class", "4", minor],)
    assert run.call_args.kwargs["input"] == b""


@pytest.mark.parametrize(
    "request_line",
    [
        b"hci0 0414\n",
        b"hci1 Other\n",
        b"hci65535 Headphones\n",
        b"--index=3 Loudspeakers\n",
        b"hci1 Headphones extra\n",
    ],
)
def test_helper_rejects_invalid_commands(monkeypatch, request_line):
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ValueError):
        apply_request(request_line)
    run.assert_not_called()
