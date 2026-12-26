"""Pure save-sync decision and conflict rules (zero I/O, zero locks)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from . import save_sync_repo as repo


def ancestry_still_arriving(state: repo.RepoState, ids: Iterable[str]) -> bool:
    """True when a revision names a parent that is not here yet (and can still arrive)."""
    return any(i not in state.revisions for i in ids)


def identity_problem_detailed(
    heads: Sequence[repo.Revision], linked_save_id: str, steam_appid: int | None,
) -> tuple[str, str, tuple[tuple[str, str], ...]]:
    """Why the shared saves may belong to another game: (english_reason, reason_code, params)."""
    ids = {h.save_id for h in heads if h.save_id}
    if linked_save_id and ids and linked_save_id not in ids:
        return (
            "The shared saves belong to a different save history (another game with the same name?)",
            "identity_save_id",
            (),
        )
    appids = {h.steam_appid for h in heads if h.steam_appid}
    if steam_appid and appids and steam_appid not in appids:
        appids_str = ", ".join(map(str, sorted(appids)))
        return (
            f"The shared saves were made for Steam AppID {appids_str}, not {steam_appid}",
            "identity_appid",
            (("appids", appids_str), ("steam_appid", str(steam_appid))),
        )
    return "", "", ()


def identity_problem(
    heads: Sequence[repo.Revision], linked_save_id: str, steam_appid: int | None,
) -> str:
    """Why the shared saves may belong to another game ("" when nothing says so)."""
    return identity_problem_detailed(heads, linked_save_id, steam_appid)[0]


def decide_sync_action(
    state: repo.RepoState,
    distinct: Sequence[repo.Revision],
    *,
    has_local: bool,
    local_digest: str,
    base_rev: str,
    base_remote: str,
    base_local: str,
) -> tuple[str, str, str, tuple[tuple[str, str], ...]]:
    """Three-way save-sync decision: (action, english_reason, reason_code, reason_params)."""
    if not distinct:
        if has_local:
            return "PUSH", "Local saves present; no remote sync archive yet", "local_only", ()
        return "NO_SAVES", "No local or remote saves found", "none", ()
    if len(distinct) > 1:
        if ancestry_still_arriving(state, [p for h in distinct for p in h.parents]):
            return (
                "CONFLICT",
                "Older shared versions are still arriving; wait for the transfer to finish (or choose)",
                "arriving",
                (),
            )
        count = str(len(distinct))
        return (
            "CONFLICT",
            f"{count} different shared versions (made offline on different devices)",
            "multi_heads",
            (("count", count),),
        )
    head = distinct[0]
    if not has_local:
        if head.file_count == 0:
            return "NO_SAVES", "No local or remote saves found", "none", ()
        return "PULL", "Remote sync archive available; no local saves", "remote_only", ()
    if local_digest == head.content_digest:
        return "IN_SYNC", "Local and remote save digests match", "match", ()
    head_ids = {h.rev_id for h in state.heads()}
    local_unchanged = bool(base_local) and local_digest == base_local
    if base_rev in head_ids or (not base_rev and base_remote and base_remote == head.content_digest):
        if local_unchanged:
            return "IN_SYNC", "Local and remote save digests match", "match", ()
        return "PUSH", "Only local saves changed since last sync", "local_changed", ()
    ancestors = state.ancestors(head.rev_id)
    known_ancestor = (base_rev and base_rev in ancestors) or (
        not base_rev
        and base_remote
        and any(state.revisions[a].content_digest == base_remote for a in ancestors if a in state.revisions)
    )
    if known_ancestor:
        if local_unchanged:
            return "PULL", "Only remote saves changed since last sync", "remote_changed", ()
        return "CONFLICT", "Both local and remote saves changed since last sync", "both_changed", ()
    if not base_rev and not base_remote:
        return (
            "CONFLICT",
            "No previous sync recorded on this device; choose which saves to keep",
            "no_base",
            (),
        )
    if ancestry_still_arriving(state, ancestors):
        return (
            "CONFLICT",
            "Older shared versions are still arriving; wait for the transfer to finish (or choose)",
            "arriving",
            (),
        )
    return (
        "CONFLICT",
        "The shared saves do not continue the version this device synced last",
        "diverged",
        (),
    )
