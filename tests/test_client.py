from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
from pathlib import Path
from typing import Any

import grpc
import pytest

from pyddlvector import (
    EnrolledFace,
    delete_enrolled_face,
    delete_photo,
    enroll_face,
    fetch_enrolled_faces,
    fetch_photo_ids,
    rename_enrolled_face,
)
from pyddlvector.client import VectorClient
from pyddlvector.config import RobotConfig
from pyddlvector.exceptions import (
    VectorAuthenticationError,
    VectorConfigurationError,
    VectorConnectionError,
    VectorProtocolError,
    VectorRPCError,
    VectorTimeoutError,
)
from pyddlvector.messaging import protocol


class FakeChannel:
    def __init__(self) -> None:
        self.closed = False
        self.should_timeout = False

    async def channel_ready(self) -> None:
        if self.should_timeout:
            raise TimeoutError

    async def close(self) -> None:
        self.closed = True


class FakeStub:
    def __init__(self) -> None:
        self.sdk_init_request: object | None = None
        self.sdk_init_timeout: float | None = None
        self.protocol_request: object | None = None
        self.protocol_timeout: float | None = None

    async def SDKInitialization(
        self,
        request: object,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        self.sdk_init_request = request
        self.sdk_init_timeout = timeout
        return {"ok": True}

    async def ProtocolVersion(
        self,
        request: object,
        *,
        timeout: float | None = None,
    ) -> protocol.ProtocolVersionResponse:
        self.protocol_request = request
        self.protocol_timeout = timeout
        return protocol.ProtocolVersionResponse(
            result=protocol.ProtocolVersionResponse.SUCCESS,
            host_version=protocol.PROTOCOL_VERSION_CURRENT,
        )

    async def Echo(
        self,
        request: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return {"request": request, "timeout": timeout}

    async def FailingRpc(
        self,
        request: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        del request, timeout
        raise FakeUnauthenticatedRpcError()


class FakeUnauthenticatedRpcError(grpc.RpcError):
    def code(self) -> grpc.StatusCode:
        return grpc.StatusCode.UNAUTHENTICATED

    def details(self) -> str:
        return "bad token"


class FakeInternalRpcError(grpc.RpcError):
    def code(self) -> grpc.StatusCode:
        return grpc.StatusCode.INTERNAL

    def details(self) -> str:
        return "internal"


class FakeUnimplementedRpcError(grpc.RpcError):
    def code(self) -> grpc.StatusCode:
        return grpc.StatusCode.UNIMPLEMENTED

    def details(self) -> str:
        return "unimplemented"


@pytest.fixture
def robot_config(tmp_path: Path) -> RobotConfig:
    cert_file = tmp_path / "robot.cert"
    cert_file.write_bytes(b"cert-bytes")
    return RobotConfig(
        serial="00e20100",
        name="Vector-A1B2",
        ip="192.168.1.10",
        guid="my-guid",
        cert_file=cert_file,
    )


def _patch_grpc(monkeypatch: pytest.MonkeyPatch, fake_channel: FakeChannel) -> None:
    monkeypatch.setattr(
        "pyddlvector.client.grpc.ssl_channel_credentials",
        lambda **kwargs: object(),
    )
    monkeypatch.setattr("pyddlvector.client.grpc.access_token_call_credentials", lambda guid: guid)
    monkeypatch.setattr(
        "pyddlvector.client.grpc.composite_channel_credentials",
        lambda channel_creds, call_creds: (channel_creds, call_creds),
    )
    monkeypatch.setattr(
        "pyddlvector.client.grpc.aio.secure_channel",
        lambda host, creds, options=(): fake_channel,
    )


@pytest.mark.asyncio
async def test_connect_and_rpc_success(
    monkeypatch: pytest.MonkeyPatch,
    robot_config: RobotConfig,
) -> None:
    fake_channel = FakeChannel()
    _patch_grpc(monkeypatch, fake_channel)

    client = VectorClient(robot_config, stub_factory=lambda channel: FakeStub())
    await client.connect()

    response = await client.rpc("Echo", {"type": "ping"})
    assert response["request"] == {"type": "ping"}
    assert response["timeout"] == 10.0

    await client.disconnect()
    assert fake_channel.closed is True


@pytest.mark.asyncio
async def test_connect_calls_sdk_initialization_when_supported(
    monkeypatch: pytest.MonkeyPatch,
    robot_config: RobotConfig,
) -> None:
    fake_channel = FakeChannel()
    _patch_grpc(monkeypatch, fake_channel)
    stub = FakeStub()

    client = VectorClient(robot_config, stub_factory=lambda channel: stub)
    await client.connect()

    assert stub.sdk_init_request is not None
    assert stub.sdk_init_timeout == 10.0
    assert stub.protocol_request is not None
    assert stub.protocol_timeout == 10.0


@pytest.mark.asyncio
async def test_connect_ignores_unimplemented_sdk_initialization(
    monkeypatch: pytest.MonkeyPatch,
    robot_config: RobotConfig,
) -> None:
    fake_channel = FakeChannel()
    _patch_grpc(monkeypatch, fake_channel)

    class UnimplementedInitStub(FakeStub):
        async def SDKInitialization(
            self,
            request: object,
            *,
            timeout: float | None = None,
        ) -> dict[str, Any]:
            del request, timeout
            raise FakeUnimplementedRpcError()

    client = VectorClient(robot_config, stub_factory=lambda channel: UnimplementedInitStub())
    await client.connect()
    assert client.connected is True


@pytest.mark.asyncio
async def test_connect_requires_cert_file(tmp_path: Path) -> None:
    config = RobotConfig(
        serial="00e20100",
        name="Vector-A1B2",
        ip="192.168.1.10",
        guid="my-guid",
        cert_file=tmp_path / "missing.cert",
    )
    client = VectorClient(config, stub_factory=lambda channel: FakeStub())

    with pytest.raises(VectorConfigurationError):
        await client.connect()


@pytest.mark.asyncio
async def test_rpc_requires_connected_client(robot_config: RobotConfig) -> None:
    client = VectorClient(robot_config, stub_factory=lambda channel: FakeStub())

    with pytest.raises(VectorConnectionError):
        await client.rpc("Echo", {})


@pytest.mark.asyncio
async def test_missing_method_raises_protocol_error(
    monkeypatch: pytest.MonkeyPatch,
    robot_config: RobotConfig,
) -> None:
    fake_channel = FakeChannel()
    _patch_grpc(monkeypatch, fake_channel)

    client = VectorClient(robot_config, stub_factory=lambda channel: FakeStub())
    await client.connect()

    with pytest.raises(VectorProtocolError):
        await client.rpc("NotARealMethod", {})


@pytest.mark.asyncio
async def test_unauthenticated_rpc_maps_to_auth_error(
    monkeypatch: pytest.MonkeyPatch,
    robot_config: RobotConfig,
) -> None:
    fake_channel = FakeChannel()
    _patch_grpc(monkeypatch, fake_channel)

    client = VectorClient(robot_config, stub_factory=lambda channel: FakeStub())
    await client.connect()

    with pytest.raises(VectorAuthenticationError):
        await client.rpc("FailingRpc", {})


@pytest.mark.asyncio
async def test_non_auth_rpc_maps_to_generic_rpc_error(
    monkeypatch: pytest.MonkeyPatch,
    robot_config: RobotConfig,
) -> None:
    fake_channel = FakeChannel()
    _patch_grpc(monkeypatch, fake_channel)

    class InternalStub(FakeStub):
        async def FailingRpc(
            self,
            request: dict[str, Any],
            *,
            timeout: float | None = None,
        ) -> dict[str, Any]:
            del request, timeout
            raise FakeInternalRpcError()

    client = VectorClient(robot_config, stub_factory=lambda channel: InternalStub())
    await client.connect()

    with pytest.raises(VectorRPCError):
        await client.rpc("FailingRpc", {})


@pytest.mark.asyncio
async def test_connect_timeout_maps_to_vector_timeout(
    monkeypatch: pytest.MonkeyPatch,
    robot_config: RobotConfig,
) -> None:
    fake_channel = FakeChannel()

    async def timed_out_channel_ready() -> None:
        raise TimeoutError

    fake_channel.channel_ready = timed_out_channel_ready
    _patch_grpc(monkeypatch, fake_channel)

    client = VectorClient(robot_config, stub_factory=lambda channel: FakeStub())
    with pytest.raises(VectorTimeoutError):
        await client.connect(timeout=0.01)


@pytest.mark.asyncio
async def test_connect_with_runtime_inline_cert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_channel = FakeChannel()
    _patch_grpc(monkeypatch, fake_channel)

    runtime_config = RobotConfig.from_runtime(
        serial="00908e7e",
        name="Vector-T3X9",
        ip="192.168.1.201",
        guid="my-guid",
        cert_pem=b"fake-pem-data",
    )
    client = VectorClient(runtime_config, stub_factory=lambda channel: FakeStub())

    await client.connect()
    assert client.connected is True


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_handshake", [False, True])
async def test_connect_and_disconnect_during_handshake(
    monkeypatch: pytest.MonkeyPatch, robot_config: RobotConfig, cancel_handshake: bool
) -> None:
    handshake_started = asyncio.Event()
    handshake_can_finish = asyncio.Event()
    channels = []

    class PendingStub(FakeStub):
        async def ProtocolVersion(self, request, *, timeout):
            handshake_started.set()
            await handshake_can_finish.wait()
            return await super().ProtocolVersion(request, timeout=timeout)

    def open_channel(*args, **kwargs):
        channels.append(FakeChannel())
        return channels[-1]

    _patch_grpc(monkeypatch, FakeChannel())
    monkeypatch.setattr(grpc.aio, "secure_channel", open_channel)
    client = VectorClient(robot_config, stub_factory=lambda channel: PendingStub())
    first = asyncio.create_task(client.connect())
    await handshake_started.wait()
    second = asyncio.create_task(client.connect())
    close = asyncio.create_task(client.disconnect())
    await asyncio.sleep(0)
    assert not client.connected
    assert len(channels) == 1

    if cancel_handshake:
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

    handshake_can_finish.set()
    await asyncio.gather(second, close)
    if not cancel_handshake:
        await first
    assert not client.connected
    assert len(channels) == (2 if cancel_handshake else 1)
    assert all(channel.closed for channel in channels)


@pytest.mark.asyncio
async def test_failed_stub_construction_closes_channel(
    monkeypatch: pytest.MonkeyPatch, robot_config: RobotConfig
) -> None:
    def broken_stub(channel):
        raise RuntimeError("stub failed")

    channel = FakeChannel()
    _patch_grpc(monkeypatch, channel)
    client = VectorClient(robot_config, stub_factory=broken_stub)
    with pytest.raises(RuntimeError, match="stub failed"):
        await client.connect()
    assert channel.closed
    assert not client.connected


@pytest.mark.asyncio
async def test_event_stream_preserves_filter_and_sets_unique_id(
    monkeypatch: pytest.MonkeyPatch, robot_config: RobotConfig
) -> None:
    class EventStream:
        closed = False

        def __init__(self):
            self.responses = iter(
                [
                    protocol.EventResponse(),
                    protocol.EventResponse(event=protocol.Event(robot_state=protocol.RobotState())),
                    grpc.aio.EOF,
                ]
            )

        async def read(self):
            return next(self.responses)

        def cancel(self):
            self.closed = True

    class EventStub(FakeStub):
        def __init__(self):
            super().__init__()
            self.requests = []
            self.streams = []

        def EventStream(self, request):
            self.requests.append(request)
            self.streams.append(EventStream())
            return self.streams[-1]

    _patch_grpc(monkeypatch, FakeChannel())
    stub = EventStub()
    client = VectorClient(robot_config, stub_factory=lambda channel: stub)
    await client.connect()
    request = protocol.EventRequest(white_list=protocol.FilterList(list=["robot_state"]))

    async with aclosing(client.iter_events(request)) as events:
        assert (await anext(events)).WhichOneof("event_type") == "robot_state"
    assert len([event async for event in client.iter_events(request)]) == 1

    assert request.connection_id == ""
    assert stub.requests[0].white_list == request.white_list
    assert stub.requests[0].connection_id
    assert stub.requests[0].connection_id != stub.requests[1].connection_id
    assert all(stream.closed for stream in stub.streams)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["success", "revoked", "cancelled", "simultaneous", "revoked_before_command"]
)
async def test_behavior_control_releases_after_command_or_control_loss(
    monkeypatch: pytest.MonkeyPatch, robot_config: RobotConfig, outcome: str
) -> None:
    command_started = asyncio.Event()
    command_finished = asyncio.Event()
    command_stopped = asyncio.Event()

    class ControlStream:
        closed = False

        def __init__(self):
            self.requests = []
            self.responses = asyncio.Queue()

        async def write(self, request):
            self.requests.append(request.WhichOneof("request_type"))
            if self.requests == ["control_request"]:
                self.responses.put_nowait(
                    protocol.BehaviorControlResponse(keep_alive=protocol.KeepAlivePing())
                )
                self.responses.put_nowait(
                    protocol.BehaviorControlResponse(
                        control_granted_response=protocol.ControlGrantedResponse()
                    )
                )
                if outcome == "revoked_before_command":
                    self.revoke()
            else:
                self.revoke()

        def revoke(self):
            self.responses.put_nowait(
                protocol.BehaviorControlResponse(control_lost_event=protocol.ControlLostResponse())
            )

        async def read(self):
            return await self.responses.get()

        async def done_writing(self):
            pass

        def done(self):
            return self.closed

        def cancel(self):
            self.closed = True

    class ControlStub(FakeStub):
        stream = ControlStream()

        def BehaviorControl(self):
            return self.stream

        async def SayText(self, request, *, timeout):
            command_started.set()
            try:
                await command_finished.wait()
                return protocol.SayTextResponse()
            finally:
                command_stopped.set()

    _patch_grpc(monkeypatch, FakeChannel())
    stub = ControlStub()
    client = VectorClient(robot_config, stub_factory=lambda channel: stub)
    await client.connect()
    command = asyncio.create_task(
        client.run_with_behavior_control("SayText", protocol.SayTextRequest(text="test"))
    )
    if outcome == "revoked_before_command":
        with pytest.raises(VectorProtocolError, match="revoked"):
            await asyncio.wait_for(command, timeout=1.0)
        assert not command_started.is_set()
        assert stub.stream.requests == ["control_request", "control_release"]
        assert stub.stream.closed
        return

    await command_started.wait()

    if outcome == "simultaneous":
        # Wake both pending tasks in the same event-loop iteration.
        command_finished.set()
        stub.stream.revoke()
        with pytest.raises(VectorProtocolError, match="revoked"):
            await command
    elif outcome == "revoked":
        stub.stream.revoke()
        with pytest.raises(VectorProtocolError, match="revoked"):
            await command
    elif outcome == "cancelled":
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command
    else:
        command_finished.set()
        assert await command == protocol.SayTextResponse()

    assert command_stopped.is_set()
    assert stub.stream.requests == ["control_request", "control_release"]
    assert stub.stream.closed


def _motor_status(code=protocol.ResponseStatus.REQUEST_PROCESSING):
    """Use the status returned by the robot gateway for dispatched motor commands."""
    return protocol.ResponseStatus(code=code)


class MotorStream:
    """Mock the bidirectional BehaviorControl RPC with real protobuf responses."""

    def __init__(self, events: list[str], *, grant: bool = True):
        self.events = events
        self.grant = grant
        self.closed = False
        self.release_error = None
        self.responses = asyncio.Queue()

    async def write(self, request: protocol.BehaviorControlRequest):
        event = request.WhichOneof("request_type")
        self.events.append(event)
        if event == "control_request":
            assert request.control_request.priority == protocol.ControlRequest.DEFAULT
            if self.grant:
                self.responses.put_nowait(
                    protocol.BehaviorControlResponse(
                        control_granted_response=protocol.ControlGrantedResponse()
                    )
                )
        else:
            if self.release_error:
                raise self.release_error
            self.revoke()

    def revoke(self):
        self.responses.put_nowait(
            protocol.BehaviorControlResponse(control_lost_event=protocol.ControlLostResponse())
        )

    async def read(self):
        return await self.responses.get()

    async def done_writing(self):
        self.events.append("done_writing")

    def done(self):
        return self.closed

    def cancel(self):
        self.closed = True
        self.events.append("cancel_stream")


class MotorStub(FakeStub):
    def __init__(self, *, grant=True, command_blocked=False, stop_blocked=False):
        super().__init__()
        self.events = []
        self.stream = MotorStream(self.events, grant=grant)
        self.command_started = asyncio.Event()
        self.command_returned = asyncio.Event()
        self.stop_started = asyncio.Event()
        self.stop_unblocked = asyncio.Event()
        self.command_blocked = command_blocked
        self.command_delay = 0.0
        self.stop_blocked = stop_blocked
        self.command_status = _motor_status()
        self.motor_requests = []
        self.stop_status = _motor_status()
        self.command_error = None
        self.stop_error = None

    def BehaviorControl(self):
        return self.stream

    async def _command(self, method, response):
        self.events.append(method)
        self.command_started.set()
        try:
            if self.command_error:
                raise self.command_error
            if self.command_blocked:
                await asyncio.Event().wait()
            if self.command_delay:
                await asyncio.sleep(self.command_delay)
            self.command_returned.set()
            return response(status=self.command_status)
        finally:
            self.events.append("command_finished")

    async def DriveWheels(self, request, *, timeout):
        assert isinstance(request, protocol.DriveWheelsRequest)
        self.motor_requests.append(request)
        return await self._command("DriveWheels", protocol.DriveWheelsResponse)

    async def MoveHead(self, request, *, timeout):
        assert isinstance(request, protocol.MoveHeadRequest)
        self.motor_requests.append(request)
        return await self._command("MoveHead", protocol.MoveHeadResponse)

    async def MoveLift(self, request, *, timeout):
        assert isinstance(request, protocol.MoveLiftRequest)
        self.motor_requests.append(request)
        return await self._command("MoveLift", protocol.MoveLiftResponse)

    async def StopAllMotors(self, request, *, timeout):
        assert isinstance(request, protocol.StopAllMotorsRequest)
        self.events.append("StopAllMotors")
        self.stop_started.set()
        if self.stop_error:
            raise self.stop_error
        if self.stop_blocked:
            await self.stop_unblocked.wait()
        return protocol.StopAllMotorsResponse(status=self.stop_status)


def _wheel_request(**kwargs):
    return protocol.DriveWheelsRequest(
        **{
            "left_wheel_mmps": 50,
            "right_wheel_mmps": -50,
            "left_wheel_mmps2": 200,
            "right_wheel_mmps2": 200,
            **kwargs,
        }
    )


async def _motor_client(monkeypatch, robot_config, **kwargs):
    _patch_grpc(monkeypatch, FakeChannel())
    stub = MotorStub(**kwargs)
    client = VectorClient(robot_config, stub_factory=lambda channel: stub)
    await client.connect()
    return client, stub


def _assert_motor_cleanup(stub):
    assert stub.events.count("StopAllMotors") == 1
    assert stub.events.index("StopAllMotors") < stub.events.index("control_release")
    assert stub.events[-2:] == ["done_writing", "cancel_stream"]
    assert stub.stream.closed


@pytest.mark.parametrize(
    ("method", "motor_request", "response_type"),
    [
        ("DriveWheels", _wheel_request(), protocol.DriveWheelsResponse),
        ("MoveHead", protocol.MoveHeadRequest(speed_rad_per_sec=-1), protocol.MoveHeadResponse),
        ("MoveLift", protocol.MoveLiftRequest(speed_rad_per_sec=1), protocol.MoveLiftResponse),
    ],
)
async def test_motor_pulse_waits_then_stops_before_release(
    monkeypatch, robot_config, method, motor_request, response_type
):
    client, stub = await _motor_client(monkeypatch, robot_config)
    pulse = asyncio.create_task(client.run_motor_command(method, motor_request, duration=0.05))
    await stub.command_returned.wait()
    assert not pulse.done()
    assert not stub.stop_started.is_set()
    response = await pulse
    assert isinstance(response, response_type)
    assert response.status.code == protocol.ResponseStatus.REQUEST_PROCESSING
    assert stub.events[:3] == ["control_request", method, "command_finished"]
    _assert_motor_cleanup(stub)


@pytest.mark.parametrize(
    ("method", "motor_request", "duration", "timeout"),
    [
        ("SayText", protocol.SayTextRequest(), 0.1, 0.1),
        ("MoveHead", protocol.MoveLiftRequest(), 0.1, 0.1),
        ("DriveWheels", _wheel_request(left_wheel_mmps=51), 0.1, 0.1),
        ("DriveWheels", _wheel_request(right_wheel_mmps=float("nan")), 0.1, 0.1),
        ("DriveWheels", _wheel_request(left_wheel_mmps2=0), 0.1, 0.1),
        ("DriveWheels", _wheel_request(right_wheel_mmps2=201), 0.1, 0.1),
        ("MoveHead", protocol.MoveHeadRequest(speed_rad_per_sec=float("inf")), 0.1, 0.1),
        ("MoveLift", protocol.MoveLiftRequest(speed_rad_per_sec=-1.1), 0.1, 0.1),
        ("DriveWheels", _wheel_request(), 0.049, 0.1),
        ("DriveWheels", _wheel_request(), 1.01, 0.1),
        ("DriveWheels", _wheel_request(), float("nan"), 0.1),
        ("DriveWheels", _wheel_request(), True, 0.1),
        ("DriveWheels", _wheel_request(), 0.1, float("inf")),
        ("DriveWheels", _wheel_request(), 0.1, 5),
    ],
)
async def test_motor_invalid_command_never_requests_control(
    monkeypatch, robot_config, method, motor_request, duration, timeout
):
    client, stub = await _motor_client(monkeypatch, robot_config)
    with pytest.raises(VectorProtocolError):
        await client.run_motor_command(method, motor_request, duration=duration, timeout=timeout)
    assert not stub.events


async def test_motor_missing_stop_rpc_does_not_move(monkeypatch, robot_config):
    client, stub = await _motor_client(monkeypatch, robot_config)
    stub.StopAllMotors = None
    with pytest.raises(VectorProtocolError, match="StopAllMotors"):
        await client.run_motor_command("DriveWheels", _wheel_request(), duration=0.05)
    assert not stub.events


async def test_motor_control_grant_timeout_does_not_move(monkeypatch, robot_config):
    client, stub = await _motor_client(monkeypatch, robot_config, grant=False)
    with pytest.raises(VectorTimeoutError, match="behavior control"):
        await client.run_motor_command("DriveWheels", _wheel_request(), duration=0.05, timeout=0.05)
    assert "DriveWheels" not in stub.events
    assert "StopAllMotors" not in stub.events
    assert stub.events == ["control_request", "control_release", "done_writing", "cancel_stream"]


@pytest.mark.parametrize("outcome", ["revoked", "eof", "cancelled", "timeout", "error", "rejected"])
async def test_motor_failure_stops_before_release(monkeypatch, robot_config, outcome):
    blocked = outcome in {"revoked", "eof", "cancelled", "timeout"}
    client, stub = await _motor_client(monkeypatch, robot_config, command_blocked=blocked)
    if outcome == "error":
        stub.command_error = FakeInternalRpcError()
    elif outcome == "rejected":
        stub.command_status = _motor_status(protocol.ResponseStatus.FORBIDDEN)
    pulse = asyncio.create_task(
        client.run_motor_command("DriveWheels", _wheel_request(), duration=0.05, timeout=0.05)
    )
    await stub.command_started.wait()
    if outcome == "revoked":
        stub.stream.revoke()
        expected = VectorProtocolError
    elif outcome == "eof":
        stub.stream.responses.put_nowait(grpc.aio.EOF)
        expected = VectorConnectionError
    elif outcome == "cancelled":
        pulse.cancel()
        expected = asyncio.CancelledError
    elif outcome == "timeout":
        expected = VectorTimeoutError
    elif outcome == "error":
        expected = VectorRPCError
    else:
        expected = VectorAuthenticationError
    with pytest.raises(expected):
        await pulse
    _assert_motor_cleanup(stub)


async def test_motor_control_loss_during_pulse_stops_early(monkeypatch, robot_config):
    client, stub = await _motor_client(monkeypatch, robot_config)
    pulse = asyncio.create_task(
        client.run_motor_command("DriveWheels", _wheel_request(), duration=1, timeout=0.1)
    )
    await stub.command_returned.wait()
    stub.stream.revoke()
    with pytest.raises(VectorProtocolError, match="revoked"):
        await asyncio.wait_for(pulse, timeout=0.5)
    _assert_motor_cleanup(stub)


@pytest.mark.parametrize("outcome", ["unacknowledged", "timeout", "disconnected", "cancelled"])
async def test_stop_failure_reports_uncertain_stop_and_still_releases(
    monkeypatch, robot_config, outcome
):
    client, stub = await _motor_client(monkeypatch, robot_config, stop_blocked=outcome == "timeout")
    if outcome == "unacknowledged":
        stub.stop_status = _motor_status(protocol.ResponseStatus.UNKNOWN)
    elif outcome == "disconnected":
        stub.stop_error = FakeInternalRpcError()
    elif outcome == "cancelled":
        stub.stop_error = asyncio.CancelledError()
    with pytest.raises(VectorProtocolError, match="not acknowledged; check the robot"):
        await client.run_motor_command("DriveWheels", _wheel_request(), duration=0.05, timeout=0.05)
    _assert_motor_cleanup(stub)


async def test_motor_double_cancel_waits_for_stop_and_release(monkeypatch, robot_config):
    client, stub = await _motor_client(
        monkeypatch, robot_config, command_blocked=True, stop_blocked=True
    )
    pulse = asyncio.create_task(
        client.run_motor_command("DriveWheels", _wheel_request(), duration=0.05)
    )
    await stub.command_started.wait()
    pulse.cancel()
    await stub.stop_started.wait()
    pulse.cancel()
    await asyncio.sleep(0)
    assert not pulse.done()
    assert not stub.stream.closed
    stub.stop_unblocked.set()
    with pytest.raises(asyncio.CancelledError):
        await pulse
    _assert_motor_cleanup(stub)


async def test_motor_pulse_is_not_queued_while_control_busy(monkeypatch, robot_config):
    client, stub = await _motor_client(monkeypatch, robot_config, command_blocked=True)
    pulse = asyncio.create_task(
        client.run_motor_command("DriveWheels", _wheel_request(), duration=0.05)
    )
    await stub.command_started.wait()
    with pytest.raises(VectorProtocolError, match="already in use"):
        await client.run_motor_command("MoveHead", protocol.MoveHeadRequest(), duration=0.05)
    assert stub.events.count("control_request") == 1
    pulse.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pulse
    _assert_motor_cleanup(stub)


@pytest.mark.parametrize("outcome", ["ok", "rejected", "timeout"])
async def test_explicit_stop_never_assumes_control(monkeypatch, robot_config, outcome):
    client, stub = await _motor_client(monkeypatch, robot_config, stop_blocked=outcome == "timeout")
    if outcome == "ok":
        await client.stop_motors(timeout=0.05)
    else:
        if outcome == "rejected":
            stub.stop_status = _motor_status(protocol.ResponseStatus.FORBIDDEN)
        with pytest.raises(VectorProtocolError, match="not acknowledged"):
            await client.stop_motors(timeout=0.05)
    assert stub.events == ["StopAllMotors"]


@pytest.mark.parametrize(
    ("helper", "kwargs", "expected_request"),
    [
        (
            "drive_wheels_for",
            {"left_wheel_mmps": 50, "right_wheel_mmps": -35},
            _wheel_request(right_wheel_mmps=-35),
        ),
        (
            "move_head_for",
            {"speed_rad_per_sec": -0.75},
            protocol.MoveHeadRequest(speed_rad_per_sec=-0.75),
        ),
        (
            "move_lift_for",
            {"speed_rad_per_sec": 0.5},
            protocol.MoveLiftRequest(speed_rad_per_sec=0.5),
        ),
    ],
)
async def test_public_motor_helpers_build_safe_protobuf(
    monkeypatch, robot_config, helper, kwargs, expected_request
):
    client, stub = await _motor_client(monkeypatch, robot_config)
    await getattr(client, helper)(**kwargs, duration=0.05, timeout=0.1)
    assert stub.motor_requests == [expected_request]
    _assert_motor_cleanup(stub)


@pytest.mark.parametrize("speed", [True, "0.5", None, float("nan"), 1.00000001])
@pytest.mark.parametrize("helper", ["move_head_for", "move_lift_for"])
async def test_public_head_and_lift_helpers_validate_before_protobuf_coercion(
    monkeypatch, robot_config, speed, helper
):
    client, stub = await _motor_client(monkeypatch, robot_config)
    with pytest.raises(VectorProtocolError):
        await getattr(client, helper)(speed_rad_per_sec=speed, duration=0.05)
    assert not stub.events


@pytest.mark.parametrize("speed", [True, "40", None, float("inf"), 50.00000001])
async def test_public_wheel_helper_validates_before_protobuf_coercion(
    monkeypatch, robot_config, speed
):
    client, stub = await _motor_client(monkeypatch, robot_config)
    with pytest.raises(VectorProtocolError):
        await client.drive_wheels_for(left_wheel_mmps=speed, right_wheel_mmps=0, duration=0.05)
    assert not stub.events


async def test_motor_request_cannot_be_mutated_after_validation(monkeypatch, robot_config):
    client, stub = await _motor_client(monkeypatch, robot_config, grant=False)
    motor_request = _wheel_request()
    pulse = asyncio.create_task(
        client.run_motor_command("DriveWheels", motor_request, duration=0.05)
    )
    await asyncio.sleep(0)
    motor_request.left_wheel_mmps = 500
    stub.stream.responses.put_nowait(
        protocol.BehaviorControlResponse(control_granted_response=protocol.ControlGrantedResponse())
    )
    await pulse
    assert stub.motor_requests == [_wheel_request()]
    _assert_motor_cleanup(stub)


async def test_failed_motor_stop_blocks_new_motion_until_explicit_stop(monkeypatch, robot_config):
    client, stub = await _motor_client(monkeypatch, robot_config)
    assert not client.motor_stop_unacknowledged
    stub.stop_status = _motor_status(protocol.ResponseStatus.UNKNOWN)
    with pytest.raises(VectorProtocolError, match="not acknowledged"):
        await client.drive_wheels_for(left_wheel_mmps=10, right_wheel_mmps=10, duration=0.05)
    assert client.motor_stop_unacknowledged
    with pytest.raises(VectorProtocolError, match="Previous motor stop"):
        await client.move_head_for(speed_rad_per_sec=0.5, duration=0.05)
    assert stub.events.count("control_request") == 1
    stub.stop_status = _motor_status()
    await client.stop_motors()
    assert not client.motor_stop_unacknowledged
    stub.stream = MotorStream(stub.events)
    await client.move_head_for(speed_rad_per_sec=0.5, duration=0.05)
    assert stub.events.count("control_request") == 2


async def test_motor_control_denied_never_sends_motion(monkeypatch, robot_config):
    client, stub = await _motor_client(monkeypatch, robot_config, grant=False)
    stub.stream.revoke()
    with pytest.raises(VectorProtocolError, match="did not grant"):
        await client.drive_wheels_for(left_wheel_mmps=10, right_wheel_mmps=10, duration=0.05)
    assert stub.events == ["control_request", "control_release", "done_writing", "cancel_stream"]


async def test_motor_control_loss_before_command_does_not_move(monkeypatch, robot_config):
    client, stub = await _motor_client(monkeypatch, robot_config, grant=False)
    stub.stream.responses.put_nowait(
        protocol.BehaviorControlResponse(control_granted_response=protocol.ControlGrantedResponse())
    )
    stub.stream.revoke()
    with pytest.raises(VectorProtocolError, match="revoked"):
        await client.drive_wheels_for(left_wheel_mmps=10, right_wheel_mmps=10, duration=0.05)
    assert stub.events == ["control_request", "control_release", "done_writing", "cancel_stream"]


@pytest.mark.parametrize("grant", [False, True])
async def test_explicit_stop_rejects_active_control_before_or_during_motion(
    monkeypatch, robot_config, grant
):
    client, stub = await _motor_client(monkeypatch, robot_config, grant=grant, command_blocked=True)
    pulse = asyncio.create_task(
        client.drive_wheels_for(left_wheel_mmps=10, right_wheel_mmps=10, duration=0.05)
    )
    if grant:
        await stub.command_started.wait()
    else:
        await asyncio.sleep(0)
        assert stub.events == ["control_request"]

    with pytest.raises(VectorProtocolError, match="cancel and await the active command"):
        await client.stop_motors()
    assert not stub.stop_started.is_set()

    pulse.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pulse
    if grant:
        _assert_motor_cleanup(stub)
    else:
        assert not stub.motor_requests
        assert stub.stream.closed
        assert not stub.stop_started.is_set()

    await client.stop_motors()
    assert stub.stop_started.is_set()


async def test_explicit_stop_blocks_new_motion_until_acknowledged(monkeypatch, robot_config):
    client, stub = await _motor_client(monkeypatch, robot_config, stop_blocked=True)
    stop = asyncio.create_task(client.stop_motors())
    await stub.stop_started.wait()
    with pytest.raises(VectorProtocolError, match="motor stop was not acknowledged"):
        await client.drive_wheels_for(left_wheel_mmps=10, right_wheel_mmps=10, duration=0.05)
    assert stub.events == ["StopAllMotors"]
    stub.stop_unblocked.set()
    await stop
    assert not client.motor_stop_unacknowledged
    await client.move_head_for(speed_rad_per_sec=0.5, duration=0.05)
    assert stub.events.count("control_request") == 1


@pytest.mark.parametrize("stop_acknowledged", [False, True])
async def test_release_rpc_failure_does_not_clear_unacknowledged_stop(
    monkeypatch, robot_config, stop_acknowledged
):
    client, stub = await _motor_client(monkeypatch, robot_config)
    stub.stream.release_error = FakeInternalRpcError()
    if not stop_acknowledged:
        stub.stop_status = _motor_status(protocol.ResponseStatus.UNKNOWN)
        with pytest.raises(VectorProtocolError, match="StopAllMotors was not acknowledged"):
            await client.move_head_for(speed_rad_per_sec=0.5, duration=0.05)
    else:
        await client.move_head_for(speed_rad_per_sec=0.5, duration=0.05)

    assert stub.events[-3:] == ["StopAllMotors", "control_release", "cancel_stream"]
    assert stub.stream.closed
    assert client.motor_stop_unacknowledged is not stop_acknowledged


async def test_motor_pulse_deadline_bounds_unacknowledged_rpc(monkeypatch, robot_config):
    client, stub = await _motor_client(monkeypatch, robot_config, command_blocked=True)
    pulse = asyncio.create_task(
        client.drive_wheels_for(left_wheel_mmps=10, right_wheel_mmps=10, duration=0.05, timeout=1)
    )
    await stub.command_started.wait()
    # A missing acknowledgement cannot extend a short pulse to the RPC timeout.
    await asyncio.wait_for(stub.stop_started.wait(), timeout=0.5)
    with pytest.raises(VectorTimeoutError, match="timed out"):
        await pulse
    _assert_motor_cleanup(stub)


async def test_motor_acknowledgement_time_is_deducted_from_pulse(monkeypatch, robot_config):
    client, stub = await _motor_client(monkeypatch, robot_config)
    stub.command_delay = 0.03
    wait_timeouts = []
    wait = asyncio.wait

    async def tracked_wait(tasks, **kwargs):
        wait_timeouts.append(kwargs.get("timeout"))
        return await wait(tasks, **kwargs)

    monkeypatch.setattr("pyddlvector.client.asyncio.wait", tracked_wait)
    await client.drive_wheels_for(left_wheel_mmps=10, right_wheel_mmps=10, duration=0.15, timeout=1)
    # First wait is for the RPC or control loss; second is the remaining pulse.
    assert 0 < wait_timeouts[0] <= 0.15
    assert 0 < wait_timeouts[1] < wait_timeouts[0] - 0.02
    _assert_motor_cleanup(stub)


class FakePhotoStub(FakeStub):
    def __init__(self) -> None:
        super().__init__()
        self.photo_response = protocol.PhotosInfoResponse(
            status=protocol.ResponseStatus(code=protocol.ResponseStatus.OK)
        )
        self.delete_response = protocol.DeletePhotoResponse(
            status=protocol.ResponseStatus(code=protocol.ResponseStatus.RESPONSE_RECEIVED),
            success=True,
        )
        self.photo_requests: list[tuple[protocol.PhotosInfoRequest, float | None]] = []
        self.delete_requests: list[tuple[protocol.DeletePhotoRequest, float | None]] = []

    async def PhotosInfo(
        self, request: protocol.PhotosInfoRequest, *, timeout: float | None = None
    ) -> protocol.PhotosInfoResponse:
        self.photo_requests.append((request, timeout))
        return self.photo_response

    async def DeletePhoto(
        self, request: protocol.DeletePhotoRequest, *, timeout: float | None = None
    ) -> protocol.DeletePhotoResponse:
        self.delete_requests.append((request, timeout))
        return self.delete_response


@pytest.fixture
async def photo_client(
    monkeypatch: pytest.MonkeyPatch, robot_config: RobotConfig
) -> AsyncIterator[VectorClient[FakePhotoStub]]:
    _patch_grpc(monkeypatch, FakeChannel())
    client = VectorClient(robot_config, stub_factory=lambda channel: FakePhotoStub())
    await client.connect()
    yield client
    await client.disconnect()


@pytest.mark.parametrize("ids", [(), (0, 7, 0xFFFFFFFF)])
async def test_fetch_photo_ids(photo_client, ids) -> None:
    photo_client.stub.photo_response.photo_infos.extend(
        protocol.PhotoInfo(photo_id=photo_id) for photo_id in ids
    )

    assert await fetch_photo_ids(photo_client, timeout=2.5) == ids
    assert photo_client.stub.photo_requests == [(protocol.PhotosInfoRequest(), 2.5)]
    assert not photo_client.stub.delete_requests


@pytest.mark.parametrize(
    "status",
    [
        protocol.ResponseStatus.RESPONSE_RECEIVED,
        protocol.ResponseStatus.OK,
    ],
)
@pytest.mark.parametrize("photo_id", [0, 42, 0xFFFFFFFF])
async def test_delete_photo(photo_client, status, photo_id) -> None:
    photo_client.stub.delete_response.status.code = status

    assert await delete_photo(photo_client, photo_id, timeout=3.0) is None
    assert photo_client.stub.delete_requests == [
        (protocol.DeletePhotoRequest(photo_id=photo_id), 3.0)
    ]


@pytest.mark.parametrize("photo_id", [-1, 0x100000000, True, 1.0, "1"])
async def test_delete_photo_invalid_id(photo_client, photo_id) -> None:
    with pytest.raises(VectorProtocolError, match="unsigned 32-bit"):
        await delete_photo(photo_client, photo_id)
    assert not photo_client.stub.delete_requests


@pytest.mark.parametrize(
    "status",
    [
        protocol.ResponseStatus.UNKNOWN,
        protocol.ResponseStatus.REQUEST_PROCESSING,
        protocol.ResponseStatus.NOT_FOUND,
        protocol.ResponseStatus.ERROR_UPDATE_IN_PROGRESS,
    ],
)
async def test_photo_operations_reject_incomplete_or_failed_status(photo_client, status) -> None:
    photo_client.stub.photo_response.status.code = status
    photo_client.stub.delete_response.status.code = status
    with pytest.raises(VectorProtocolError, match="PhotosInfo"):
        await fetch_photo_ids(photo_client)
    with pytest.raises(VectorProtocolError, match="DeletePhoto"):
        await delete_photo(photo_client, 42)


async def test_photo_operations_reject_forbidden_status(photo_client) -> None:
    photo_client.stub.photo_response.status.code = protocol.ResponseStatus.FORBIDDEN
    photo_client.stub.delete_response.status.code = protocol.ResponseStatus.FORBIDDEN
    with pytest.raises(VectorAuthenticationError, match="PhotosInfo"):
        await fetch_photo_ids(photo_client)
    with pytest.raises(VectorAuthenticationError, match="DeletePhoto"):
        await delete_photo(photo_client, 42)


async def test_delete_photo_rejects_unsuccessful_response(photo_client) -> None:
    photo_client.stub.delete_response.success = False
    with pytest.raises(VectorProtocolError, match="could not delete photo 42"):
        await delete_photo(photo_client, 42)


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan"), True, "2", None])
async def test_photo_operations_require_valid_timeout(photo_client, timeout) -> None:
    with pytest.raises(VectorProtocolError, match="positive finite"):
        await fetch_photo_ids(photo_client, timeout=timeout)
    with pytest.raises(VectorProtocolError, match="positive finite"):
        await delete_photo(photo_client, 42, timeout=timeout)
    assert not photo_client.stub.photo_requests
    assert not photo_client.stub.delete_requests


@pytest.mark.parametrize("method", ["PhotosInfo", "DeletePhoto"])
async def test_photo_operations_time_out(photo_client, monkeypatch, method) -> None:
    async def stalled(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(photo_client.stub, method, stalled)
    with pytest.raises(VectorTimeoutError, match=method):
        if method == "PhotosInfo":
            await fetch_photo_ids(photo_client, timeout=0.01)
        else:
            await delete_photo(photo_client, 42, timeout=0.01)


@pytest.mark.parametrize("method", ["PhotosInfo", "DeletePhoto"])
async def test_photo_operations_raise_rpc_errors(photo_client, monkeypatch, method) -> None:
    async def fails(*args, **kwargs):
        raise FakeInternalRpcError()

    monkeypatch.setattr(photo_client.stub, method, fails)
    with pytest.raises(VectorRPCError, match=method):
        if method == "PhotosInfo":
            await fetch_photo_ids(photo_client)
        else:
            await delete_photo(photo_client, 42)


class FakeFaceStub(FakeStub):
    def __init__(self) -> None:
        super().__init__()
        self.faces: dict[int, str] = {}
        self.calls: list[tuple[str, Any, float | None]] = []
        self.status = protocol.ResponseStatus(code=protocol.ResponseStatus.OK)
        self.behavior_result = protocol.BEHAVIOR_COMPLETE_STATE
        self.pending_name = ""
        self.apply_mutation = True

    async def RequestEnrolledNames(self, request, *, timeout=None):
        self.calls.append(("list", request, timeout))
        return protocol.RequestEnrolledNamesResponse(
            status=self.status,
            faces=[
                protocol.LoadedKnownFace(face_id=face_id, name=name)
                for face_id, name in self.faces.items()
            ],
        )

    async def UpdateEnrolledFaceByID(self, request, *, timeout=None):
        self.calls.append(("rename", request, timeout))
        if self.apply_mutation and self.faces[request.face_id] == request.old_name:
            self.faces[request.face_id] = request.new_name
        return protocol.UpdateEnrolledFaceByIDResponse(status=self.status)

    async def EraseEnrolledFaceByID(self, request, *, timeout=None):
        self.calls.append(("delete", request, timeout))
        if self.apply_mutation:
            self.faces.pop(request.face_id)
        return protocol.EraseEnrolledFaceByIDResponse(status=self.status)

    async def SetFaceToEnroll(self, request, *, timeout=None):
        self.calls.append(("prepare", request, timeout))
        self.pending_name = request.name
        return protocol.SetFaceToEnrollResponse(status=self.status)

    async def EnrollFace(self, request, *, timeout=None):
        self.calls.append(("enroll", request, timeout))
        if self.apply_mutation and self.behavior_result == protocol.BEHAVIOR_COMPLETE_STATE:
            self.faces[42] = self.pending_name
        return protocol.EnrollFaceResponse(status=self.status, result=self.behavior_result)

    async def CancelFaceEnrollment(self, request, *, timeout=None):
        self.calls.append(("cancel", request, timeout))
        return protocol.CancelFaceEnrollmentResponse(status=self.status)


@pytest.fixture
async def face_client(
    monkeypatch: pytest.MonkeyPatch, robot_config: RobotConfig
) -> AsyncIterator[VectorClient[FakeFaceStub]]:
    _patch_grpc(monkeypatch, FakeChannel())
    client = VectorClient(robot_config, stub_factory=lambda channel: FakeFaceStub())
    await client.connect()
    yield client
    await client.disconnect()


async def test_fetch_enrolled_faces(face_client):
    assert await fetch_enrolled_faces(face_client) == ()
    face_client.stub.faces = {7: "Example", 9: "Other"}
    assert await fetch_enrolled_faces(face_client, timeout=2.5) == (
        EnrolledFace(7, "Example"),
        EnrolledFace(9, "Other"),
    )
    assert face_client.stub.calls[-1] == ("list", protocol.RequestEnrolledNamesRequest(), 2.5)


async def test_rename_enrolled_face(face_client):
    face_client.stub.faces = {7: "Example"}
    await rename_enrolled_face(face_client, 7, "Updated", timeout=3.0)
    assert face_client.stub.calls == [
        ("list", protocol.RequestEnrolledNamesRequest(), 3.0),
        (
            "rename",
            protocol.UpdateEnrolledFaceByIDRequest(
                face_id=7, old_name="Example", new_name="Updated"
            ),
            3.0,
        ),
        ("list", protocol.RequestEnrolledNamesRequest(), 3.0),
    ]
    assert face_client.stub.faces == {7: "Updated"}


async def test_delete_enrolled_face(face_client):
    face_client.stub.faces = {7: "Example", 9: "Other"}
    await delete_enrolled_face(face_client, 7)
    assert face_client.stub.calls[1][1] == protocol.EraseEnrolledFaceByIDRequest(face_id=7)
    assert [call[0] for call in face_client.stub.calls] == ["list", "delete", "list"]
    assert face_client.stub.faces == {9: "Other"}


async def test_enroll_face(face_client):
    await enroll_face(face_client, "Example")
    assert face_client.stub.calls[1] == (
        "prepare",
        protocol.SetFaceToEnrollRequest(
            name="Example",
            observed_id=0,
            save_id=0,
            save_to_robot=True,
            say_name=False,
            use_music=False,
        ),
        60.0,
    )
    assert face_client.stub.calls[2] == ("enroll", protocol.EnrollFaceRequest(), 60.0)
    assert [call[0] for call in face_client.stub.calls] == ["list", "prepare", "enroll", "list"]


@pytest.mark.parametrize("face_id", [0, -1, 0x80000000, True, 1.0, "1"])
async def test_face_invalid_ids(face_client, face_id):
    with pytest.raises(VectorProtocolError, match="positive 32-bit"):
        await rename_enrolled_face(face_client, face_id, "New")
    with pytest.raises(VectorProtocolError, match="positive 32-bit"):
        await delete_enrolled_face(face_client, face_id)
    assert not face_client.stub.calls


@pytest.mark.parametrize("name", ["", " ", " leading", "trailing ", "a\nb", None, 1])
async def test_face_invalid_names(face_client, name):
    with pytest.raises(VectorProtocolError, match="Face name"):
        await rename_enrolled_face(face_client, 7, name)
    with pytest.raises(VectorProtocolError, match="Face name"):
        await enroll_face(face_client, name)
    assert not face_client.stub.calls


async def test_unknown_face_and_name_conflicts(face_client):
    face_client.stub.faces = {7: "Example", 9: "Other"}
    with pytest.raises(VectorProtocolError, match="not enrolled"):
        await delete_enrolled_face(face_client, 8)
    with pytest.raises(VectorProtocolError, match="not enrolled"):
        await rename_enrolled_face(face_client, 8, "New")
    with pytest.raises(VectorProtocolError, match="already enrolled"):
        await rename_enrolled_face(face_client, 7, "other")
    with pytest.raises(VectorProtocolError, match="already enrolled"):
        await enroll_face(face_client, "example")
    assert all(call[0] == "list" for call in face_client.stub.calls)


@pytest.mark.parametrize(
    "status",
    [
        protocol.ResponseStatus.UNKNOWN,
        protocol.ResponseStatus.REQUEST_PROCESSING,
        protocol.ResponseStatus.NOT_FOUND,
        protocol.ResponseStatus.ERROR_UPDATE_IN_PROGRESS,
    ],
)
async def test_enrolled_list_bad_status(face_client, status):
    face_client.stub.status.code = status
    with pytest.raises(VectorProtocolError, match="RequestEnrolledNames"):
        await fetch_enrolled_faces(face_client)


async def test_enrolled_list_forbidden(face_client):
    face_client.stub.status.code = protocol.ResponseStatus.FORBIDDEN
    with pytest.raises(VectorAuthenticationError, match="RequestEnrolledNames"):
        await fetch_enrolled_faces(face_client)


async def test_enrolled_list_rpc_error(face_client, monkeypatch):
    async def fails(*args, **kwargs):
        raise FakeInternalRpcError()

    monkeypatch.setattr(face_client.stub, "RequestEnrolledNames", fails)
    with pytest.raises(VectorRPCError, match="RequestEnrolledNames"):
        await fetch_enrolled_faces(face_client)


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan"), True, "2", None])
async def test_invalid_face_timeout(face_client, timeout):
    with pytest.raises(VectorProtocolError, match="positive finite"):
        await fetch_enrolled_faces(face_client, timeout=timeout)
    with pytest.raises(VectorProtocolError, match="positive finite"):
        await rename_enrolled_face(face_client, 7, "New", timeout=timeout)
    with pytest.raises(VectorProtocolError, match="positive finite"):
        await delete_enrolled_face(face_client, 7, timeout=timeout)
    with pytest.raises(VectorProtocolError, match="positive finite"):
        await enroll_face(face_client, "New", timeout=timeout)
    assert not face_client.stub.calls


@pytest.mark.parametrize("operation", ["rename", "delete", "enroll"])
async def test_face_change_must_be_confirmed(face_client, operation):
    face_client.stub.faces = {7: "Example"}
    face_client.stub.apply_mutation = False
    with pytest.raises(VectorTimeoutError, match="confirming"):
        if operation == "rename":
            await rename_enrolled_face(face_client, 7, "New", timeout=0.01)
        elif operation == "delete":
            await delete_enrolled_face(face_client, 7, timeout=0.01)
        else:
            await enroll_face(face_client, "New", timeout=0.01)
    assert sum(call[0] == operation for call in face_client.stub.calls) == 1


@pytest.mark.parametrize(
    "result", [protocol.BEHAVIOR_INVALID_STATE, protocol.BEHAVIOR_WONT_ACTIVATE_STATE]
)
async def test_enrollment_behavior_failure_cancels(face_client, result):
    face_client.stub.behavior_result = result
    with pytest.raises(VectorProtocolError, match="did not complete face enrollment"):
        await enroll_face(face_client, "Example")
    assert face_client.stub.calls[-1] == ("cancel", protocol.CancelFaceEnrollmentRequest(), 2.0)


async def test_enrollment_timeout_cancels(face_client, monkeypatch):
    async def stalled(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(face_client.stub, "EnrollFace", stalled)
    with pytest.raises(VectorTimeoutError, match="face enrollment"):
        await enroll_face(face_client, "Example", timeout=0.01)
    assert face_client.stub.calls[-1][0] == "cancel"


async def test_enrollment_task_cancellation_cancels(face_client, monkeypatch):
    started = asyncio.Event()

    async def stalled(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(face_client.stub, "EnrollFace", stalled)
    task = asyncio.create_task(enroll_face(face_client, "Example"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert face_client.stub.calls[-1][0] == "cancel"


@pytest.mark.parametrize("cleanup_times_out", [False, True])
async def test_enrollment_repeated_cancellation_keeps_mutation_lock(
    face_client, monkeypatch, cleanup_times_out
):
    started = asyncio.Event()
    cleanup_started = asyncio.Event()
    cleanup_finished = asyncio.Event()
    release_cleanup = asyncio.Event()
    face_client.stub.faces = {7: "Original"}

    async def stalled(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    async def cancel_enrollment(*args, **kwargs):
        cleanup_started.set()
        try:
            await release_cleanup.wait()
            return protocol.CancelFaceEnrollmentResponse(status=face_client.stub.status)
        finally:
            cleanup_finished.set()

    monkeypatch.setattr(face_client.stub, "EnrollFace", stalled)
    monkeypatch.setattr(face_client.stub, "CancelFaceEnrollment", cancel_enrollment)
    monkeypatch.setattr("pyddlvector.faces._CANCEL_TIMEOUT", 0.1)
    enrollment = asyncio.create_task(enroll_face(face_client, "Example"))
    rename = None
    try:
        await started.wait()
        enrollment.cancel()
        await cleanup_started.wait()
        enrollment.cancel()
        rename = asyncio.create_task(rename_enrolled_face(face_client, 7, "New"))
        await asyncio.sleep(0)
        assert not enrollment.done()
        assert not cleanup_finished.is_set()
        assert not rename.done()
        assert face_client._face_management_lock.locked()
        assert face_client.stub.faces == {7: "Original"}
        if not cleanup_times_out:
            release_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(enrollment, timeout=1.0)
        assert cleanup_finished.is_set()
        await asyncio.wait_for(rename, timeout=1.0)
        assert face_client.stub.faces == {7: "New"}
    finally:
        release_cleanup.set()
        if rename is not None:
            rename.cancel()
            await asyncio.gather(rename, return_exceptions=True)
        enrollment.cancel()
        await asyncio.gather(enrollment, return_exceptions=True)


async def test_enrollment_serializes_mutations(face_client):
    face_client.stub.faces = {7: "Original"}
    results = await asyncio.gather(
        rename_enrolled_face(face_client, 7, "Example"),
        enroll_face(face_client, "Example"),
        return_exceptions=True,
    )
    assert results[0] is None
    assert isinstance(results[1], VectorProtocolError)
    assert all(call[0] not in ("prepare", "enroll") for call in face_client.stub.calls)


# External audio playback uses only generated silent PCM in these tests.
def _silent_wav(*, rate=8000, frames=32, channels=1, width=2):
    import io
    import wave

    with io.BytesIO() as data:
        with wave.open(data, "wb") as writer:
            writer.setparams((channels, width, rate, frames, "NONE", "not compressed"))
            writer.writeframes(b"\x00" * frames * channels * width)
        return data.getvalue()


class _AudioControl:
    def __init__(self):
        self.writes = []
        self.queue = asyncio.Queue()
        self.closed = False
        self.grant = True

    async def write(self, request):
        kind = request.WhichOneof("request_type")
        self.writes.append(kind)
        if kind == "control_request" and self.grant:
            self.queue.put_nowait(
                protocol.BehaviorControlResponse(
                    control_granted_response=protocol.ControlGrantedResponse()
                )
            )

    async def read(self):
        return await self.queue.get()

    async def done_writing(self):
        pass

    def done(self):
        return self.closed

    def cancel(self):
        self.closed = True


class _AudioStream:
    def __init__(self):
        self.writes = []
        self.queue = asyncio.Queue()
        self.started = asyncio.Event()
        self.closed = False
        self.result = "audio_stream_playback_complete"
        self.fail_write = False

    async def write(self, request):
        kind = request.WhichOneof("audio_request_type")
        self.writes.append(request)
        if kind == "audio_stream_prepare":
            self.started.set()
            if self.fail_write:
                raise FakeInternalRpcError()
            if self.result == "audio_stream_buffer_overrun":
                self.queue.put_nowait(
                    protocol.ExternalAudioStreamResponse(
                        audio_stream_buffer_overrun=protocol.ExternalAudioStreamBufferOverrun()
                    )
                )
        if kind == "audio_stream_complete":
            if self.result == "audio_stream_playback_complete":
                self.queue.put_nowait(
                    protocol.ExternalAudioStreamResponse(
                        audio_stream_playback_complete=protocol.ExternalAudioStreamPlaybackComplete()
                    )
                )
            elif self.result == "audio_stream_playback_failyer":
                self.queue.put_nowait(
                    protocol.ExternalAudioStreamResponse(
                        audio_stream_playback_failyer=protocol.ExternalAudioStreamPlaybackFailure()
                    )
                )
            elif self.result == "eof":
                self.queue.put_nowait(grpc.aio.EOF)

    async def read(self):
        return await self.queue.get()

    async def done_writing(self):
        pass

    def done(self):
        return self.closed

    def cancel(self):
        self.closed = True


class _AudioStub(FakeStub):
    def __init__(self):
        super().__init__()
        self.control = _AudioControl()
        self.audio = _AudioStream()
        self.audio_calls = 0

    def BehaviorControl(self):
        return self.control

    def ExternalAudioStreamPlayback(self):
        self.audio_calls += 1
        return self.audio


@pytest.fixture
async def audio_client(monkeypatch, robot_config):
    _patch_grpc(monkeypatch, FakeChannel())
    stub = _AudioStub()
    client = VectorClient(robot_config, stub_factory=lambda channel: stub)
    await client.connect()
    return client, stub


@pytest.mark.parametrize("rate", [8000, 16000, 16025])
async def test_play_audio_chunking_and_control(audio_client, rate):
    from pyddlvector import play_audio

    client, stub = audio_client
    await play_audio(client, _silent_wav(rate=rate, frames=1050), volume=23)
    writes = stub.audio.writes
    assert [r.WhichOneof("audio_request_type") for r in writes] == [
        "audio_stream_prepare",
        "audio_stream_chunk",
        "audio_stream_chunk",
        "audio_stream_chunk",
        "audio_stream_complete",
    ]
    assert writes[0].audio_stream_prepare.audio_frame_rate == rate
    assert writes[0].audio_stream_prepare.audio_volume == 23
    assert [r.audio_stream_chunk.audio_chunk_size_bytes for r in writes[1:-1]] == [1024, 1024, 52]
    assert (
        b"".join(r.audio_stream_chunk.audio_chunk_samples for r in writes[1:-1]) == b"\x00" * 2100
    )
    assert stub.audio.closed and stub.control.closed
    assert stub.control.writes == ["control_request", "control_release"]


@pytest.mark.parametrize(
    "audio",
    [
        b"invalid",
        b"",
        _silent_wav(rate=7999),
        _silent_wav(rate=16026),
        _silent_wav(channels=2),
        _silent_wav(width=1),
        _silent_wav(frames=0),
        _silent_wav()[:-2],
        _silent_wav(frames=480001),
        b"\x00" * 2_000_001,
    ],
)
async def test_play_audio_rejects_bad_wav(audio_client, audio):
    from pyddlvector import play_audio

    client, stub = audio_client
    with pytest.raises(VectorProtocolError):
        await play_audio(client, audio)
    assert not stub.control.writes
    assert stub.audio_calls == 0


@pytest.mark.parametrize("volume", [-1, 101, 2.5, True])
async def test_play_audio_invalid_volume(audio_client, volume):
    from pyddlvector import play_audio

    client, stub = audio_client
    with pytest.raises(VectorProtocolError, match="volume"):
        await play_audio(client, _silent_wav(), volume=volume)
    assert not stub.control.writes


@pytest.mark.parametrize("timeout", [0, -1, 121, float("nan"), True])
async def test_play_audio_invalid_timeout(audio_client, timeout):
    from pyddlvector import play_audio

    client, stub = audio_client
    with pytest.raises(VectorProtocolError, match="timeout"):
        await play_audio(client, _silent_wav(), timeout=timeout)
    assert not stub.control.writes


@pytest.mark.parametrize(
    ("result", "error", "match"),
    [
        ("audio_stream_buffer_overrun", VectorProtocolError, "overrun"),
        ("audio_stream_playback_failyer", VectorProtocolError, "failure"),
        ("eof", VectorConnectionError, "before playback completed"),
    ],
)
async def test_play_audio_robot_failure(audio_client, result, error, match):
    from pyddlvector import play_audio

    client, stub = audio_client
    stub.audio.result = result
    with pytest.raises(error, match=match):
        await play_audio(client, _silent_wav(frames=2500))
    assert stub.audio.writes[-1].WhichOneof("audio_request_type") == "audio_stream_cancel"
    assert stub.control.writes == ["control_request", "control_release"]
    assert stub.audio.closed and stub.control.closed


async def test_play_audio_transport_failure(audio_client):
    from pyddlvector import play_audio

    client, stub = audio_client
    stub.audio.fail_write = True
    with pytest.raises(VectorRPCError, match="ExternalAudioStreamPlayback"):
        await play_audio(client, _silent_wav())
    assert stub.audio.closed and stub.control.closed
    assert stub.control.writes[-1] == "control_release"


async def test_play_audio_timeout_and_missing_completion(audio_client):
    from pyddlvector import play_audio

    client, stub = audio_client
    stub.audio.result = "none"
    with pytest.raises(VectorTimeoutError, match="playing robot audio"):
        await play_audio(client, _silent_wav(), timeout=0.02)
    assert stub.audio.writes[-1].WhichOneof("audio_request_type") == "audio_stream_cancel"
    assert stub.audio.closed and stub.control.closed


async def test_play_audio_control_grant_timeout(audio_client):
    from pyddlvector import play_audio

    client, stub = audio_client
    stub.control.grant = False
    with pytest.raises(VectorTimeoutError):
        await play_audio(client, _silent_wav(), timeout=0.02)
    assert stub.audio_calls == 0
    assert stub.control.writes == ["control_request", "control_release"]


@pytest.mark.parametrize("outcome", ["cancel", "revoke", "eof"])
async def test_play_audio_interruption(audio_client, outcome):
    from pyddlvector import play_audio

    client, stub = audio_client
    stub.audio.result = "none"
    playback = asyncio.create_task(play_audio(client, _silent_wav(frames=8000)))
    await stub.audio.started.wait()
    with pytest.raises(VectorProtocolError, match="active behavior command"):
        await play_audio(client, _silent_wav())
    if outcome == "cancel":
        playback.cancel()
        with pytest.raises(asyncio.CancelledError):
            await playback
    elif outcome == "revoke":
        stub.control.queue.put_nowait(
            protocol.BehaviorControlResponse(control_lost_event=protocol.ControlLostResponse())
        )
        with pytest.raises(VectorProtocolError, match="revoked"):
            await playback
    else:
        stub.control.queue.put_nowait(grpc.aio.EOF)
        with pytest.raises(VectorConnectionError):
            await playback
    assert stub.audio.writes[-1].WhichOneof("audio_request_type") == "audio_stream_cancel"
    assert stub.control.writes[-1] == "control_release"
    assert stub.audio.closed and stub.control.closed


async def test_play_audio_paces_chunks(audio_client):
    from pyddlvector import play_audio

    client, stub = audio_client
    start = asyncio.get_running_loop().time()
    await play_audio(client, _silent_wav(frames=4000))
    assert asyncio.get_running_loop().time() - start >= 0.24
