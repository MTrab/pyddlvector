"""Management of face enrollment records stored by the robot."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from .client import VectorClient, _check_response_status
from .exceptions import VectorError, VectorProtocolError, VectorTimeoutError
from .messaging import protocol

_CONFIRM_INTERVAL = 0.25
_CANCEL_TIMEOUT = 2.0


@dataclass(frozen=True, slots=True)
class EnrolledFace:
    """An enrollment record's ID and name; no face image or biometric data."""

    face_id: int
    name: str


def _validate_timeout(timeout: float) -> None:
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise VectorProtocolError("Face management timeout must be a positive finite number")


def _validate_face_id(face_id: int) -> None:
    if type(face_id) is not int or not 1 <= face_id <= 0x7FFFFFFF:
        raise VectorProtocolError("Face ID must be a positive 32-bit integer")


def _validate_name(name: str) -> None:
    if type(name) is not str or not name or name != name.strip() or not name.isprintable():
        raise VectorProtocolError(
            "Face name must be nonempty printable text without outer whitespace"
        )


def _check_name_conflict(
    faces: tuple[EnrolledFace, ...], name: str, *, exclude_id: int | None = None
) -> None:
    if any(
        face.face_id != exclude_id and face.name.casefold() == name.casefold() for face in faces
    ):
        raise VectorProtocolError("Name is already enrolled")


def _require_face(faces: tuple[EnrolledFace, ...], face_id: int) -> EnrolledFace:
    for face in faces:
        if face.face_id == face_id:
            return face
    raise VectorProtocolError("Face ID is not enrolled")


async def _response[ResponseT](response: Awaitable[ResponseT], method: str) -> ResponseT:
    result = await response
    _check_response_status(result, method)
    if getattr(getattr(result, "status", None), "code", None) not in {
        protocol.ResponseStatus.RESPONSE_RECEIVED,
        protocol.ResponseStatus.OK,
    }:
        raise VectorProtocolError(f"Robot did not complete '{method}'")
    return result


async def _read_faces(client: VectorClient[Any], timeout: float) -> tuple[EnrolledFace, ...]:
    response = await _response(
        client.api.list_enrolled_faces(timeout=timeout), "RequestEnrolledNames"
    )
    return tuple(EnrolledFace(face.face_id, face.name) for face in response.faces)


async def fetch_enrolled_faces(
    client: VectorClient[Any], *, timeout: float = 10.0
) -> tuple[EnrolledFace, ...]:
    """List enrolled face IDs and names without reading a camera stream."""
    _validate_timeout(timeout)
    try:
        async with asyncio.timeout(timeout):
            return await _read_faces(client, timeout)
    except TimeoutError as err:
        raise VectorTimeoutError("Timed out listing enrolled faces") from err


async def _confirm_faces(
    client: VectorClient[Any],
    timeout: float,
    confirmed: Callable[[tuple[EnrolledFace, ...]], bool],
) -> None:
    # The interface acknowledgement can precede application of the change.
    # Only read back the records; never retry the mutation.
    while not confirmed(await _read_faces(client, timeout)):  # noqa: ASYNC110
        await asyncio.sleep(_CONFIRM_INTERVAL)


async def rename_enrolled_face(
    client: VectorClient[Any], face_id: int, new_name: str, *, timeout: float = 10.0
) -> None:
    """Rename an existing record and verify its name in a fresh list."""
    _validate_timeout(timeout)
    _validate_face_id(face_id)
    _validate_name(new_name)
    try:
        async with asyncio.timeout(timeout), client._face_management_lock:
            faces = await _read_faces(client, timeout)
            face = _require_face(faces, face_id)
            _check_name_conflict(faces, new_name, exclude_id=face_id)
            if face.name == new_name:
                return
            await _response(
                client.api.rename_enrolled_face(
                    face_id=face_id, old_name=face.name, new_name=new_name, timeout=timeout
                ),
                "UpdateEnrolledFaceByID",
            )
            await _confirm_faces(
                client,
                timeout,
                lambda enrolled: any(
                    face.face_id == face_id and face.name == new_name for face in enrolled
                ),
            )
    except TimeoutError as err:
        raise VectorTimeoutError("Timed out confirming face rename") from err


async def delete_enrolled_face(
    client: VectorClient[Any], face_id: int, *, timeout: float = 10.0
) -> None:
    """Delete an existing enrollment and verify that the ID is no longer listed."""
    _validate_timeout(timeout)
    _validate_face_id(face_id)
    try:
        async with asyncio.timeout(timeout), client._face_management_lock:
            _require_face(await _read_faces(client, timeout), face_id)
            await _response(
                client.api.erase_enrolled_face(face_id=face_id, timeout=timeout),
                "EraseEnrolledFaceByID",
            )
            await _confirm_faces(
                client, timeout, lambda enrolled: all(face.face_id != face_id for face in enrolled)
            )
    except TimeoutError as err:
        raise VectorTimeoutError("Timed out confirming face deletion") from err


async def _cancel_enrollment(client: VectorClient[Any]) -> None:
    # Best-effort cleanup, including after a lost response. No retry.
    async def cancel() -> None:
        with suppress(VectorError, TimeoutError):
            async with asyncio.timeout(_CANCEL_TIMEOUT):
                await _response(
                    client.api.cancel_face_enrollment(timeout=_CANCEL_TIMEOUT),
                    "CancelFaceEnrollment",
                )

    # Keep the face mutation lock until the bounded cancellation attempt
    # finishes, including if the caller is cancelled again.
    cleanup = asyncio.create_task(cancel())
    cancelled = False
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            cancelled = True
    cleanup.result()
    if cancelled:
        raise asyncio.CancelledError


async def enroll_face(client: VectorClient[Any], name: str, *, timeout: float = 60.0) -> None:
    """Enroll the next observed face with consent and verify the resulting record.

    Requires firmware supporting EnrollFace (v1.7). Ensure only the consenting
    intended person is in view. Failure/cancellation attempts a bounded cancel.
    """
    _validate_timeout(timeout)
    _validate_name(name)
    try:
        async with asyncio.timeout(timeout), client._face_management_lock:
            _check_name_conflict(await _read_faces(client, timeout), name)
            enrollment_pending = True
            try:
                await _response(
                    client.api.set_face_to_enroll(
                        name=name,
                        observed_id=0,
                        save_id=0,
                        save_to_robot=True,
                        say_name=False,
                        use_music=False,
                        timeout=timeout,
                    ),
                    "SetFaceToEnroll",
                )
                response = await _response(client.api.enroll_face(timeout=timeout), "EnrollFace")
                if response.result != protocol.BEHAVIOR_COMPLETE_STATE:
                    raise VectorProtocolError("Robot did not complete face enrollment")
                enrollment_pending = False
                await _confirm_faces(
                    client, timeout, lambda enrolled: any(face.name == name for face in enrolled)
                )
            finally:
                if enrollment_pending:
                    await _cancel_enrollment(client)
    except TimeoutError as err:
        raise VectorTimeoutError("Timed out confirming face enrollment") from err
