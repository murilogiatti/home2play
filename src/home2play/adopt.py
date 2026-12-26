"""Adopt games from other launchers into a home2play library (thin re-export facade)."""

from __future__ import annotations

import shutil as shutil

from .adopt_exec import (
    InterruptedAdoption as InterruptedAdoption,
)
from .adopt_exec import (
    _adoption_journal_dir as _adoption_journal_dir,
)
from .adopt_exec import (
    _adoption_journal_path as _adoption_journal_path,
)
from .adopt_exec import (
    _default_snapshot as _default_snapshot,
)
from .adopt_exec import (
    _move_back as _move_back,
)
from .adopt_exec import (
    _move_entry as _move_entry,
)
from .adopt_exec import (
    _move_prefix as _move_prefix,
)
from .adopt_exec import (
    _move_tree as _move_tree,
)
from .adopt_exec import (
    _source_meta as _source_meta,
)
from .adopt_exec import (
    _track_install_file as _track_install_file,
)
from .adopt_exec import (
    _Undo as _Undo,
)
from .adopt_exec import (
    _write_adoption_journal as _write_adoption_journal,
)
from .adopt_exec import (
    adopt as adopt,
)
from .adopt_exec import (
    interrupted_adoptions as interrupted_adoptions,
)
from .adopt_plan import (
    ALL_KINDS as ALL_KINDS,
)
from .adopt_plan import (
    B_ALREADY_MANAGED as B_ALREADY_MANAGED,
)
from .adopt_plan import (
    B_EXE_MISSING as B_EXE_MISSING,
)
from .adopt_plan import (
    B_EXE_OUTSIDE_GAME_DIR as B_EXE_OUTSIDE_GAME_DIR,
)
from .adopt_plan import (
    B_GAME_DIR_IS_PREFIX as B_GAME_DIR_IS_PREFIX,
)
from .adopt_plan import (
    B_GAME_DIR_PROTECTED as B_GAME_DIR_PROTECTED,
)
from .adopt_plan import (
    B_GAME_DIR_SYMLINK as B_GAME_DIR_SYMLINK,
)
from .adopt_plan import (
    B_LIBRARY_UNAVAILABLE as B_LIBRARY_UNAVAILABLE,
)
from .adopt_plan import (
    B_NATIVE_NOT_SUPPORTED as B_NATIVE_NOT_SUPPORTED,
)
from .adopt_plan import (
    B_NEEDS_GAME_FOLDER as B_NEEDS_GAME_FOLDER,
)
from .adopt_plan import (
    B_NO_SPACE as B_NO_SPACE,
)
from .adopt_plan import (
    B_OVERLAPS_LIBRARY as B_OVERLAPS_LIBRARY,
)
from .adopt_plan import (
    B_PREFIX_LAYOUT_CONFLICT as B_PREFIX_LAYOUT_CONFLICT,
)
from .adopt_plan import (
    BOTTLES as BOTTLES,
)
from .adopt_plan import (
    FAUGUS as FAUGUS,
)
from .adopt_plan import (
    FOLDER as FOLDER,
)
from .adopt_plan import (
    HEROIC as HEROIC,
)
from .adopt_plan import (
    HYDRA as HYDRA,
)
from .adopt_plan import (
    LUTRIS as LUTRIS,
)
from .adopt_plan import (
    STEAM as STEAM,
)
from .adopt_plan import (
    STEP_DONE as STEP_DONE,
)
from .adopt_plan import (
    STEP_LAUNCHER as STEP_LAUNCHER,
)
from .adopt_plan import (
    STEP_MOVE_GAME as STEP_MOVE_GAME,
)
from .adopt_plan import (
    STEP_MOVE_PREFIX as STEP_MOVE_PREFIX,
)
from .adopt_plan import (
    STEP_SAVES as STEP_SAVES,
)
from .adopt_plan import (
    STEP_SNAPSHOT as STEP_SNAPSHOT,
)
from .adopt_plan import (
    STEP_STEAM as STEP_STEAM,
)
from .adopt_plan import (
    UMU as UMU,
)
from .adopt_plan import (
    W_GAME_IN_DRIVE_C as W_GAME_IN_DRIVE_C,
)
from .adopt_plan import (
    W_GAME_ROOT_GUESSED as W_GAME_ROOT_GUESSED,
)
from .adopt_plan import (
    W_LAUNCHER_ENTRY_BREAKS as W_LAUNCHER_ENTRY_BREAKS,
)
from .adopt_plan import (
    W_NEEDS_GAME_FOLDER as W_NEEDS_GAME_FOLDER,
)
from .adopt_plan import (
    W_NO_PREFIX as W_NO_PREFIX,
)
from .adopt_plan import (
    W_PREFIX_IN_GAME_DIR as W_PREFIX_IN_GAME_DIR,
)
from .adopt_plan import (
    W_PREFIX_INTERNAL as W_PREFIX_INTERNAL,
)
from .adopt_plan import (
    W_RUNNER_NOT_INSTALLED as W_RUNNER_NOT_INSTALLED,
)
from .adopt_plan import (
    W_SHARED_PREFIX as W_SHARED_PREFIX,
)
from .adopt_plan import (
    W_STEAM_OTHER_USERS as W_STEAM_OTHER_USERS,
)
from .adopt_plan import (
    W_STEAM_SHORTCUT_BREAKS as W_STEAM_SHORTCUT_BREAKS,
)
from .adopt_plan import (
    W_SYMLINK_PREFIX as W_SYMLINK_PREFIX,
)
from .adopt_plan import (
    AdoptionCandidate as AdoptionCandidate,
)
from .adopt_plan import (
    AdoptionError as AdoptionError,
)
from .adopt_plan import (
    AdoptionPlan as AdoptionPlan,
)
from .adopt_plan import (
    AdoptionResult as AdoptionResult,
)
from .adopt_plan import (
    AdoptOptions as AdoptOptions,
)
from .adopt_plan import (
    PlannedMove as PlannedMove,
)
from .adopt_plan import (
    ProgressFn as ProgressFn,
)
from .adopt_plan import (
    SnapshotFn as SnapshotFn,
)
from .adopt_plan import (
    _adoption_space as _adoption_space,
)
from .adopt_plan import (
    _dev as _dev,
)
from .adopt_plan import (
    _drive_c_game_root as _drive_c_game_root,
)
from .adopt_plan import (
    _hydra_config_dirs as _hydra_config_dirs,
)
from .adopt_plan import (
    _resolved as _resolved,
)
from .adopt_plan import (
    _saves_hints as _saves_hints,
)
from .adopt_plan import (
    _scan_hydra as _scan_hydra,
)
from .adopt_plan import (
    _scan_steam as _scan_steam,
)
from .adopt_plan import (
    _scan_umu as _scan_umu,
)
from .adopt_plan import (
    candidate_from_folder as candidate_from_folder,
)
from .adopt_plan import (
    candidate_with_folder as candidate_with_folder,
)
from .adopt_plan import (
    find_adoption_candidates as find_adoption_candidates,
)
from .adopt_plan import (
    plan_adoption as plan_adoption,
)
from .adopt_plan import (
    read_hydra_games as read_hydra_games,
)
