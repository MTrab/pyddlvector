"""Async gRPC client for Vector robots."""

from __future__ import annotations

import asyncio
import math
import platform
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager, suppress
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast
from uuid import uuid4

import grpc

from ._rpc import DuplexStream, RequestT, _map_rpc_error
from .config import RobotConfig
from .exceptions import (
    VectorAuthenticationError,
    VectorConnectionError,
    VectorError,
    VectorProtocolError,
    VectorTimeoutError,
)
from .messaging import protocol
from .messaging.external_interface_pb2_grpc import ExternalInterfaceStub

if TYPE_CHECKING:
    from ._external_interface import ExternalInterface

StubT = TypeVar("StubT", default=ExternalInterfaceStub)
ResponseT = TypeVar("ResponseT")


class VectorClient(Generic[StubT]):
    """Maintains an authenticated gRPC channel to one Vector robot."""

    def __init__(
        self,
        robot: RobotConfig,
        *,
        stub_factory: Callable[[grpc.aio.Channel], StubT] | None = None,
        default_timeout: float = 10.0,
        channel_options: tuple[tuple[str, Any], ...] = (),
    ) -> None:
        from ._external_interface import ExternalInterface

        self._robot = robot
        self._stub_factory = (
            stub_factory
            if stub_factory is not None
            else cast(Callable[[grpc.aio.Channel], StubT], ExternalInterfaceStub)
        )
        self._api = ExternalInterface(self)
        self._default_timeout = default_timeout
        self._channel_options = channel_options
        self._lifecycle_lock = asyncio.Lock()
        self._control_lock = asyncio.Lock()
        self._face_management_lock = asyncio.Lock()
        self._motor_stop_unconfirmed = False
        self._channel: grpc.aio.Channel | None = None
        self._stub: StubT | None = None

    @property
    def api(self) -> ExternalInterface:
        """Named helpers for the bundled ExternalInterface RPCs."""
        return self._api

    @property
    def robot(self) -> RobotConfig:
        """Robot configuration backing this client."""
        return self._robot

    @property
    def connected(self) -> bool:
        """Whether a channel and stub are currently active."""
        return self._channel is not None and self._stub is not None

    @property
    def stub(self) -> StubT:
        """Return the bound gRPC stub when connected."""
        if self._stub is None:
            raise VectorConnectionError("Client is not connected")
        return self._stub

    async def connect(self, *, timeout: float | None = None) -> None:
        """Open TLS/authenticated gRPC channel using cert + guid from config."""
        async with self._lifecycle_lock:
            if self.connected:
                return

            trusted_certs = await asyncio.to_thread(self._robot.trusted_certs)
            channel_credentials = grpc.ssl_channel_credentials(root_certificates=trusted_certs)
            call_credentials = grpc.access_token_call_credentials(self._robot.guid)
            credentials = grpc.composite_channel_credentials(channel_credentials, call_credentials)

            options = self._channel_options + (("grpc.ssl_target_name_override", self._robot.name),)
            channel = grpc.aio.secure_channel(self._robot.host, credentials, options=options)
            effective_timeout = timeout if timeout is not None else self._default_timeout

            try:
                try:
                    await asyncio.wait_for(channel.channel_ready(), timeout=effective_timeout)
                except TimeoutError as err:
                    raise VectorTimeoutError(
                        f"Timed out opening the robot gRPC channel after {effective_timeout:.2f}s"
                    ) from err

                stub = self._stub_factory(channel)
                response = await self._handshake_rpc(
                    stub,
                    "ProtocolVersion",
                    protocol.ProtocolVersionRequest(
                        client_version=protocol.PROTOCOL_VERSION_CURRENT,
                        min_host_version=protocol.PROTOCOL_VERSION_MINIMUM,
                    ),
                    effective_timeout,
                )
                if response is not None:
                    if response.result != protocol.ProtocolVersionResponse.SUCCESS:
                        raise VectorProtocolError("Robot rejected protocol version negotiation")
                    if response.host_version < protocol.PROTOCOL_VERSION_MINIMUM:
                        raise VectorProtocolError("Robot host protocol version is too old")

                response = await self._handshake_rpc(
                    stub,
                    "SDKInitialization",
                    await asyncio.to_thread(_build_sdk_initialization_request),
                    effective_timeout,
                )
                _check_response_status(response, "SDKInitialization")
                self._channel, self._stub = channel, stub
            finally:
                if self._channel is not channel:
                    await channel.close()

    async def disconnect(self) -> None:
        """Close the active channel and clear stub references."""
        async with self._lifecycle_lock:
            channel = self._channel
            self._channel = None
            self._stub = None
            if channel is not None:
                await channel.close()

    def _get_rpc(self, method_name: str) -> Callable[..., Any]:
        method = getattr(self.stub, method_name, None)
        if not callable(method):
            raise VectorProtocolError(f"Stub does not expose callable RPC '{method_name}'")
        return method

    async def rpc(
        self,
        method_name: str,
        request: Any,
        *,
        timeout: float | None = None,
    ) -> Any:
        """Call a unary RPC by method name on the configured stub."""
        return await self._call_unary(
            self._get_unary_rpc(method_name), method_name, request, timeout
        )

    def _get_unary_rpc(self, method_name: str) -> Callable[..., Awaitable[Any]]:
        method = self._get_rpc(method_name)
        if isinstance(
            method, grpc.aio.UnaryStreamMultiCallable | grpc.aio.StreamStreamMultiCallable
        ):
            raise VectorProtocolError(f"RPC '{method_name}' returns a stream")
        return method

    async def _call_unary(
        self,
        method: Callable[..., Awaitable[ResponseT]],
        method_name: str,
        request: Any,
        timeout: float | None,
    ) -> ResponseT:
        effective_timeout = timeout if timeout is not None else self._default_timeout
        try:
            return await method(request, timeout=effective_timeout)
        except TimeoutError as err:
            raise VectorTimeoutError(
                f"RPC '{method_name}' timed out after {effective_timeout:.2f}s"
            ) from err
        except grpc.RpcError as err:
            raise _map_rpc_error(err, method_name) from err

    async def run(
        self,
        rpc: Callable[..., Awaitable[ResponseT]],
        request: Any,
        *,
        timeout: float | None = None,
    ) -> ResponseT:
        """Call a provided stub method directly for typed usage in integrations."""
        if not self.connected:
            raise VectorConnectionError("Client is not connected")

        return await self._call_unary(rpc, getattr(rpc, "__name__", "<rpc>"), request, timeout)

    async def unary_unary(
        self,
        path: str,
        request: Any,
        *,
        request_serializer: Callable[[Any], bytes],
        response_deserializer: Callable[[bytes], ResponseT],
        timeout: float | None = None,
    ) -> ResponseT:
        """Invoke a unary gRPC endpoint by fully-qualified RPC path."""
        if not self.connected or self._channel is None:
            raise VectorConnectionError("Client is not connected")

        rpc = self._channel.unary_unary(
            path,
            request_serializer=request_serializer,
            response_deserializer=response_deserializer,
        )
        return await self._call_unary(rpc, path, request, timeout)

    async def iter_rpc(
        self,
        method_name: str,
        request: Any,
        *,
        read_timeout: float | None = None,
    ) -> AsyncGenerator[Any]:
        """Read a server stream with an idle timeout and cancel it on close."""
        method = self._get_rpc(method_name)
        if isinstance(
            method,
            grpc.aio.UnaryUnaryMultiCallable
            | grpc.aio.StreamUnaryMultiCallable
            | grpc.aio.StreamStreamMultiCallable,
        ):
            raise VectorProtocolError(f"RPC '{method_name}' is not a server-streaming RPC")
        effective_timeout = read_timeout if read_timeout is not None else self._default_timeout
        stream = method(request)
        try:
            while True:
                response = await asyncio.wait_for(stream.read(), effective_timeout)
                if response is grpc.aio.EOF:
                    return
                yield response
        except TimeoutError as err:
            raise VectorTimeoutError(f"RPC '{method_name}' stopped sending responses") from err
        except grpc.RpcError as err:
            raise _map_rpc_error(err, method_name) from err
        finally:
            stream.cancel()

    @asynccontextmanager
    async def _duplex_rpc(
        self,
        method_name: str,
        request_type: type[RequestT],
        *,
        timeout: float | None,
    ) -> AsyncGenerator[DuplexStream[RequestT, Any]]:
        method = self._get_rpc(method_name)
        idle_timeout = self._default_timeout if timeout is None else timeout
        call = method()
        try:
            yield DuplexStream(call, method_name, request_type, idle_timeout)
        finally:
            call.cancel()

    async def iter_events(
        self,
        request: protocol.EventRequest | None = None,
        *,
        read_timeout: float | None = None,
    ) -> AsyncGenerator[protocol.Event]:
        """Read EventStream payloads using a unique connection ID by default."""
        event_request = protocol.EventRequest()
        if request is not None:
            event_request.CopyFrom(request)
        if not event_request.connection_id:
            event_request.connection_id = uuid4().hex
        async with aclosing(
            self.iter_rpc("EventStream", event_request, read_timeout=read_timeout)
        ) as responses:
            async for response in responses:
                _check_response_status(response, "EventStream")
                if response.event.WhichOneof("event_type") is not None:
                    yield response.event

    async def run_with_behavior_control(
        self,
        method_name: str,
        request: Any,
        *,
        priority: int = protocol.ControlRequest.DEFAULT,
        timeout: float | None = None,
    ) -> Any:
        """Run one unary RPC after control is granted and release control on exit."""
        effective_timeout = timeout if timeout is not None else self._default_timeout
        async with self._control_lock:
            method = self._get_unary_rpc(method_name)
            stream = self._get_rpc("BehaviorControl")()
            command = None
            loss = None
            try:
                async with asyncio.timeout(effective_timeout):
                    await stream.write(
                        protocol.BehaviorControlRequest(
                            control_request=protocol.ControlRequest(priority=priority)
                        )
                    )
                    await _wait_for_control(stream, granted=True)

                loss = asyncio.create_task(_wait_for_control(stream, granted=False))
                await asyncio.sleep(0)
                if loss.done():
                    await loss
                    raise VectorProtocolError("Robot revoked behavior control")

                command = asyncio.create_task(
                    self._call_unary(method, method_name, request, timeout)
                )
                done, _ = await asyncio.wait((command, loss), return_when=asyncio.FIRST_COMPLETED)
                if loss in done:
                    await loss
                    raise VectorProtocolError("Robot revoked behavior control")
                response = await command
                _check_response_status(response, method_name)
                return response
            except TimeoutError as err:
                raise VectorTimeoutError("Timed out waiting for robot behavior control") from err
            except grpc.RpcError as err:
                raise _map_rpc_error(err, "BehaviorControl") from err
            finally:
                if command is not None:
                    command.cancel()
                try:
                    if loss is not None and not stream.done():
                        with suppress(TimeoutError, grpc.RpcError):
                            async with asyncio.timeout(effective_timeout):
                                await stream.write(
                                    protocol.BehaviorControlRequest(
                                        control_release=protocol.ControlRelease()
                                    )
                                )
                                await stream.done_writing()
                                # Cancelling the reader before release would cancel the stream.
                                if not loss.done():
                                    await asyncio.wait((loss,))
                finally:
                    stream.cancel()
                    tasks = [task for task in (command, loss) if task is not None]
                    for task in tasks:
                        task.cancel()
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)

    @property
    def motor_stop_unacknowledged(self) -> bool:
        """Whether the last motor stop could not be acknowledged by the robot."""
        return self._motor_stop_unconfirmed

    async def drive_wheels_for(
        self,
        *,
        left_wheel_mmps: float,
        right_wheel_mmps: float,
        duration: float,
        timeout: float = 1.0,
    ) -> None:
        """Drive the wheels for a bounded pulse with conservative acceleration."""
        if not all(
            _finite_number(speed) and abs(speed) <= 50
            for speed in (left_wheel_mmps, right_wheel_mmps)
        ):
            raise VectorProtocolError("Wheel speeds must be between -50 and 50 mm/s")
        await self.run_motor_command(
            "DriveWheels",
            protocol.DriveWheelsRequest(
                left_wheel_mmps=left_wheel_mmps,
                right_wheel_mmps=right_wheel_mmps,
                left_wheel_mmps2=200,
                right_wheel_mmps2=200,
            ),
            duration=duration,
            timeout=timeout,
        )

    async def move_head_for(
        self, *, speed_rad_per_sec: float, duration: float, timeout: float = 1.0
    ) -> None:
        """Move the head for a bounded pulse."""
        if not _finite_number(speed_rad_per_sec) or abs(speed_rad_per_sec) > 1:
            raise VectorProtocolError("Head speed must be between -1 and 1 rad/s")
        await self.run_motor_command(
            "MoveHead",
            protocol.MoveHeadRequest(speed_rad_per_sec=speed_rad_per_sec),
            duration=duration,
            timeout=timeout,
        )

    async def move_lift_for(
        self, *, speed_rad_per_sec: float, duration: float, timeout: float = 1.0
    ) -> None:
        """Move the lift for a bounded pulse."""
        if not _finite_number(speed_rad_per_sec) or abs(speed_rad_per_sec) > 1:
            raise VectorProtocolError("Lift speed must be between -1 and 1 rad/s")
        await self.run_motor_command(
            "MoveLift",
            protocol.MoveLiftRequest(speed_rad_per_sec=speed_rad_per_sec),
            duration=duration,
            timeout=timeout,
        )

    async def run_motor_command(
        self,
        method_name: str,
        request: protocol.DriveWheelsRequest | protocol.MoveHeadRequest | protocol.MoveLiftRequest,
        *,
        duration: float,
        timeout: float = 1.0,
    ) -> protocol.DriveWheelsResponse | protocol.MoveHeadResponse | protocol.MoveLiftResponse:
        """Run a bounded motor pulse while holding default behavior control.

        Always attempt to stop all motors before releasing control. A robot
        that loses its connection may not receive the stop request.
        """
        _validate_motor_command(method_name, request, duration, timeout)
        # Snapshot mutable protobuf arguments before waiting for a grant.
        request = type(request).FromString(request.SerializeToString())

        if self._motor_stop_unconfirmed:
            raise VectorProtocolError(
                "Previous motor stop was not acknowledged; check the robot and request a stop"
            )
        if self._control_lock.locked():
            raise VectorProtocolError("Behavior control is already in use")
        try:
            async with asyncio.timeout(timeout):
                await self._control_lock.acquire()
        except TimeoutError as err:
            raise VectorTimeoutError("Timed out acquiring behavior control lock") from err

        try:
            if self._motor_stop_unconfirmed:
                raise VectorProtocolError(
                    "Previous motor stop was not acknowledged; check the robot and request a stop"
                )
            return await self._run_motor_pulse(method_name, request, duration, timeout)
        finally:
            self._control_lock.release()

    async def stop_motors(self, *, timeout: float = 1.0) -> None:
        """Request a stop when idle without assuming behavior control.

        Cancel and await an active motor pulse first so its own cleanup can
        stop the motors before the behavior control lock is released.
        """
        _validate_motor_timeout(timeout)
        if self._control_lock.locked():
            raise VectorProtocolError(
                "Behavior control is already in use; cancel and await the active command first"
            )
        try:
            async with asyncio.timeout(timeout):
                await self._control_lock.acquire()
        except TimeoutError as err:
            raise VectorTimeoutError("Timed out acquiring behavior control lock") from err

        try:
            self._motor_stop_unconfirmed = True
            try:
                method = self._get_unary_rpc("StopAllMotors")
            except VectorError as err:
                raise VectorProtocolError(
                    "StopAllMotors was not acknowledged; check the robot immediately"
                ) from err
            await self._stop_motors(method, timeout)
        finally:
            self._control_lock.release()

    async def _run_motor_pulse(
        self,
        method_name: str,
        request: Any,
        duration: float,
        timeout: float,
    ) -> Any:
        method = self._get_unary_rpc(method_name)
        # Do not begin movement if the stop RPC is unavailable.
        stop_method = self._get_unary_rpc("StopAllMotors")
        stream = self._get_rpc("BehaviorControl")()
        command: asyncio.Task[Any] | None = None
        loss: asyncio.Task[None] | None = None
        try:
            async with asyncio.timeout(timeout):
                await stream.write(
                    protocol.BehaviorControlRequest(
                        control_request=protocol.ControlRequest(
                            priority=protocol.ControlRequest.DEFAULT
                        )
                    )
                )
                await _wait_for_control(stream, granted=True)

            loss = asyncio.create_task(_wait_for_control(stream, granted=False))
            # Process any control loss already waiting on the stream before
            # sending a motor command.
            await asyncio.sleep(0)
            if loss.done():
                await loss
                raise VectorProtocolError("Robot revoked behavior control")
            loop = asyncio.get_running_loop()
            deadline = loop.time() + duration
            command = asyncio.create_task(
                self._call_unary(method, method_name, request, min(timeout, duration))
            )
            done, _ = await asyncio.wait(
                (command, loss),
                timeout=min(timeout, max(0, deadline - loop.time())),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if loss in done:
                await loss
                raise VectorProtocolError("Robot revoked behavior control")
            if command not in done:
                raise VectorTimeoutError(f"Motor RPC '{method_name}' timed out")
            response = command.result()
            _check_motor_ack(response, method_name)

            # The robot may start moving before replying to the motor RPC.
            # Do not extend the pulse deadline by the time spent awaiting it.
            remaining = deadline - loop.time()
            if remaining > 0:
                done, _ = await asyncio.wait((loss,), timeout=remaining)
                if loss in done:
                    await loss
                    raise VectorProtocolError("Robot revoked behavior control")
            return response
        except TimeoutError as err:
            raise VectorTimeoutError("Timed out waiting for robot behavior control") from err
        except grpc.RpcError as err:
            raise _map_rpc_error(err, "BehaviorControl") from err
        finally:
            # Keep control until the stop request and release attempt finish,
            # even if the caller is cancelled again during cleanup.
            cleanup = asyncio.create_task(
                self._finish_motor_pulse(stream, command, loss, stop_method, timeout)
            )
            cancelled = False
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    cancelled = True
            cleanup.result()
            if cancelled:
                raise asyncio.CancelledError

    async def _stop_motors(self, method: Callable[..., Awaitable[Any]], timeout: float) -> None:
        self._motor_stop_unconfirmed = True
        try:
            async with asyncio.timeout(timeout):
                response = await self._call_unary(
                    method, "StopAllMotors", protocol.StopAllMotorsRequest(), timeout
                )
                _check_motor_ack(response, "StopAllMotors")
            self._motor_stop_unconfirmed = False
        except (Exception, asyncio.CancelledError) as err:
            raise VectorProtocolError(
                "StopAllMotors was not acknowledged; check the robot immediately"
            ) from err

    async def _finish_motor_pulse(
        self,
        stream: grpc.aio.StreamStreamCall,
        command: asyncio.Task[Any] | None,
        loss: asyncio.Task[None] | None,
        stop_method: Callable[..., Awaitable[Any]],
        timeout: float,
    ) -> None:
        try:
            if command is not None:
                # The command may have reached the robot even if its response
                # failed or timed out. Cancel the outstanding RPC, then stop.
                command.cancel()
                await asyncio.sleep(0)
                await self._stop_motors(stop_method, timeout)
        finally:
            try:
                if not stream.done():
                    with suppress(
                        TimeoutError, grpc.RpcError, grpc.aio.UsageError, asyncio.InvalidStateError
                    ):
                        async with asyncio.timeout(timeout):
                            await stream.write(
                                protocol.BehaviorControlRequest(
                                    control_release=protocol.ControlRelease()
                                )
                            )
                            await stream.done_writing()
                            if loss is not None and not loss.done():
                                await asyncio.wait((loss,))
            finally:
                stream.cancel()
                tasks = [task for task in (command, loss) if task is not None]
                for task in tasks:
                    task.cancel()
                # gRPC cancellation normally completes immediately; consume
                # exceptions without extending the cleanup deadline.
                if tasks:
                    done, pending = await asyncio.wait(tasks, timeout=timeout)
                    for task in done:
                        _consume_motor_task(task)
                    for task in pending:
                        task.add_done_callback(_consume_motor_task)
                    if command in pending:
                        self._motor_stop_unconfirmed = True
                        raise VectorProtocolError(
                            "Motor RPC did not cancel; check the robot immediately"
                        )

    @staticmethod
    async def _handshake_rpc(stub: StubT, method_name: str, request: Any, timeout: float) -> Any:
        method = getattr(stub, method_name, None)
        if method is None:
            return None
        if not callable(method):
            raise VectorProtocolError(f"Stub attribute '{method_name}' is not callable")
        try:
            return await asyncio.wait_for(method(request, timeout=timeout), timeout=timeout)
        except TimeoutError as err:
            raise VectorTimeoutError(f"RPC '{method_name}' timed out after {timeout:.2f}s") from err
        except grpc.RpcError as err:
            if err.code() == grpc.StatusCode.UNIMPLEMENTED:
                return None
            raise _map_rpc_error(err, method_name) from err


async def _wait_for_control(stream: grpc.aio.StreamStreamCall, *, granted: bool) -> None:
    while (response := await stream.read()) is not grpc.aio.EOF:
        response_type = response.WhichOneof("response_type")
        if granted and response_type == "control_granted_response":
            return
        if response_type in {"control_lost_event", "reserved_control_lost_event"}:
            if granted:
                raise VectorProtocolError("Robot did not grant behavior control")
            return
    raise VectorConnectionError("Robot closed the behavior control stream")


def _validate_motor_timeout(timeout: float) -> None:
    if not _finite_number(timeout) or not 0.05 <= timeout <= 1.0:
        raise VectorProtocolError("Motor RPC timeout must be between 0.05 and 1 second")


def _finite_number(value: object) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _validate_motor_command(
    method_name: str,
    request: protocol.DriveWheelsRequest | protocol.MoveHeadRequest | protocol.MoveLiftRequest,
    duration: float,
    timeout: float,
) -> None:
    _validate_motor_timeout(timeout)
    if not _finite_number(duration) or not 0.05 <= duration <= 1.0:
        raise VectorProtocolError("Motor duration must be between 0.05 and 1 second")
    if method_name == "DriveWheels" and isinstance(request, protocol.DriveWheelsRequest):
        speeds = (request.left_wheel_mmps, request.right_wheel_mmps)
        accelerations = (request.left_wheel_mmps2, request.right_wheel_mmps2)
        if not all(math.isfinite(speed) and abs(speed) <= 50 for speed in speeds):
            raise VectorProtocolError("Wheel speeds must be between -50 and 50 mm/s")
        if not all(math.isfinite(accel) and 0 < accel <= 200 for accel in accelerations):
            raise VectorProtocolError("Wheel accelerations must be positive and at most 200 mm/s²")
    elif (method_name == "MoveHead" and isinstance(request, protocol.MoveHeadRequest)) or (
        method_name == "MoveLift" and isinstance(request, protocol.MoveLiftRequest)
    ):
        speed = request.speed_rad_per_sec
        if not math.isfinite(speed) or abs(speed) > 1:
            raise VectorProtocolError("Head and lift speeds must be between -1 and 1 rad/s")
    else:
        raise VectorProtocolError("Unsupported motor command or request type")


def _check_motor_ack(response: Any, method_name: str) -> None:
    _check_response_status(response, method_name)
    # The gateway may report REQUEST_PROCESSING once it has sent the motor
    # command to the engine. Acknowledgement does not prove physical motion.
    if getattr(getattr(response, "status", None), "code", None) not in {
        protocol.ResponseStatus.RESPONSE_RECEIVED,
        protocol.ResponseStatus.REQUEST_PROCESSING,
        protocol.ResponseStatus.OK,
    }:
        raise VectorProtocolError(f"Robot did not acknowledge '{method_name}'")


def _consume_motor_task(task: asyncio.Task[Any]) -> None:
    with suppress(asyncio.CancelledError):
        task.exception()


def _check_response_status(response: Any, method_name: str) -> None:
    """Raise for explicit failures in Vector's generic protobuf status."""
    code = getattr(getattr(response, "status", None), "code", None)
    if code == protocol.ResponseStatus.FORBIDDEN:
        raise VectorAuthenticationError(f"Robot refused authorization for '{method_name}'")
    if code in (
        protocol.ResponseStatus.NOT_FOUND,
        protocol.ResponseStatus.ERROR_UPDATE_IN_PROGRESS,
    ):
        status_name = protocol.ResponseStatus.StatusCode.Name(code)
        raise VectorProtocolError(f"Robot rejected '{method_name}': {status_name}")


def _build_sdk_initialization_request() -> protocol.SDKInitializationRequest:
    try:
        module_version = version("pyddlvector")
    except PackageNotFoundError:
        module_version = ""
    return protocol.SDKInitializationRequest(
        sdk_module_version=module_version,
        python_version=platform.python_version(),
        python_implementation=platform.python_implementation(),
        os_version=platform.platform(),
        cpu_version=platform.machine(),
    )
