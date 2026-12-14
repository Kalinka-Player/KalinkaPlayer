import asyncio
import logging
from typing import Optional, Literal, Union, Annotated

from fastapi import WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from starlette.websockets import WebSocketState
from kalinka_plugin_sdk.api import PlayQueueController
from kalinka_eventbus import EventBus
from kalinka_plugin_sdk.events import PlayQueueEventType


logger = logging.getLogger(__name__.split(".")[-1])


# Command Models
class PlayCommand(BaseModel):
    command: Literal["play"] = "play"
    index: Optional[int] = None


class PauseCommand(BaseModel):
    command: Literal["pause"] = "pause"
    paused: bool = True


class NextCommand(BaseModel):
    command: Literal["next"] = "next"


class PrevCommand(BaseModel):
    command: Literal["prev"] = "prev"


class StopCommand(BaseModel):
    command: Literal["stop"] = "stop"


class SeekCommand(BaseModel):
    command: Literal["seek"] = "seek"
    position_ms: int = Field(..., description="Position in milliseconds")


class SetPlaybackModeCommand(BaseModel):
    command: Literal["set_playback_mode"] = "set_playback_mode"
    shuffle: Optional[bool] = None
    repeat_single: Optional[bool] = None
    repeat_all: Optional[bool] = None


class MoveCommand(BaseModel):
    command: Literal["move"] = "move"
    from_index: int
    to_index: int


# Discriminated union of all commands
QueueCommand = Annotated[
    Union[
        PlayCommand,
        PauseCommand,
        NextCommand,
        PrevCommand,
        StopCommand,
        SeekCommand,
        SetPlaybackModeCommand,
        MoveCommand,
    ],
    Field(discriminator="command"),
]

command_adapter = TypeAdapter(QueueCommand)


def _client_left(websocket: WebSocket, error: Exception) -> bool:
    """Whether a failed send means only that the client has closed the socket.

    Starlette raises WebSocketDisconnect for a send the transport refuses.
    A send after the socket closed gets a RuntimeError from Starlette or
    uvicorn, and Starlette's state for the socket says it is closed by then.
    """
    if isinstance(error, WebSocketDisconnect):
        return True
    return isinstance(error, RuntimeError) and WebSocketState.DISCONNECTED in (
        websocket.client_state,
        websocket.application_state,
    )


def _command_name(data) -> Optional[str]:
    return data.get("command") if isinstance(data, dict) else None


def _validation_summary(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(map(str, detail['loc'])) or 'command'}: {detail['msg']}"
        for detail in error.errors(include_url=False)
    )


async def handle_websocket_connection(
    websocket: WebSocket,
    playqueue_eventbus: EventBus,
    playqueue: PlayQueueController,
):
    """Handle WebSocket connection for real-time playback control and event streaming.

    Supports:
    - Reading: Queue events
    - Writing: Playback control and device volume control
    """
    await websocket.accept()

    async def send_events():
        """Send queued events to the client."""

        async with playqueue_eventbus.stream(list(PlayQueueEventType)) as stream:

            try:
                async for event in stream:
                    if event is not None:
                        await websocket.send_text(event.model_dump_json())
            except Exception as e:
                if _client_left(websocket, e):
                    logger.debug("Queue client left while an event was on its way")
                else:
                    logger.error(f"Error sending events: {type(e).__name__}: {e}")

    async def receive_commands():
        """Receive and process control commands from the client."""
        try:
            while True:
                try:
                    data = await websocket.receive_json()
                except (ValueError, KeyError) as e:
                    # A binary frame has no "text" for Starlette to decode.
                    logger.warning(
                        f"Ignored a queue message that is not JSON text: "
                        f"{type(e).__name__}: {e}"
                    )
                    continue

                try:
                    cmd = command_adapter.validate_python(data)
                except ValidationError as e:
                    logger.warning(
                        f"Ignored a queue command {_command_name(data)!r} "
                        f"that does not validate: {_validation_summary(e)}"
                    )
                    continue

                try:
                    if isinstance(cmd, PlayCommand):
                        await playqueue.play(cmd.index)
                    elif isinstance(cmd, PauseCommand):
                        await playqueue.pause(cmd.paused)
                    elif isinstance(cmd, NextCommand):
                        await playqueue.next()
                    elif isinstance(cmd, PrevCommand):
                        await playqueue.prev()
                    elif isinstance(cmd, StopCommand):
                        await playqueue.stop()
                    elif isinstance(cmd, SeekCommand):
                        await playqueue.seek(cmd.position_ms)
                    elif isinstance(cmd, SetPlaybackModeCommand):
                        await playqueue.set_playback_mode(
                            cmd.shuffle, cmd.repeat_single, cmd.repeat_all
                        )
                    elif isinstance(cmd, MoveCommand):
                        await playqueue.move(cmd.from_index, cmd.to_index)

                except Exception as e:
                    logger.error(
                        f"Error processing command {cmd.command!r}: "
                        f"{type(e).__name__}: {e}"
                    )

        except WebSocketDisconnect:
            logger.debug("WebSocket client disconnected")

    send_task = asyncio.create_task(send_events())
    receive_task = asyncio.create_task(receive_commands())
    try:
        # Stop as soon as either side finishes (disconnect or send error)
        await asyncio.wait({send_task, receive_task}, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        logger.debug("WebSocket connection cancelled")
        raise
    finally:
        send_task.cancel()
        receive_task.cancel()
        await asyncio.gather(send_task, receive_task, return_exceptions=True)
        try:
            await websocket.close()
        except Exception:
            pass
