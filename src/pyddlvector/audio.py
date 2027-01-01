"""Play a bounded PCM WAV stream through Vector's speaker."""

from __future__ import annotations

import asyncio
import io
import math
import wave
from contextlib import suppress
from typing import Any

import grpc

from ._rpc import _map_rpc_error
from .client import VectorClient, _wait_for_control
from .exceptions import VectorConnectionError, VectorProtocolError, VectorTimeoutError
from .messaging import protocol

MAX_AUDIO_BYTES = 2_000_000
MAX_AUDIO_DURATION_SECONDS = 60
_CHUNK_BYTES = 1024
_BUFFER_SECONDS = 0.25
_CLEANUP_TIMEOUT = 2.0


def _decode_wav(audio: bytes) -> tuple[int, bytes]:
    if not isinstance(audio, bytes) or not 0 < len(audio) <= MAX_AUDIO_BYTES:
        raise VectorProtocolError(f"WAV must contain 1–{MAX_AUDIO_BYTES} bytes")
    try:
        with wave.open(io.BytesIO(audio), "rb") as reader:
            rate = reader.getframerate()
            frames = reader.getnframes()
            if (
                reader.getnchannels() != 1
                or reader.getsampwidth() != 2
                or reader.getcomptype() != "NONE"
                or not 8000 <= rate <= 16025
            ):
                raise VectorProtocolError("WAV must be mono 16-bit PCM at 8000–16025 Hz")
            if not 0 < frames <= rate * MAX_AUDIO_DURATION_SECONDS:
                raise VectorProtocolError(
                    f"WAV duration must be greater than 0 and at most {MAX_AUDIO_DURATION_SECONDS}s"
                )
            samples = reader.readframes(frames)
            if len(samples) != frames * 2:
                raise VectorProtocolError("WAV PCM data is truncated")
            return rate, samples
    except (wave.Error, EOFError, ValueError) as err:
        raise VectorProtocolError("Invalid PCM WAV file") from err


async def _send_audio(
    stream: grpc.aio.StreamStreamCall,
    samples: bytes,
    rate: int,
    volume: int,
    complete: asyncio.Event,
) -> None:
    await stream.write(
        protocol.ExternalAudioStreamRequest(
            audio_stream_prepare=protocol.ExternalAudioStreamPrepare(
                audio_frame_rate=rate, audio_volume=volume
            )
        )
    )
    loop = asyncio.get_running_loop()
    started = loop.time()
    for offset in range(0, len(samples), _CHUNK_BYTES):
        chunk = samples[offset : offset + _CHUNK_BYTES]
        # Bound how far ahead of playback we send, rather than flooding the robot.
        delay = (offset + len(chunk)) / (rate * 2) - (loop.time() - started) - _BUFFER_SECONDS
        if delay > 0:
            await asyncio.sleep(delay)
        await stream.write(
            protocol.ExternalAudioStreamRequest(
                audio_stream_chunk=protocol.ExternalAudioStreamChunk(
                    audio_chunk_size_bytes=len(chunk), audio_chunk_samples=chunk
                )
            )
        )
        await asyncio.sleep(0)
    complete.set()
    await stream.write(
        protocol.ExternalAudioStreamRequest(
            audio_stream_complete=protocol.ExternalAudioStreamComplete()
        )
    )


async def _receive_audio(stream: grpc.aio.StreamStreamCall, complete: asyncio.Event) -> None:
    response = await stream.read()
    if response is grpc.aio.EOF:
        raise VectorConnectionError("Robot closed audio stream before playback completed")
    kind = response.WhichOneof("audio_response_type")
    if kind == "audio_stream_buffer_overrun":
        raise VectorProtocolError("Robot audio buffer overrun")
    if kind == "audio_stream_playback_failyer":
        raise VectorProtocolError("Robot reported audio playback failure")
    if kind != "audio_stream_playback_complete" or not complete.is_set():
        raise VectorProtocolError("Unexpected audio playback response")


def _consume_task(task: asyncio.Task[Any]) -> None:
    with suppress(asyncio.CancelledError):
        task.exception()


async def _wait_cleanup(cleanup: asyncio.Task[None]) -> None:
    """Finish bounded cleanup even if the caller is cancelled again."""
    cancelled = False
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            cancelled = True
    cleanup.result()
    if cancelled:
        raise asyncio.CancelledError


async def _finish_audio(
    stream: grpc.aio.StreamStreamCall,
    sender: asyncio.Task[None],
    receiver: asyncio.Task[None],
    success: bool,
) -> None:
    sender.cancel()
    try:
        with suppress(TimeoutError, grpc.RpcError, grpc.aio.UsageError, asyncio.InvalidStateError):
            async with asyncio.timeout(_CLEANUP_TIMEOUT):
                await asyncio.wait((sender,))
                if not stream.done():
                    if not success:
                        await stream.write(
                            protocol.ExternalAudioStreamRequest(
                                audio_stream_cancel=protocol.ExternalAudioStreamCancel()
                            )
                        )
                    await stream.done_writing()
    finally:
        stream.cancel()
        receiver.cancel()
        for task in (sender, receiver):
            if task.done():
                _consume_task(task)
            else:
                task.add_done_callback(_consume_task)


async def _play_stream(method: Any, samples: bytes, rate: int, volume: int) -> None:
    stream = method()
    complete = asyncio.Event()
    sender = asyncio.create_task(_send_audio(stream, samples, rate, volume, complete))
    receiver = asyncio.create_task(_receive_audio(stream, complete))
    success = False
    try:
        # FIRST_EXCEPTION allows an early failure/overrun to interrupt a paced sender.
        done, _ = await asyncio.wait((sender, receiver), return_when=asyncio.FIRST_EXCEPTION)
        for task in done:
            task.result()
        success = True
    except grpc.RpcError as err:
        raise _map_rpc_error(err, "ExternalAudioStreamPlayback") from err
    finally:
        await _wait_cleanup(asyncio.create_task(_finish_audio(stream, sender, receiver, success)))


async def _finish_control(
    stream: grpc.aio.StreamStreamCall,
    playback: asyncio.Task[None] | None,
    loss: asyncio.Task[None] | None,
) -> None:
    try:
        if playback is not None:
            playback.cancel()
            await asyncio.wait((playback,), timeout=_CLEANUP_TIMEOUT + 0.5)
        if not stream.done():
            with suppress(
                TimeoutError, grpc.RpcError, grpc.aio.UsageError, asyncio.InvalidStateError
            ):
                async with asyncio.timeout(_CLEANUP_TIMEOUT):
                    await stream.write(
                        protocol.BehaviorControlRequest(control_release=protocol.ControlRelease())
                    )
                    await stream.done_writing()
    finally:
        stream.cancel()
        for task in (playback, loss):
            if task is not None:
                if not task.cancelling():
                    task.cancel()
                if task.done():
                    _consume_task(task)
                else:
                    task.add_done_callback(_consume_task)


async def play_audio(
    client: VectorClient[Any],
    audio: bytes,
    *,
    volume: int = 50,
    timeout: float = 65.0,
) -> None:
    """Play one validated WAV and return only after robot completion.

    The timeout includes arbitration and playback. Error/cancellation attempts
    bounded stream cancellation and behavior-control release; no retries.
    """
    if type(volume) is not int or not 0 <= volume <= 100:
        raise VectorProtocolError("Audio volume must be an integer between 0 and 100")
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 120:
        raise VectorProtocolError("Audio timeout must be a positive finite number at most 120s")
    rate, samples = _decode_wav(audio)
    if client._control_lock.locked():
        raise VectorProtocolError("Robot already has an active behavior command")
    if client.motor_stop_unacknowledged:
        raise VectorProtocolError("Previous motor stop was not acknowledged; check the robot")
    async with client._control_lock:
        # Resolve both documented RPCs before taking control.
        method = client._get_rpc("ExternalAudioStreamPlayback")
        control = client._get_rpc("BehaviorControl")()
        playback: asyncio.Task[None] | None = None
        loss: asyncio.Task[None] | None = None
        try:
            async with asyncio.timeout(timeout):
                await control.write(
                    protocol.BehaviorControlRequest(
                        control_request=protocol.ControlRequest(
                            priority=protocol.ControlRequest.DEFAULT
                        )
                    )
                )
                await _wait_for_control(control, granted=True)
                loss = asyncio.create_task(_wait_for_control(control, granted=False))
                await asyncio.sleep(0)
                if loss.done():
                    await loss
                    raise VectorProtocolError("Robot revoked behavior control")
                playback = asyncio.create_task(_play_stream(method, samples, rate, volume))
                done, _ = await asyncio.wait((playback, loss), return_when=asyncio.FIRST_COMPLETED)
                if loss in done:
                    await loss
                    raise VectorProtocolError("Robot revoked behavior control")
                await playback
        except TimeoutError as err:
            raise VectorTimeoutError("Timed out playing robot audio") from err
        except grpc.RpcError as err:
            raise _map_rpc_error(err, "BehaviorControl") from err
        finally:
            await _wait_cleanup(asyncio.create_task(_finish_control(control, playback, loss)))
