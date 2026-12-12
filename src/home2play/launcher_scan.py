"""Read-only scanner for games installed via Lutris, Heroic, Bottles, and Faugus."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ExternalLauncherGame:
    """Discovered game from an external Linux game launcher."""

    source: str  # "lutris", "heroic", "bottles", "faugus"
    name: str
    exe_path: Path
    game_dir: Path
    prefix_dir: Path | None
    runner: str  # "wine" or "linux"
    launch_cmd: list[str] = field(default_factory=list)
    runtime: str = ""  # runner version as the launcher names it (e.g. "GE-Proton9-20"), if known
    store: str = ""  # "epic", "gog", "amazon" for Heroic stores
    game_id: str = ""  # launcher id: Heroic app name, Lutris database id


def _can_open_quote(text: str, idx: int) -> bool:
    """Return True if a quote at idx can open a YAML quoted scalar (not inside a word)."""
    return idx == 0 or text[idx - 1].isspace() or text[idx - 1] in (":", "[", "{", ",")


def _strip_yaml_comment(line: str) -> str:
    """Remove inline YAML comments outside single/double quotes."""
    in_single = False
    in_double = False
    escaped = False
    n = len(line)
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            if in_single:
                if idx + 1 < n and line[idx + 1] == "'":
                    escaped = True
                    continue
                in_single = False
            elif _can_open_quote(line, idx):
                in_single = True
        elif ch == '"' and not in_single:
            if in_double:
                in_double = False
            elif _can_open_quote(line, idx):
                in_double = True
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


_DOUBLE_YAML_ESCAPES = {
    "0": "\0",
    "a": "\a",
    "b": "\b",
    "t": "\t",
    "n": "\n",
    "v": "\v",
    "f": "\f",
    "r": "\r",
    "e": "\x1b",
    " ": " ",
    '"': '"',
    "/": "/",
    "\\": "\\",
    "N": "\u0085",
    "_": "\u00a0",
}


def _decode_double_quoted_yaml(inner: str) -> str:
    out: list[str] = []
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch != "\\" or i + 1 >= n:
            out.append(ch)
            i += 1
            continue
        nxt = inner[i + 1]
        if nxt in _DOUBLE_YAML_ESCAPES:
            out.append(_DOUBLE_YAML_ESCAPES[nxt])
            i += 2
        elif nxt == "x" and i + 3 < n:
            hex_part = inner[i + 2 : i + 4]
            try:
                out.append(chr(int(hex_part, 16)))
                i += 4
                continue
            except ValueError:
                pass
            out.append("\\")
            i += 1
        elif nxt == "u" and i + 5 < n:
            hex_part = inner[i + 2 : i + 6]
            try:
                out.append(chr(int(hex_part, 16)))
                i += 6
                continue
            except ValueError:
                pass
            out.append("\\")
            i += 1
        elif nxt == "U" and i + 9 < n:
            hex_part = inner[i + 2 : i + 10]
            try:
                out.append(chr(int(hex_part, 16)))
                i += 10
                continue
            except ValueError:
                pass
            out.append("\\")
            i += 1
        else:
            out.append(nxt)
            i += 2
    return "".join(out)


def _unquote_yaml_scalar(value: str) -> str:
    """Strip surrounding matching quotes, unescape scalars, and normalize null-like values."""
    val = value.strip()
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        return _decode_double_quoted_yaml(val[1:-1])
    if val.lower() in ("null", "~"):
        return ""
    return val


def _split_yaml_key_value(line: str) -> tuple[str, str] | None:
    """Split a YAML mapping line on ':' only when followed by whitespace or end-of-line."""
    in_single = False
    in_double = False
    escaped = False
    n = len(line)
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            if in_single:
                if idx + 1 < n and line[idx + 1] == "'":
                    escaped = True
                    continue
                in_single = False
            elif _can_open_quote(line, idx):
                in_single = True
        elif ch == '"' and not in_single:
            if in_double:
                in_double = False
            elif _can_open_quote(line, idx):
                in_double = True
        elif ch == ":" and not in_single and not in_double:
            if idx + 1 == n or line[idx + 1].isspace():
                return line[:idx], line[idx + 1 :]
    return None


def _parse_simple_yaml(text: str) -> dict[str, Any]:
    """Parse indentation-based YAML key-value mappings without PyYAML."""
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]

    for raw_line in text.splitlines():
        cleaned = _strip_yaml_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue
        stripped = cleaned.lstrip(" ")
        if stripped.startswith("- "):
            # Skip YAML list items gracefully without breaking parent mapping.
            continue
        split = _split_yaml_key_value(stripped)
        if split is None:
            continue

        indent = len(cleaned) - len(stripped)
        raw_key, rest = split
        key = _unquote_yaml_scalar(raw_key)
        if not key:
            continue
        val_str = rest.strip()

        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]

        if not val_str:
            child: dict[str, Any] = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = _unquote_yaml_scalar(val_str)

    return root


_MAX_CONFIG_BYTES = 16 * 1024 * 1024


def _read_json_safe(path: Path) -> Any:
    """Read and decode a JSON file, returning None on any I/O, size, or parse error."""
    if not path.is_file():
        return None
    try:
        if path.stat().st_size > _MAX_CONFIG_BYTES:
            return None
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None


def _normalize_runner(raw_runner: str, exe_path: Path) -> str:
    """Map launcher runner string to 'wine' or 'linux'."""
    low = raw_runner.strip().lower()
    if low == "linux":
        return "linux"
    if low in ("wine", "proton", "umu", "wine-ge", "ge-proton"):
        return "wine"
    return "wine" if exe_path.suffix.lower() == ".exe" else "linux"


def _resolve_existing_dir(raw_path: str | Path | None) -> Path | None:
    """Return Path if raw_path points to an existing directory, else None."""
    if not raw_path:
        return None
    p = Path(str(raw_path)).expanduser()
    try:
        return p if p.is_dir() else None
    except OSError:
        return None


def _resolve_existing_file(raw_path: str | Path | None, base_dir: Path | None = None) -> Path | None:
    """Return Path if raw_path (optionally relative to base_dir) is an existing file."""
    if not raw_path:
        return None
    raw_str = str(raw_path).strip()
    if not raw_str:
        return None
    cand = Path(raw_str).expanduser()
    if not cand.is_absolute() and base_dir is not None:
        cand = base_dir / cand
    try:
        return cand if cand.is_file() else None
    except OSError:
        return None


def _wine_config_paths(raw: str, prefix: Path | None) -> list[Path]:
    """Translate the conventional Wine C: and Z: drive paths used in launcher configs."""
    val = raw.strip()
    if not val:
        return []
    if len(val) < 3 or val[1] != ":" or val[2] not in ("\\", "/"):
        return [Path(val.replace("\\", "/")).expanduser()]
    drive = val[0].upper()
    relative = val[3:].replace("\\", "/").lstrip("/")
    if drive == "Z":
        return [Path("/") / relative]
    if drive == "C" and prefix is not None:
        return [prefix / "drive_c" / relative, prefix / "pfx" / "drive_c" / relative]
    return []


def _resolve_lutris_exe(raw: object, base: Path | None, prefix: Path | None) -> Path | None:
    for path in _wine_config_paths(str(raw or ""), prefix):
        candidates = [path] if path.is_absolute() else [
            root / path for root in (base, prefix) if root is not None
        ]
        for candidate in candidates:
            if (exe := _resolve_existing_file(candidate)) is not None:
                return exe
    return None


def _lutris_games_dir(home: Path) -> Path:
    """Lutris game configs: ~/.config/lutris/games, or its data dir when ~/.config/lutris is absent."""
    config = home / ".config" / "lutris"
    return (config if config.is_dir() else home / ".local" / "share" / "lutris") / "games"


_BOTTLES_BASES = ((Path(".local") / "share" / "bottles", False),
                  (Path(".var") / "app" / "com.usebottles.bottles" / "data" / "bottles", True))
_HEROIC_CONFIGS = (
    Path(".config") / "heroic",
    Path(".var") / "app" / "com.heroicgameslauncher.hgl" / "config" / "heroic",
)


def _faugus_games_files(home: Path) -> list[tuple[Path, bool]]:
    """Return native and Flatpak Faugus games.json candidate paths."""
    candidates: list[tuple[Path, bool]] = []
    if home == Path.home():
        xdg = os.environ.get("XDG_DATA_HOME", "").strip()
        if xdg:
            candidates.append((Path(xdg).expanduser() / "faugus-launcher" / "games.json", False))
    default_native = home / ".local" / "share" / "faugus-launcher" / "games.json"
    if all(p != default_native for p, _ in candidates):
        candidates.append((default_native, False))
    candidates.append(
        (home / ".var" / "app" / "io.github.Faugus.faugus-launcher" / "data" / "faugus-launcher" / "games.json", True)
    )
    return candidates


def bottles_roots(home: Path) -> list[tuple[Path, bool]]:
    """Folders that hold bottles: the default ones and the "custom bottles path" of data.yml."""
    roots: list[tuple[Path, bool]] = []
    for rel, is_flatpak in _BOTTLES_BASES:
        base = home / rel
        roots.append((base / "bottles", is_flatpak))
        try:
            data = _parse_simple_yaml((base / "data.yml").read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        custom = _resolve_existing_dir(str(data.get("custom_bottles_path") or "").strip() or None)
        if custom is not None and all(custom != r for r, _ in roots):
            roots.append((custom, is_flatpak))
    return roots


def _expand_home(raw: str, home: Path) -> str:
    """A leading "~" is the user's home (Heroic writes "~/Games/..."); a "~" elsewhere is a real name."""
    text = raw.strip()
    if text == "~" or text.startswith("~/"):
        return str(home) + text[1:]
    return text


def configured_prefix_roots(home: Path, max_games: int = 2000) -> list[Path]:
    """Prefix-holding folders read from the launchers' own settings (custom locations included).

    Heroic: defaultWinePrefixDir / defaultWinePrefix (games get <dir>/<title>) and the parent of
    every per-game winePrefix; Lutris: the parent of every game's wine prefix; Bottles: its custom path.
    """
    found: list[Path] = []

    def _add(raw: Any) -> None:
        p = _resolve_existing_dir(_expand_home(raw, home) if isinstance(raw, str) and raw.strip() else None)
        if p is not None and p not in found and p != home and p != Path("/"):
            found.append(p)

    def _add_parent(raw: Any) -> None:
        if isinstance(raw, str) and raw.strip():
            _add(str(Path(_expand_home(raw, home)).parent))

    for rel in _HEROIC_CONFIGS:
        root = home / rel
        cfg = _read_json_safe(root / "config.json")
        defaults = cfg.get("defaultSettings") if isinstance(cfg, dict) else None
        if isinstance(defaults, dict):
            _add(defaults.get("defaultWinePrefixDir"))
            _add(defaults.get("defaultWinePrefix"))
            _add_parent(defaults.get("winePrefix"))
        try:
            game_cfgs = sorted((root / "GamesConfig").glob("*.json"))[:max_games]
        except OSError:
            game_cfgs = []
        for path in game_cfgs:
            raw = _read_json_safe(path)
            if not isinstance(raw, dict):
                continue
            for entry in [raw, *(v for v in raw.values() if isinstance(v, dict))]:
                _add_parent(entry.get("winePrefix"))
    lutris_dirs = [_lutris_games_dir(home), home / ".var" / "app" / "net.lutris.Lutris" / "config" / "lutris" / "games",
                   home / ".var" / "app" / "net.lutris.Lutris" / "data" / "lutris" / "games"]
    for games_dir in lutris_dirs:
        try:
            ymls = sorted(games_dir.glob("*.yml"))[:max_games]
        except OSError:
            continue
        for yml in ymls:
            try:
                data = _parse_simple_yaml(yml.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            game = data.get("game")
            if isinstance(game, dict):
                _add_parent(game.get("prefix"))
    for root, _ in bottles_roots(home):
        _add(str(root))
    for faugus_file, _ in _faugus_games_files(home):
        raw = _read_json_safe(faugus_file)
        if not isinstance(raw, list):
            continue
        for entry in raw[:max_games]:
            if isinstance(entry, dict):
                _add_parent(entry.get("prefix"))
    return found


_LUTRIS_TIMESTAMP_RE = re.compile(r"-\d{9,}$")


def lutris_slug_from_configpath(configpath: str) -> str:
    """Lutris names game configs "<slug>-<unix time>"; return the slug part."""
    return _LUTRIS_TIMESTAMP_RE.sub("", configpath.strip())


def _lutris_launch_cmd(is_flatpak: bool, slug: str, game_id: str) -> list[str]:
    """Lutris opens games by database id (exact) or by slug (what "lutris:rungame/" expects)."""
    if game_id:
        target = f"lutris:rungameid/{game_id}"
    elif slug:
        target = f"lutris:rungame/{slug}"
    else:
        return []
    return ["flatpak", "run", "net.lutris.Lutris", target] if is_flatpak else ["lutris", target]


def _lutris_entry_from_yaml(
    yml_path: Path,
    *,
    is_flatpak: bool = False,
    db_row: dict[str, Any] | None = None,
) -> ExternalLauncherGame | None:
    """Parse a single Lutris game .yml file (plus its pga.db row, when known) into ExternalLauncherGame.

    Lutris keeps name, slug and runner in pga.db; the .yml (named "<slug>-<timestamp>.yml")
    only holds the game/wine/system sections.
    """
    try:
        data = _parse_simple_yaml(yml_path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    row = db_row or {}

    game_section = data.get("game")
    game_dict = game_section if isinstance(game_section, dict) else {}

    exe_raw = game_dict.get("exe") or data.get("exe")
    working_dir_raw = game_dict.get("working_dir") or data.get("working_dir") or row.get("directory")
    base_dir = _resolve_existing_dir(working_dir_raw)
    prefix_raw = game_dict.get("prefix") or data.get("prefix") or row.get("prefix")
    prefix_dir = _resolve_existing_dir(prefix_raw)
    exe_path = _resolve_lutris_exe(exe_raw, base_dir, prefix_dir)
    if exe_path is None:
        return None

    game_dir = base_dir or exe_path.parent
    slug = (
        str(row.get("slug") or "").strip()
        or str(data.get("slug") or "").strip()
        or lutris_slug_from_configpath(yml_path.stem)
    )
    name = (
        str(row.get("name") or "").strip()
        or str(data.get("name") or "").strip()
        or slug.replace("-", " ").title()
        or yml_path.stem
    )
    runner = _normalize_runner(str(row.get("runner") or data.get("runner") or ""), exe_path)
    wine_section = data.get("wine")
    runtime = str(wine_section.get("version") or "") if isinstance(wine_section, dict) else ""
    game_id = str(row.get("id") or "").strip()

    return ExternalLauncherGame(
        source="lutris",
        name=name,
        exe_path=exe_path,
        game_dir=game_dir,
        prefix_dir=prefix_dir,
        runner=runner,
        launch_cmd=_lutris_launch_cmd(is_flatpak, slug, game_id),
        runtime=runtime,
        game_id=game_id,
    )


def _lutris_db_rows(db_path: Path) -> list[dict[str, Any]]:
    """Read installed games from pga.db (read-only); [] when missing or unreadable."""
    if not db_path.is_file():
        return []
    conn: sqlite3.Connection | None = None
    try:
        db_uri = f"file:{urllib.parse.quote(str(db_path))}?mode=ro"
        conn = sqlite3.connect(db_uri, uri=True)
        conn.row_factory = sqlite3.Row
        cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(games)").fetchall()}
        select_cols = [
            c
            for c in ("id", "name", "slug", "runner", "directory", "configpath", "installed", "exe", "prefix")
            if c in cols
        ]
        if not select_cols:
            return []
        query = f"SELECT {', '.join(select_cols)} FROM games"
        if "installed" in cols:
            query += " WHERE installed = 1"
        return [dict(row) for row in conn.execute(query)]
    except (sqlite3.Error, OSError):
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _scan_lutris(home: Path) -> list[ExternalLauncherGame]:
    """Scan Lutris pga.db and game YAML configs in read-only mode."""
    results: list[ExternalLauncherGame] = []
    seen_exes: set[Path] = set()

    def _add(item: ExternalLauncherGame | None) -> None:
        if item is None:
            return
        try:
            resolved = item.exe_path.resolve()
        except OSError:
            resolved = item.exe_path
        if resolved in seen_exes:
            return
        seen_exes.add(resolved)
        results.append(item)

    roots = [
        (home / ".local" / "share" / "lutris" / "pga.db", _lutris_games_dir(home), False),
        (
            home / ".var" / "app" / "net.lutris.Lutris" / "data" / "lutris" / "pga.db",
            home / ".var" / "app" / "net.lutris.Lutris" / "config" / "lutris" / "games",
            True,
        ),
    ]
    for db_path, games_dir, is_flatpak in roots:
        # 1. Database rows first: they carry the real name, slug and id of each game.
        used_configs: set[Path] = set()
        for row in _lutris_db_rows(db_path):
            cfg = str(row.get("configpath") or "").strip()
            if cfg:
                cfg_path = Path(cfg)
                if not cfg_path.is_absolute():
                    cfg_path = games_dir / (cfg if cfg.endswith(".yml") else f"{cfg}.yml")
                if cfg_path.is_file():
                    used_configs.add(cfg_path)
                    _add(_lutris_entry_from_yaml(cfg_path, is_flatpak=is_flatpak, db_row=row))
                    continue

            dir_path = _resolve_existing_dir(row.get("directory"))
            prefix_dir = _resolve_existing_dir(row.get("prefix"))
            exe_path = _resolve_lutris_exe(row.get("exe"), dir_path, prefix_dir)
            if exe_path is None:
                continue
            name = str(row.get("name") or "").strip() or exe_path.stem
            slug = str(row.get("slug") or "").strip()
            game_id = str(row.get("id") or "").strip()
            _add(
                ExternalLauncherGame(
                    source="lutris",
                    name=name,
                    exe_path=exe_path,
                    game_dir=dir_path or exe_path.parent,
                    prefix_dir=prefix_dir,
                    runner=_normalize_runner(str(row.get("runner") or ""), exe_path),
                    launch_cmd=_lutris_launch_cmd(is_flatpak, slug, game_id),
                    game_id=game_id,
                )
            )

        # 2. Configs without a database row (older Lutris, or a copied config).
        if not games_dir.is_dir():
            continue
        try:
            yml_files = sorted(games_dir.glob("*.yml"))
        except OSError:
            continue
        for yml_path in yml_files:
            if yml_path.is_file() and yml_path not in used_configs:
                _add(_lutris_entry_from_yaml(yml_path, is_flatpak=is_flatpak))

    return results


def _heroic_game_config(config_root: Path, app_name: str) -> dict[str, Any]:
    """Read Heroic GamesConfig/<app_name>.json if available."""
    if not app_name:
        return {}
    raw = _read_json_safe(config_root / "GamesConfig" / f"{app_name}.json")
    if not isinstance(raw, dict):
        return {}
    nested = raw.get(app_name)
    return nested if isinstance(nested, dict) else raw


def _heroic_build_game(
    config_root: Path,
    *,
    is_flatpak: bool,
    app_name: str,
    title: str,
    install_path: str,
    executable: str,
    platform: str,
    store: str = "",
) -> ExternalLauncherGame | None:
    """Construct ExternalLauncherGame from a Heroic installed entry + GamesConfig."""
    game_cfg = _heroic_game_config(config_root, app_name)
    exe_candidate = str(game_cfg.get("targetExe") or executable or "").strip()
    base_dir = _resolve_existing_dir(install_path)
    prefix_dir = _resolve_existing_dir(game_cfg.get("winePrefix"))
    if len(exe_candidate) >= 3 and exe_candidate[1] == ":" and exe_candidate[2] in ("\\", "/"):
        drive = exe_candidate[0].upper()
        rel = exe_candidate[3:].replace("\\", "/").lstrip("/")
        if drive == "Z":
            exe_candidate = f"/{rel}"
        elif drive == "C" and prefix_dir is not None:
            for dc in (prefix_dir / "drive_c", prefix_dir / "pfx" / "drive_c"):
                cand = dc / rel
                if cand.is_file():
                    exe_candidate = str(cand)
                    break
        else:
            exe_candidate = rel
    else:
        exe_candidate = exe_candidate.replace("\\", "/")
    exe_path = _resolve_existing_file(exe_candidate, base_dir=base_dir)
    if exe_path is None:
        return None
    runner = _normalize_runner(platform, exe_path)
    name = title.strip() or app_name or exe_path.stem
    if app_name:
        launch_cmd = (
            ["flatpak", "run", "com.heroicgameslauncher.hgl", f"heroic://launch/{app_name}"]
            if is_flatpak
            else ["heroic", f"heroic://launch/{app_name}"]
        )
    else:
        launch_cmd = []

    wine_version = game_cfg.get("wineVersion")
    runtime = str(wine_version.get("name") or "") if isinstance(wine_version, dict) else ""

    return ExternalLauncherGame(
        source="heroic",
        name=name,
        exe_path=exe_path,
        game_dir=base_dir or exe_path.parent,
        prefix_dir=prefix_dir,
        runner=runner,
        launch_cmd=launch_cmd,
        runtime=runtime,
        store=store,
        game_id=app_name,
    )


def _scan_heroic(home: Path) -> list[ExternalLauncherGame]:
    """Scan native and Flatpak Heroic Games Launcher installs."""
    results: list[ExternalLauncherGame] = []
    seen_exes: set[Path] = set()

    def _add(item: ExternalLauncherGame | None) -> None:
        if item is None:
            return
        try:
            resolved = item.exe_path.resolve()
        except OSError:
            resolved = item.exe_path
        if resolved in seen_exes:
            return
        seen_exes.add(resolved)
        results.append(item)

    roots = [
        (home / ".config" / "heroic", False),
        (home / ".var" / "app" / "com.heroicgameslauncher.hgl" / "config" / "heroic", True),
    ]
    for config_root, is_flatpak in roots:
        if not config_root.is_dir():
            continue

        # 1. Epic / Legendary
        leg_raw = _read_json_safe(config_root / "legendaryConfig" / "legendary" / "installed.json")
        if isinstance(leg_raw, dict):
            for key, entry in leg_raw.items():
                if not isinstance(entry, dict):
                    continue
                app_name = str(entry.get("app_name") or key or "")
                _add(
                    _heroic_build_game(
                        config_root,
                        is_flatpak=is_flatpak,
                        app_name=app_name,
                        title=str(entry.get("title") or ""),
                        install_path=str(entry.get("install_path") or ""),
                        executable=str(entry.get("executable") or ""),
                        platform=str(entry.get("platform") or ""),
                        store="epic",
                    )
                )

        # 2. GOG
        gog_raw = _read_json_safe(config_root / "gog_store" / "installed.json")
        gog_entries: list[Any] = []
        if isinstance(gog_raw, dict) and isinstance(gog_raw.get("installed"), list):
            gog_entries = gog_raw["installed"]
        elif isinstance(gog_raw, list):
            gog_entries = gog_raw
        for entry in gog_entries:
            if not isinstance(entry, dict):
                continue
            _add(
                _heroic_build_game(
                    config_root,
                    is_flatpak=is_flatpak,
                    app_name=str(entry.get("appName") or entry.get("app_name") or ""),
                    title=str(entry.get("title") or ""),
                    install_path=str(entry.get("install_path") or ""),
                    executable=str(entry.get("executable") or ""),
                    platform=str(entry.get("platform") or ""),
                    store="gog",
                )
            )

        # 3. Amazon / Nile
        nile_raw = _read_json_safe(config_root / "nile_config" / "nile" / "installed.json")
        nile_entries: list[Any] = []
        if isinstance(nile_raw, list):
            nile_entries = nile_raw
        elif isinstance(nile_raw, dict):
            nile_entries = list(nile_raw.values())
        for entry in nile_entries:
            if not isinstance(entry, dict):
                continue
            _add(
                _heroic_build_game(
                    config_root,
                    is_flatpak=is_flatpak,
                    app_name=str(entry.get("id") or entry.get("app_name") or ""),
                    title=str(entry.get("title") or ""),
                    install_path=str(entry.get("path") or entry.get("install_path") or ""),
                    executable=str(entry.get("executable") or ""),
                    platform=str(entry.get("platform") or ""),
                    store="amazon",
                )
            )

        # 4. Sideloaded apps
        side_raw = _read_json_safe(config_root / "sideload_apps" / "library.json")
        side_entries: list[Any] = []
        if isinstance(side_raw, dict) and isinstance(side_raw.get("games"), list):
            side_entries = side_raw["games"]
        elif isinstance(side_raw, list):
            side_entries = side_raw
        for entry in side_entries:
            if not isinstance(entry, dict):
                continue
            install_info = entry.get("install")
            install_dict = install_info if isinstance(install_info, dict) else {}
            _add(
                _heroic_build_game(
                    config_root,
                    is_flatpak=is_flatpak,
                    app_name=str(entry.get("app_name") or ""),
                    title=str(entry.get("title") or ""),
                    install_path=str(entry.get("folder_name") or install_dict.get("install_path") or ""),
                    executable=str(install_dict.get("executable") or entry.get("executable") or ""),
                    platform=str(install_dict.get("platform") or entry.get("platform") or ""),
                )
            )

    return results


def _resolve_bottles_exe(raw_path: str, bottle_dir: Path) -> Path | None:
    """Resolve a Bottles External_Programs path (POSIX, Z:\\... -> /, or C:\\... -> drive_c)."""
    for path in _wine_config_paths(raw_path, bottle_dir):
        if (exe := _resolve_existing_file(path)) is not None:
            return exe
    return None


def _scan_bottles(home: Path) -> list[ExternalLauncherGame]:
    """Scan native and Flatpak Bottles bottle.yml External_Programs entries."""
    results: list[ExternalLauncherGame] = []
    seen_exes: set[Path] = set()

    roots = [(root, is_flatpak) for root, is_flatpak in bottles_roots(home)]
    for bottles_root, is_flatpak in roots:
        if not bottles_root.is_dir():
            continue
        try:
            subdirs = sorted(bottles_root.iterdir())
        except OSError:
            continue
        for bottle_dir in subdirs:
            if not bottle_dir.is_dir() or bottle_dir.is_symlink():
                continue
            yml_path = bottle_dir / "bottle.yml"
            if not yml_path.is_file():
                continue
            try:
                data = _parse_simple_yaml(yml_path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue

            bottle_name = str(data.get("Name") or "").strip() or bottle_dir.name
            ext_progs = data.get("External_Programs")
            if not isinstance(ext_progs, dict):
                continue
            for prog_entry in ext_progs.values():
                if not isinstance(prog_entry, dict):
                    continue
                exe_path = _resolve_bottles_exe(str(prog_entry.get("path") or ""), bottle_dir)
                if exe_path is None:
                    continue
                try:
                    resolved = exe_path.resolve()
                except OSError:
                    resolved = exe_path
                if resolved in seen_exes:
                    continue
                seen_exes.add(resolved)

                prog_name = str(prog_entry.get("name") or "").strip() or exe_path.stem
                folders = _wine_config_paths(str(prog_entry.get("folder") or ""), bottle_dir)
                game_dir = next((folder for folder in folders if _resolve_existing_dir(folder)), exe_path.parent)
                if is_flatpak:
                    launch_cmd = [
                        "flatpak",
                        "run",
                        "--command=bottles-cli",
                        "com.usebottles.bottles",
                        "run",
                        "-b",
                        bottle_name,
                        "-p",
                        prog_name,
                    ]
                else:
                    launch_cmd = ["bottles-cli", "run", "-b", bottle_name, "-p", prog_name]

                results.append(
                    ExternalLauncherGame(
                        source="bottles",
                        name=prog_name,
                        exe_path=exe_path,
                        game_dir=game_dir,
                        prefix_dir=bottle_dir,
                        runner="wine",
                        launch_cmd=launch_cmd,
                        runtime=str(data.get("Runner") or ""),
                    )
                )
    return results


def _scan_faugus(home: Path, max_games: int = 5000) -> list[ExternalLauncherGame]:
    """Scan native and Flatpak Faugus Launcher games.json files."""
    results: list[ExternalLauncherGame] = []
    seen_exes: set[Path] = set()

    for games_file, is_flatpak in _faugus_games_files(home):
        raw = _read_json_safe(games_file)
        if not isinstance(raw, list):
            continue
        for entry in raw[:max_games]:
            if not isinstance(entry, dict):
                continue
            title = str(entry.get("title") or "").strip()
            raw_path = str(entry.get("path") or "").strip()
            if not title or not raw_path:
                continue
            raw_runner = str(entry.get("runner") or "").strip()
            if raw_runner.lower() == "steam":
                continue
            exe_path = _resolve_existing_file(_expand_home(raw_path, home))
            if exe_path is None:
                continue
            try:
                resolved = exe_path.resolve()
            except OSError:
                resolved = exe_path
            if resolved in seen_exes:
                continue
            seen_exes.add(resolved)

            raw_prefix = str(entry.get("prefix") or "").strip()
            prefix_dir = _resolve_existing_dir(_expand_home(raw_prefix, home)) if raw_prefix else None
            runner = _normalize_runner(raw_runner, exe_path)
            runtime = "" if runner == "linux" else raw_runner
            game_id = str(entry.get("gameid") or "").strip()
            if game_id:
                # Same command Faugus writes into the Steam shortcuts it creates.
                launch_cmd = (
                    [
                        "flatpak", "run", "--command=/app/bin/faugus-launcher",
                        "io.github.Faugus.faugus-launcher", "--game", game_id,
                    ]
                    if is_flatpak
                    else ["faugus-launcher", "--game", game_id]
                )
            else:
                launch_cmd = []

            results.append(
                ExternalLauncherGame(
                    source="faugus",
                    name=title,
                    exe_path=exe_path,
                    game_dir=exe_path.parent,
                    prefix_dir=prefix_dir,
                    runner=runner,
                    launch_cmd=launch_cmd,
                    runtime=runtime,
                    game_id=game_id,
                )
            )
    return results


def scan_external_launcher_games(home_dir: Path | None = None) -> list[ExternalLauncherGame]:
    """Read-only scan of Lutris, Heroic, Bottles, and Faugus games with existing executables."""
    home = home_dir or Path.home()
    games: list[ExternalLauncherGame] = []
    games.extend(_scan_lutris(home))
    games.extend(_scan_heroic(home))
    games.extend(_scan_bottles(home))
    games.extend(_scan_faugus(home))
    return games
