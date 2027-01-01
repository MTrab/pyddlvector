# pyddlvector

Async-first Python communication module for Digital Dream Labs / Anki Vector.

`pyddlvector` is designed as a reusable transport/client layer that Home Assistant can consume, while keeping Home Assistant-specific logic outside the core package.

## Goals

- Async-first robot communication APIs
- Deterministic connection lifecycle with explicit timeouts
- Typed, actionable exceptions for integration consumers
- Runtime provisioning support (`wirepod` and `official`)
- Bundled protobuf/gRPC messaging modules (`pyddlvector.messaging`)

## Python and Tooling

- Python: `3.13+`
- Package manager/build: `poetry`
- Tests: `pytest`, `pytest-asyncio`
- Lint/format: `ruff`

The runtime supports Protobuf 5.29.3 through 7.x. Pillow is a development
dependency used by the NavMap HTTP example for JPEG output.

## Installation

### From source (development)

```bash
git clone https://github.com/MTrab/pyddlvector.git
cd pyddlvector
poetry install
```

### In another project

Pinning directly from Git is supported:

```text
pyddlvector@git+https://github.com/MTrab/pyddlvector.git@main
```

## Package Layout

- `src/pyddlvector/client.py`: async gRPC client (`VectorClient`)
- `src/pyddlvector/config.py`: robot config model and optional SDK INI loader
- `src/pyddlvector/fleet.py`: multi-robot lifecycle helper
- `src/pyddlvector/provisioning.py`: runtime provisioning flow
- `src/pyddlvector/settings.py`: settings parsing + master volume utilities
- `src/pyddlvector/statistics.py`: lifetime statistics parsing
- `src/pyddlvector/stimulation.py`: stimulation payload parsing
- `src/pyddlvector/camera.py`: camera frame extraction helper
- `src/pyddlvector/messaging/`: bundled generated protobuf + gRPC stubs

## Public API Snapshot

Imported from `pyddlvector` top-level:

- `RobotConfig`, `SdkConfigStore`
- `VectorClient`, `VectorFleet`
- `provision_runtime_robot`
- `fetch_lifetime_statistics`, `parse_lifetime_statistics_jdoc`
- `fetch_master_volume`, `update_master_volume`, `normalize_master_volume`
- `RobotPreferences`, `fetch_robot_preferences`, `update_robot_preferences` (locale, clock format, temperature unit, button wakeword, default location and time zone)
- `parse_stimulation_info`
- `extract_camera_frame`
- `extract_nav_map_frame`, `iter_nav_map_frames`, `nav_map_robot_pose_from_state`
- `messaging`
- Exception types under `pyddlvector.exceptions`

## NavMap Rendering Legend

Used by `extract_nav_map_frame` and `iter_nav_map_frames`.

Note: `NavMapFeed` itself does not expose a dedicated charger nav-node type. Charger visualization is an overlay when a charger pose is available from object events.

### Nav node colors

| Nav node type | Human label | Hex | RGB | Meaning |
|---|---|---|---|---|
| `NAV_NODE_UNKNOWN` | Unknown / unmapped | `#181C23` | `24,28,35` | Area without reliable classification yet |
| `NAV_NODE_CLEAR_OF_OBSTACLE` | Clear floor | `#D4E0E7` | `212,224,231` | Free path; no obstacle detected |
| `NAV_NODE_CLEAR_OF_CLIFF` | Cliff-safe floor | `#B3CDE0` | `179,205,224` | Floor marked safe with respect to cliffs |
| `NAV_NODE_OBSTACLE_CUBE` | Cube obstacle | `#FABF57` | `250,191,87` | Obstacle related to cube/lightcube |
| `NAV_NODE_OBSTACLE_PROXIMITY` | Proximity obstacle | `#E05F5F` | `224,95,95` | Obstacle detected by proximity sensor |
| `NAV_NODE_OBSTACLE_PROXIMITY_EXPLORED` | Explored obstacle | `#BF7858` | `191,120,88` | Previously observed proximity obstacle |
| `NAV_NODE_OBSTACLE_UNRECOGNIZED` | Unknown obstacle | `#B278BC` | `178,120,188` | Obstacle detected but not classified |
| `NAV_NODE_CLIFF` | Cliff / drop | `#141418` | `20,20,24` | Cliff/drop area the robot should avoid |
| `NAV_NODE_INTERESTING_EDGE` | Interesting edge | `#78D9C3` | `120,217,195` | Edge considered relevant by the system |
| `NAV_NODE_NON_INTERESTING_EDGE` | Non-interesting edge | `#7391A3` | `115,145,163` | Edge considered less relevant |

### Robot overlay colors

When `RobotState.pose` is in the same `origin_id` as the nav map:

| Overlay element | Human label | Hex | RGB | Meaning |
|---|---|---|---|---|
| `Robot marker core` | Robot center | `#FF00FF` | `255,0,255` | Robot position (center point) |
| `Robot marker outline` | Marker ring | `#FFFFFF` | `255,255,255` | High-contrast outline around center |
| `Robot front arrow` | Front direction arrow | `#000000` | `0,0,0` | Small arrow on the marker ring indicating front direction |

### Charger overlay colors

When charger pose is available in the same `origin_id` as the nav map:

| Overlay element | Human label | Hex | RGB | Meaning |
|---|---|---|---|---|
| `Charger marker core` | Charger center | `#00B4FF` | `0,180,255` | Charger position overlay |
| `Charger marker outline` | Charger ring | `#000000` | `0,0,0` | Contrast outline around charger marker |

## Quickstart: Async Client

```python
import asyncio

from contextlib import aclosing

from pyddlvector import RobotConfig, VectorClient


async def main() -> None:
    robot = RobotConfig.from_runtime(
        serial="00908e7e",
        name="Vector-T3X9",
        ip="192.168.1.201",
        guid="<GUID>",
        cert_file="/path/to/Vector-T3X9-00908e7e.cert",
    )

    client = VectorClient(robot, default_timeout=10.0)

    await client.connect(timeout=10.0)
    try:
        battery = await client.api.get_battery_state()
        firmware = await client.api.get_firmware_version()
        print(battery.battery_volts, firmware.os_version)

        async with aclosing(client.iter_events()) as events:
            event = await anext(events)
            print(event.WhichOneof("event_type"))
    finally:
        await client.disconnect()


asyncio.run(main())
```

### Photos

List IDs without downloading image data; the length of the result is the photo
count. Delete a photo by its ID from that list.

```python
from pyddlvector import delete_photo, fetch_photo_ids

photo_ids = await fetch_photo_ids(client)
print(len(photo_ids))

# Deletes the selected photo permanently from the robot.
# await delete_photo(client, photo_ids[0])
```

Both helpers have a finite timeout (10 seconds by default) and raise a
`VectorError` on an unsuccessful RPC, including when a deletion is not confirmed.

### Face enrollment management

`fetch_enrolled_faces(client)` lists enrollment IDs and names without
downloading images or face templates. `rename_enrolled_face(client, face_id,
new_name)` and `delete_enrolled_face(client, face_id)` verify changes by
reading the list again. Names must be unique (case-insensitive).

`enroll_face(client, name)` uses the documented SetFaceToEnroll and EnrollFace
RPCs (firmware v1.7 or later). Only start enrollment with the person's consent
and when that person is the only one in view. The robot stores the enrollment
locally; the helper does not retrieve any face images or templates.

Enrollment succeeds only after the robot reports completion and the requested
name appears in the list. The operation has a 60-second default timeout;
the other helpers default to 10 seconds. An interrupted or unsuccessful
enrollment attempts cancellation for up to two additional seconds. If an RPC
fails or a change cannot be confirmed, check the robot's records before retrying.

### Named RPC helpers

`client.api` provides one helper per RPC in the bundled service. Helper names,
their source RPCs, and request and response types are listed in the
[RPC catalogue](docs/ROBOT_CAPABILITY_MAP.md#4-komplet-rpc-funktionskatalog-86-stk).
Request fields are keyword arguments. Nested messages accept dictionaries, and
enums accept their protobuf name or number. Omitted fields follow protobuf
defaults. Responses retain the corresponding protobuf types, including any
operation-specific result, status, or action state.

```python
await client.api.update_settings(settings={"master_volume": "MUTE"})
photos = await client.api.list_photos()

async with aclosing(client.api.iter_camera_feed(read_timeout=5)) as frames:
    response = await anext(frames)
    print(response.image_id)
```

Server-streaming helpers return async iterators. Use `aclosing` when stopping
early. `read_timeout` applies to each read. For parsed NavMap frames with
reconnection, use `iter_nav_map_frames`.

`open_behavior_control()` and `open_audio_playback()` open bidirectional
streams with `async with`. Use `send(**fields)` to write requests, `read()` or
`async for` for responses, and `finish_sending()` to close the request side
while continuing to receive responses. Commands that require behavior control
must run while control is granted. Each read and write has its own timeout.

```python
async with client.api.open_behavior_control() as control:
    await control.send(control_request={"priority": "DEFAULT"})
    async for response in control:
        if response.HasField("control_granted_response"):
            # Run a command that requires control here.
            await control.send(control_release={})
            await control.finish_sending()
            break
```

### Bounded manual motor control

For manual control, use the bounded helpers rather than sending raw motor
RPCs that can leave a speed command active:

```python
await client.drive_wheels_for(left_wheel_mmps=25, right_wheel_mmps=25, duration=0.25)
await client.stop_motors()
```

`drive_wheels_for` accepts wheel speeds from -50 to 50 mm/s, using 200
mm/s² acceleration. `move_head_for` and `move_lift_for` accept angular
speeds from -1 to 1 rad/s. Durations and RPC timeouts must each be between
0.05 and 1 second. A pulse uses default behavior control and starts its
duration deadline when dispatching the motor RPC, not when the robot
acknowledges it. An overdue acknowledgement or loss of control triggers
cleanup immediately. Cleanup attempts `StopAllMotors` before releasing
control. Competing pulses are
rejected. If a stop is not acknowledged, new pulses on the client are
blocked until an explicit `stop_motors` call is acknowledged. Cancel and
await an active pulse before calling `stop_motors`; the pulse's own cleanup
attempts a stop. The explicit stop helper only operates while behavior
control is idle and prevents a new pulse from starting until it returns.

**Physical safety:** supervise every movement, use a clear flat floor away
from edges, pets and obstacles, and keep the robot within reach. These are
network commands, not a physical emergency stop. An acknowledgement does
not verify the motors actually stopped, and a lost connection may prevent
delivery of the stop request. Check the robot immediately if a stop fails.

## Quickstart: Runtime Provisioning

```python
import asyncio

from pyddlvector import messaging, provision_runtime_robot


def auth_request_factory(session_id: str, client_name: str):
    return messaging.protocol.UserAuthenticationRequest(
        user_session_id=session_id.encode("utf-8"),
        client_name=client_name.encode("utf-8"),
    )


async def main() -> None:
    robot = await provision_runtime_robot(
        mode="wirepod",  # or "official"
        name="Vector-T3X9",
        ip="192.168.1.201",
        serial="00908e7e",
        wirepod_url="http://192.168.1.50:8080",  # wirepod mode
        # username="you@example.com",            # official mode
        # password="secret",                     # official mode
        stub_factory=lambda channel: messaging.client.ExternalInterfaceStub(channel),
        request_factory=auth_request_factory,
        timeout=10.0,
    )
    return robot


asyncio.run(main())
```

Wire-pod provisioning tries the configured server when `wirepod_url` and
`serial` are available. It falls back to fetching the certificate directly
from the robot when the server is unavailable or the inputs are omitted. If you
already have the robot's GUID and certificate, load them with `SdkConfigStore`
or provide them to `RobotConfig`.

See [protocol sources and hardware checks](docs/PROTOCOL.md) for provisioning
endpoints, protobuf provenance, and a smoke test for a physical robot.

## Error Model

Core exceptions are mapped into explicit integration-friendly types:

- `VectorConfigurationError`
- `VectorConnectionError`
- `VectorTimeoutError`
- `VectorProtocolError`
- `VectorAuthenticationError`
- `VectorProvisioningError`
- `VectorRPCError`

When consuming this module, prefer handling these types rather than raw transport exceptions.

## Development Workflow

### Run tests

```bash
poetry run pytest
```

### Run lint/format checks

```bash
poetry run ruff check .
poetry run ruff format .
```

### Optional pre-commit hooks

```bash
python3 -m pip install pre-commit
pre-commit install
pre-commit run --all-files
```

## Integration Notes (Home Assistant)

- Keep Home Assistant-specific behavior out of this package core.
- Preserve bounded retry loops and explicit timeouts in I/O paths.
- Avoid leaking secrets/certificates/tokens in logs.
- Maintain stable typed APIs where possible.

## Limitations and Environment Notes

- mDNS hostnames (for example `*.local`) may fail in some containerized environments.
- Prefer direct IPs for `wirepod_url` when mDNS resolution is unreliable.

### Audio playback

`play_audio(client, audio, volume=50, timeout=65.0)` plays user-provided WAV
bytes on the robot. WAV must be uncompressed mono 16-bit PCM, 8000–16025 Hz,
nonempty, at most 60 seconds and at most 2,000,000 bytes. Volume is an
integer from 0 to 100. The timeout covers control acquisition and playback
(up to 120 seconds), with bounded cancellation and control-release cleanup.
Only a robot playback-complete response indicates success.

Playback requires behavior control (as in the [reference SDK](https://github.com/kercre123/wirepod-vector-python-sdk/blob/master/anki_vector/audio.py)).
Concurrent behavior commands are rejected; stream errors, control loss,
timeouts and buffer overruns stop the operation without retrying. Cancellation
is best-effort: if connectivity is lost, the robot may not receive the cancel.
Use locally sourced audio you have permission to play. No file paths or URLs
are accepted by this helper.
