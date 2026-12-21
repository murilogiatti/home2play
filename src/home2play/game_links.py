"""External game reference portals (pure URL builders, no login or scraping)."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote_plus


@dataclass(frozen=True)
class GamePortalLink:
    key: str
    label: str
    url: str
    needs_appid: bool = False


def build_game_links(name: str, steam_appid: int | None = None) -> list[GamePortalLink]:
    """Build direct reference links for a Windows game.

    AppID-based portals (ProtonDB, SteamDB, ShareDeck) are included only when a real Steam AppID
    is known; search-based portals use the URL-encoded game title.
    """
    links: list[GamePortalLink] = []
    valid_appid = isinstance(steam_appid, int) and not isinstance(steam_appid, bool) and 0 < steam_appid <= 0x7FFFFFFF
    if valid_appid and steam_appid is not None:
        links.append(GamePortalLink("protondb", "ProtonDB", f"https://www.protondb.com/app/{steam_appid}", True))
        links.append(GamePortalLink("steamdb", "SteamDB", f"https://steamdb.info/app/{steam_appid}/", True))
        links.append(GamePortalLink("sharedeck", "ShareDeck", f"https://sharedeck.games/apps/{steam_appid}", True))

    clean_name = " ".join(name.split())
    if clean_name:
        q = quote_plus(clean_name)
        links.append(
            GamePortalLink("pcgamingwiki", "PCGamingWiki", f"https://www.pcgamingwiki.com/w/index.php?search={q}")
        )
        links.append(GamePortalLink("howlongtobeat", "HowLongToBeat", f"https://howlongtobeat.com/?q={q}"))
        links.append(
            GamePortalLink("areweanticheatyet", "AreWeAntiCheatYet", f"https://areweanticheatyet.com/?search={q}")
        )
        links.append(GamePortalLink("steamdeckhq", "SteamDeckHQ", f"https://steamdeckhq.com/?s={q}"))
        links.append(GamePortalLink("nexusmods", "Nexus Mods", f"https://www.nexusmods.com/games?keyword={q}"))
    return links
