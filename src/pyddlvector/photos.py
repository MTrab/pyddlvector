"""Robot photo management."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable
from typing import Any

from .client import VectorClient, _check_response_status
from .exceptions import VectorProtocolError, VectorTimeoutError
from .messaging import protocol


def _validate_timeout(timeout: float) -> None:
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise VectorProtocolError("Photo RPC timeout must be a positive finite number")


async def _photo_response[ResponseT](
    response: Awaitable[ResponseT], method: str, timeout: float
) -> ResponseT:
    try:
        async with asyncio.timeout(timeout):
            result = await response
    except TimeoutError as err:
        raise VectorTimeoutError(f"RPC '{method}' timed out after {timeout:.2f}s") from err

    _check_response_status(result, method)
    if getattr(getattr(result, "status", None), "code", None) not in {
        protocol.ResponseStatus.RESPONSE_RECEIVED,
        protocol.ResponseStatus.OK,
    }:
        raise VectorProtocolError(f"Robot did not complete '{method}'")
    return result


async def fetch_photo_ids(client: VectorClient[Any], *, timeout: float = 10.0) -> tuple[int, ...]:
    """Return IDs of photos stored on the robot without downloading images."""
    _validate_timeout(timeout)
    response = await _photo_response(client.api.list_photos(timeout=timeout), "PhotosInfo", timeout)
    return tuple(photo.photo_id for photo in response.photo_infos)


async def delete_photo(client: VectorClient[Any], photo_id: int, *, timeout: float = 10.0) -> None:
    """Delete one photo by ID, raising if the robot does not confirm success."""
    _validate_timeout(timeout)
    if type(photo_id) is not int or not 0 <= photo_id <= 0xFFFFFFFF:
        raise VectorProtocolError("Photo ID must be an unsigned 32-bit integer")

    response = await _photo_response(
        client.api.delete_photo(photo_id=photo_id, timeout=timeout), "DeletePhoto", timeout
    )
    if not response.success:
        raise VectorProtocolError(f"Robot could not delete photo {photo_id}")
