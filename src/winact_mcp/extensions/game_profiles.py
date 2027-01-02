"""Static game capabilities. This catalog never imports a game or initializes a backend."""
from __future__ import annotations

from dataclasses import dataclass
from ntpath import basename


@dataclass(frozen=True, slots=True)
class GameProfile:
    name: str
    executables: frozenset[str] = frozenset()
    extra_tools: frozenset[str] = frozenset()
    dark_tooltip_rims: frozenset[str] = frozenset()

    def matches_process(self, path: str) -> bool:
        """Match Windows-reported process paths, never a title or command line."""
        return basename(path).casefold() in self.executables


POE2 = GameProfile('poe2', executables=frozenset({
    'pathofexile.exe', 'pathofexilesteam.exe', 'pathofexile_x64.exe',
    'pathofexile_x64steam.exe', 'pathofexile2.exe', 'pathofexile2steam.exe',
}))
GW2 = GameProfile('gw2', executables=frozenset({'gw2-64.exe', 'gw2.exe'}),
                  dark_tooltip_rims=frozenset({'gw2-64.exe'}))
# WoW's legacy actions use the caller's guarded target, not process-name inference.
WOW = GameProfile('wow', extra_tools=frozenset({
    'screen_info', 'screenshot', 'hit_test', 'click', 'hotkey', 'scroll', 'mouse_move_relative',
}))
GAME_PROFILES = (POE2, GW2, WOW)
DARK_TOOLTIP_CLIENTS = frozenset().union(*(profile.dark_tooltip_rims for profile in GAME_PROFILES))
