"""Constants for the OpenNeato integration."""

from homeassistant.components.vacuum import VacuumActivity

DOMAIN = "openneato"
CONF_HOST = "host"
DEFAULT_POLL_INTERVAL = 5  # seconds

# ── Polling budget (issue #13) ──────────────────────────────────────
# The ESP32 bridge serves every request off one blocking serial link to the
# robot. Twelve concurrent GETs every 5 s were enough to make it unreachable,
# so requests are capped in flight and split into cadences: a few fast keys
# that drive the vacuum entity, and the rest once a minute. While the robot is
# out cleaning (or a session is still being recorded) history and motors are
# polled on a middle cadence so the live map and the summary sensors keep up.
MAX_CONCURRENT_REQUESTS = 2
FAST_POLL_KEYS = ("state", "charger", "error", "sensors")
SLOW_POLL_KEYS = (
    "user_settings", "system", "settings", "motors",
    "history", "analog", "warranty", "schedule_next",
)
SLOW_POLL_EVERY = 12  # cycles x DEFAULT_POLL_INTERVAL = 60 s
LIVE_POLL_KEYS = ("history", "motors")
LIVE_POLL_EVERY = 3  # cycles = 15 s, while the robot is active or a session is recording
# An endpoint that times out this many polls in a row, while the bridge is
# answering the others, is left alone for a while: 1 min, then 2, 4, 8, at most
# 10. On firmware up to 1.14.1 a bridge endpoint can stop answering for good
# (a lost serial callback leaves its cache waiting for ever), and every request
# sent to it then is parked on the bridge and never freed, about 225 bytes
# each. Polled every 5 s with a 30 s timeout that was 103 requests an hour,
# the whole poll cycle stretched from 5 s to 35 s, and the bridge out of heap
# and rebooting after some ten hours. The state and the charger are probed
# again after a minute at most, since the vacuum entity reads from them.
WEDGED_AFTER_TIMEOUTS = 3
WEDGED_BACKOFF_CYCLES = 12        # 1 min at DEFAULT_POLL_INTERVAL
WEDGED_BACKOFF_MAX_CYCLES = 120   # 10 min
ACTIVE_UISTATE_SUBSTRINGS = (
    "CLEANINGRUNNING", "MANUALCLEANING", "CLEANINGPAUSED", "CLEANINGSUSPENDED", "DOCKING",
)

# ── Firmware compatibility ──────────────────────────────────────────
# Oldest fork firmware this integration is written against. Upstream renjfk
# builds report two-part 0.x versions and lack several endpoints; they are
# flagged with a repair issue rather than refused (see firmware_check.py).
FORK_MIN_VERSION = (1, 11, 1)
# Where the repair issue sends people to get the fork firmware. It is passed as
# a placeholder because Home Assistant does not allow URLs inside translations.
FORK_RELEASES_URL = "https://github.com/Leicas/OpenNeato/releases"

# ── Firmware update entity ──────────────────────────────────────────
# The release list, not releases/latest: integration-only releases carry no
# firmware, so "latest" may point at one (see firmware_release.py).
FIRMWARE_RELEASES_API = "https://api.github.com/repos/Leicas/OpenNeato/releases?per_page=10"
# Unauthenticated GitHub API calls are limited to 60 an hour per address.
FIRMWARE_CHECK_INTERVAL = 6 * 60 * 60  # seconds
# After the upload the bridge reboots into the new image; this is how long
# the update entity waits for it to answer with the new version.
FIRMWARE_REBOOT_TIMEOUT = 120  # seconds
FIRMWARE_REBOOT_POLL = 5  # seconds

# ── Replay card live session ────────────────────────────────────────
# A recording session is re-downloaded from the bridge at most once per TTL,
# however many dashboards have the card open.
LIVE_SESSION_TTL = 10  # seconds

# ── Floorplan background (history map camera) ──────────────────────────────
# When configured, the history/motion map renders a user-supplied house
# floorplan image as the background instead of the dark solid color. The
# robot's world coordinates (metres, robot odometry frame) are mapped onto
# the image via an origin (x,y metres), a rotation (degrees) and a scale
# (pixels per metre). All four are calibrated manually once.
# Below this much overlap between the plan and the cleaned area, the
# background is effectively invisible (blank image margin is what lands on
# the canvas). Warn with the numbers needed to fix the calibration rather
# than rendering a blank-looking map with nothing in the log.

# The firmware returns uiState as full enum strings like "UIMGR_STATE_HOUSECLEANINGRUNNING".
# We match using substrings (via .includes() style) like the frontend does in dashboard.tsx.
# These substring keys are checked against the raw uiState value.
UISTATE_SUBSTRINGS: list[tuple[str, VacuumActivity]] = [
    ("CLEANINGRUNNING", VacuumActivity.CLEANING),
    ("MANUALCLEANING", VacuumActivity.CLEANING),
    ("CLEANINGPAUSED", VacuumActivity.PAUSED),
    ("CLEANINGSUSPENDED", VacuumActivity.PAUSED),
    ("DOCKING", VacuumActivity.RETURNING),
]

FAN_SPEEDS = ["eco", "normal", "intense"]

# ── LIDAR map camera ────────────────────────────────────────────────
LIDAR_IMAGE_SIZE = 480  # pixels (square)
LIDAR_MAX_RANGE_MM = 5000  # display radius
LIDAR_MAX_DIST_MM = 6000  # reject readings above this
LIDAR_MAX_SCAN_AGE = 5  # keep points from the last N scans
LIDAR_MAX_BRIDGE_GAP = 5  # bridge up to N missing angles
LIDAR_MAX_DIST_JUMP_PCT = 0.3  # 30% — max jump to consider same surface
LIDAR_SMOOTH_WINDOW = 5  # moving-average half-window
LIDAR_MIN_SEGMENT_LEN = 3  # min points to draw a wall segment

# Colors (RGB tuples for PIL)
LIDAR_BG_COLOR = (30, 30, 34)  # #1E1E22
LIDAR_GRID_COLOR = (42, 42, 48)  # #2A2A30
LIDAR_WALL_COLOR = (91, 164, 245)  # #5BA4F5 — desaturated blue, colorblind-safe
LIDAR_ROBOT_COLOR = (138, 138, 142)  # #8A8A8E

# ── History (cleaning session) map ──────────────────────────────────
HISTORY_IMAGE_SIZE = 480  # pixels (square)
HISTORY_ROBOT_DIAMETER_M = 0.33  # Neato Botvac diameter
HISTORY_CELL_SIZE_M = 0.05  # 5cm grid cells for coverage
HISTORY_PAD_PX = 20  # canvas padding
HISTORY_GRID_STEP_M = 0.5  # grid line spacing

HISTORY_BG_COLOR = (30, 30, 34)  # #1E1E22 — same dark bg as LIDAR
HISTORY_GRID_COLOR = (255, 255, 255, 10)  # very subtle white
HISTORY_COVERAGE_COLOR = (52, 199, 89, 38)  # rgba(52, 199, 89, 0.15)
HISTORY_PATH_COLOR = (249, 235, 178, 153)  # rgba(249, 235, 178, 0.6)
HISTORY_START_COLOR = (52, 199, 89, 230)  # green
HISTORY_END_COLOR = (255, 69, 58, 230)  # red
# Warm orange, deliberately distinct from the gold path color so the
# bolt icon reads clearly even when a recharge point sits on top of a
# drawn path segment. Matches vacuum-dashboard conventions for "event".
HISTORY_RECHARGE_COLOR = (255, 160, 51)

# ── Animated motion-replay camera ──────────────────────────────────
# The animation compresses a full session into a short loop regardless
# of the real cleaning duration. Plays once (loop=1) then holds on the
# fully-drawn map so the dashboard settles on a static final image
# rather than spinning forever.
MOTION_FRAMES = 30
MOTION_TOTAL_MS = 7000
MOTION_TAIL_FRAMES = 10  # ~1/3 of the loop holds the final map
# Render-time cap on the path/coverage fed into the GIF encoder — long
# sessions (40+ min, 2000+ poses) would otherwise spend seconds in the
# executor and produce megabyte-scale GIFs. Subsampling preserves the
# first/last pose so start and end markers still sit on real data.
MOTION_MAX_PATH_POINTS = 500

# ── API hardening ───────────────────────────────────────────────────
# Session name flows from the ESP32's /api/history response into the
# next URL path segment, so validate it before concatenation to stop
# a rogue/compromised robot (or LAN MITM over plain HTTP) from
# redirecting requests to other endpoints.
SESSION_NAME_PATTERN = r"^\d+\.jsonl(\.hs)?$"
# Upper bound on /api/history/<name> responses. Real sessions on the
# 1MB SPIFFS history budget cap below this; a larger payload implies a
# misbehaving peer and we refuse to load it into HA Core.
MAX_HISTORY_RESPONSE_BYTES = 2 * 1024 * 1024

# ── Generated LIDAR map ─────────────────────────────────────────────
# The plan is built from the robot's own LIDAR and stays in the robot's
# coordinate frame, so it never needs calibrating. Its orientation is derived
# from the walls rather than the dock, which keeps it upright even when the
# robot's frame is re-zeroed; this offset is added on top for taste.
CONF_MAP_ENABLED = "lidar_map_enabled"
CONF_MAP_ROTATION_OFFSET = "lidar_map_rotation_offset"
MAP_DEFAULT_ENABLED = True
MAP_DEFAULT_ROTATION_OFFSET = 0.0

# Smallest world span the session viewport will fit to. A clean that has only
# just started spans centimetres, and fitting that to the canvas produces an
# absurd pixels-per-metre figure.
MIN_SESSION_SPAN_M = 2.0
