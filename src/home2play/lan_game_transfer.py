"""Direct LAN game transfer over pinned TLS 1.3 (HTTP/1.1 Keep-Alive, resumable).

Thin facade re-exporting the modular ``home2play.lan_transfer`` package and shared transport.
"""

from __future__ import annotations

from .lan_transfer.client_pull import (
    _games_match as _games_match,
)
from .lan_transfer.client_pull import (
    fetch_remote_catalog as fetch_remote_catalog,
)
from .lan_transfer.client_pull import (
    fetch_remote_plan as fetch_remote_plan,
)
from .lan_transfer.client_pull import (
    plan_sync_all_games as plan_sync_all_games,
)
from .lan_transfer.client_pull import (
    pull_game_from_peer as pull_game_from_peer,
)
from .lan_transfer.client_push import (
    send_game_to_peer as send_game_to_peer,
)
from .lan_transfer.protocol import (
    ALLOWED_ART_SUFFIXES as ALLOWED_ART_SUFFIXES,
)
from .lan_transfer.protocol import (
    ALLOWED_COVER_EXTS as ALLOWED_COVER_EXTS,
)
from .lan_transfer.protocol import (
    BATTERY_CHECK_INTERVAL_SECS as BATTERY_CHECK_INTERVAL_SECS,
)
from .lan_transfer.protocol import (
    EXCLUDED_TOP_FILES as EXCLUDED_TOP_FILES,
)
from .lan_transfer.protocol import (
    GAME_TRANSFER_IDLE_SECS as GAME_TRANSFER_IDLE_SECS,
)
from .lan_transfer.protocol import (
    LEGACY_PAUSE_BLOCK_BYTES as LEGACY_PAUSE_BLOCK_BYTES,
)
from .lan_transfer.protocol import (
    MAX_COVER_BYTES as MAX_COVER_BYTES,
)
from .lan_transfer.protocol import (
    MAX_GAME_FILES as MAX_GAME_FILES,
)
from .lan_transfer.protocol import (
    MAX_GAME_MANIFEST_BYTES as MAX_GAME_MANIFEST_BYTES,
)
from .lan_transfer.protocol import (
    MAX_OFFER_BYTES as MAX_OFFER_BYTES,
)
from .lan_transfer.protocol import (
    MIN_FREE_GAME_BYTES as MIN_FREE_GAME_BYTES,
)
from .lan_transfer.protocol import (
    MIN_FREE_INTERNAL_BYTES as MIN_FREE_INTERNAL_BYTES,
)
from .lan_transfer.protocol import (
    OFFER_POLL_SECS as OFFER_POLL_SECS,
)
from .lan_transfer.protocol import (
    OFFER_WAIT_TIMEOUT_SECS as OFFER_WAIT_TIMEOUT_SECS,
)
from .lan_transfer.protocol import (
    ORPHAN_STAGING_AGE_SECS as ORPHAN_STAGING_AGE_SECS,
)
from .lan_transfer.protocol import (
    PARALLEL_WORKERS as PARALLEL_WORKERS,
)
from .lan_transfer.protocol import (
    PAUSE_BLOCK_BYTES as PAUSE_BLOCK_BYTES,
)
from .lan_transfer.protocol import (
    PERSIST_PART_MIN_BYTES as PERSIST_PART_MIN_BYTES,
)
from .lan_transfer.protocol import (
    RETRY_BACKOFF_SECS as RETRY_BACKOFF_SECS,
)
from .lan_transfer.protocol import (
    SESSION_ID_RE as SESSION_ID_RE,
)
from .lan_transfer.protocol import (
    SESSION_IDLE_EXPIRE_SECS as SESSION_IDLE_EXPIRE_SECS,
)
from .lan_transfer.protocol import (
    SHA256_RE as SHA256_RE,
)
from .lan_transfer.protocol import (
    SMALL_FILE_THRESHOLD as SMALL_FILE_THRESHOLD,
)
from .lan_transfer.protocol import (
    SPEED_WINDOW_SECS as SPEED_WINDOW_SECS,
)
from .lan_transfer.protocol import (
    STAGING_MARKER as STAGING_MARKER,
)
from .lan_transfer.protocol import (
    STAGING_PREFIX as STAGING_PREFIX,
)
from .lan_transfer.protocol import (
    TRANSFER_CHUNK_BYTES as TRANSFER_CHUNK_BYTES,
)
from .lan_transfer.protocol import (
    TRANSFER_CONNECT_TIMEOUT_SECS as TRANSFER_CONNECT_TIMEOUT_SECS,
)
from .lan_transfer.protocol import (
    TRANSFER_POLL_SLICE_SECS as TRANSFER_POLL_SLICE_SECS,
)
from .lan_transfer.protocol import (
    TRANSFER_SOCKET_IDLE_SECS as TRANSFER_SOCKET_IDLE_SECS,
)
from .lan_transfer.protocol import (
    DestinationSpace as DestinationSpace,
)
from .lan_transfer.protocol import (
    GameFileEntry as GameFileEntry,
)
from .lan_transfer.protocol import (
    GamePullRequest as GamePullRequest,
)
from .lan_transfer.protocol import (
    GameTransferCancelled as GameTransferCancelled,
)
from .lan_transfer.protocol import (
    GameTransferError as GameTransferError,
)
from .lan_transfer.protocol import (
    GameTransferOffer as GameTransferOffer,
)
from .lan_transfer.protocol import (
    GameTransferProgress as GameTransferProgress,
)
from .lan_transfer.protocol import (
    GameTransferResult as GameTransferResult,
)
from .lan_transfer.protocol import (
    RemoteGameInfo as RemoteGameInfo,
)
from .lan_transfer.protocol import (
    _ensure_no_symlink_components as _ensure_no_symlink_components,
)
from .lan_transfer.protocol import (
    _eq_const as _eq_const,
)
from .lan_transfer.protocol import (
    _expected_part_rels as _expected_part_rels,
)
from .lan_transfer.protocol import (
    _part_path_for as _part_path_for,
)
from .lan_transfer.protocol import (
    _sleep_interruptible as _sleep_interruptible,
)
from .lan_transfer.protocol import (
    _SpeedMeter as _SpeedMeter,
)
from .lan_transfer.protocol import (
    _staging_token as _staging_token,
)
from .lan_transfer.protocol import (
    _strict_content_length as _strict_content_length,
)
from .lan_transfer.protocol import (
    _TransientTransferError as _TransientTransferError,
)
from .lan_transfer.protocol import (
    validate_rel_path as validate_rel_path,
)
from .lan_transfer.server import (
    GameReceiveController as GameReceiveController,
)
from .lan_transfer.server import (
    _ActivePullSession as _ActivePullSession,
)
from .lan_transfer.server import (
    _ActiveReceiveSession as _ActiveReceiveSession,
)
from .lan_transfer.staging import (
    _free_space as _free_space,
)
from .lan_transfer.staging import (
    _sha256_file as _sha256_file,
)
from .lan_transfer.staging import (
    _staging_latest_mtime as _staging_latest_mtime,
)
from .lan_transfer.staging import (
    _strip_received_optiscaler as _strip_received_optiscaler,
)
from .lan_transfer.staging import (
    check_target_space as check_target_space,
)
from .lan_transfer.staging import (
    clean_orphan_staging as clean_orphan_staging,
)
from .lan_transfer.staging import (
    default_receive_library as default_receive_library,
)
from .lan_transfer.staging import (
    destination_space as destination_space,
)
from .lan_transfer.staging import (
    finalize_staged_game as finalize_staged_game,
)
from .lan_transfer.staging import (
    quick_game_size as quick_game_size,
)
from .lan_transfer.staging import (
    reconcile_lan_transfer as reconcile_lan_transfer,
)
from .lan_transfer.staging import (
    scan_game_files as scan_game_files,
)
from .lan_transfer.staging import (
    scan_game_files_fast as scan_game_files_fast,
)
from .lan_transport import (
    PinnedKeepAliveClient as PinnedKeepAliveClient,
)
from .lan_transport import (
    hash_prefix as hash_prefix,
)
from .operations import journal_dir as journal_dir
from .standalone import StandaloneGame as StandaloneGame

_PinnedKeepAliveClient = PinnedKeepAliveClient
_hash_prefix = hash_prefix
