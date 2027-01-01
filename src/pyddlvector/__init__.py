"""Public API for pyddlvector."""

from importlib import import_module
from typing import Any

from .activity import RobotActivityTracker, describe_robot_activity
from .audio import MAX_AUDIO_BYTES, MAX_AUDIO_DURATION_SECONDS, play_audio
from .camera import CameraFrame, extract_camera_frame
from .client import VectorClient
from .config import RobotConfig, SdkConfigStore
from .exceptions import (
    VectorAuthenticationError,
    VectorConfigurationError,
    VectorConnectionError,
    VectorError,
    VectorProtocolError,
    VectorProvisioningError,
    VectorRPCError,
    VectorTimeoutError,
)
from .faces import (
    EnrolledFace,
    delete_enrolled_face,
    enroll_face,
    fetch_enrolled_faces,
    rename_enrolled_face,
)
from .fleet import VectorFleet
from .navmap import (
    NavMapFrame,
    NavMapRobotPose,
    extract_nav_map_frame,
    iter_nav_map_frames,
    nav_map_robot_pose_from_state,
)
from .photos import delete_photo, fetch_photo_ids
from .provisioning import (
    authenticate_robot_guid,
    fetch_cert_for_official_serial,
    fetch_cert_for_wirepod_serial,
    fetch_cert_from_robot_tls,
    fetch_official_session_token,
    provision_runtime_robot,
)
from .settings import (
    RobotEyeColor,
    RobotPreferences,
    fetch_eye_color,
    fetch_master_volume,
    fetch_robot_preferences,
    update_custom_eye_color,
    update_eye_color_preset,
    update_master_volume,
    update_robot_preferences,
)
from .statistics import RobotStatistics, fetch_lifetime_statistics
from .stimulation import RobotStimulation, parse_stimulation_info
from .telemetry import RobotTelemetry, TelemetryFilter, extract_robot_telemetry

__all__ = [
    "RobotConfig",
    "SdkConfigStore",
    "VectorClient",
    "VectorFleet",
    "CameraFrame",
    "MAX_AUDIO_BYTES",
    "MAX_AUDIO_DURATION_SECONDS",
    "play_audio",
    "NavMapFrame",
    "NavMapRobotPose",
    "describe_robot_activity",
    "delete_enrolled_face",
    "delete_photo",
    "EnrolledFace",
    "enroll_face",
    "VectorAuthenticationError",
    "VectorConfigurationError",
    "VectorConnectionError",
    "VectorError",
    "VectorProvisioningError",
    "VectorProtocolError",
    "VectorRPCError",
    "VectorTimeoutError",
    "authenticate_robot_guid",
    "fetch_cert_for_official_serial",
    "fetch_cert_for_wirepod_serial",
    "fetch_cert_from_robot_tls",
    "extract_camera_frame",
    "extract_nav_map_frame",
    "iter_nav_map_frames",
    "nav_map_robot_pose_from_state",
    "fetch_official_session_token",
    "fetch_lifetime_statistics",
    "fetch_enrolled_faces",
    "fetch_photo_ids",
    "fetch_eye_color",
    "fetch_master_volume",
    "fetch_robot_preferences",
    "messaging",
    "parse_stimulation_info",
    "provision_runtime_robot",
    "RobotActivityTracker",
    "RobotEyeColor",
    "RobotPreferences",
    "RobotStimulation",
    "RobotStatistics",
    "RobotTelemetry",
    "TelemetryFilter",
    "extract_robot_telemetry",
    "rename_enrolled_face",
    "update_custom_eye_color",
    "update_eye_color_preset",
    "update_master_volume",
    "update_robot_preferences",
]


def __getattr__(name: str) -> Any:
    """Lazy-load heavy modules for faster import and optional dependencies."""
    if name == "messaging":
        return import_module(".messaging", __name__)
    raise AttributeError(f"module '{__name__}' has no attribute '{name}'")
