"""Brahma's four faces and the Brahma Score.

Brahma is shown with four faces looking in four directions. Each in-play report speaks through them:

  🌕 Artha   · the market   what the odds (pre-match and live) say
  ⚔️ Yuddha  · the battle   what is happening on the pitch (live xG, shots, pressure)
  🔮 Shakuna · the omens    team news: lineups, injuries, suspensions          (full only)
  📜 Smriti  · memory       season form and xG compared with the odds          (full only)
  🪷 Brahma's vision        the verdict and the Brahma Score

The Brahma Score (0-100) is a conviction summary: how strongly the edge and the four faces
point the same way. It is NOT a probability and has not been backtested. Its parts are shown
so it can be checked, and it can never rise above 35 when the edge looks suspicious (CHECK).
"""
from __future__ import annotations

from dataclasses import dataclass, field

STAGES = ((80, "Radiant", "The four faces agree."),
          (60, "Awakened", "Most faces lean the same way."),
          (40, "Stirring", "The faces are divided."),
          (0, "Dormant", "The faces see no opening."))


@dataclass
class Score:
    value: int
    parts: list[tuple[str, int]] = field(default_factory=list)

    @property
    def stage(self) -> tuple[str, str]:
        for floor, name, line in STAGES:
            if self.value >= floor:
                return name, line
        return STAGES[-1][1], STAGES[-1][2]

    @property
    def petals(self) -> str:
        n = max(0, min(5, round(self.value / 20)))
        return "🪷" * n + "·" * (5 - n)


def _side(sel: str) -> str | None:
    if sel in ("home", "draw", "away"):
        return sel
    if sel.startswith("over"):
        return "over"
    if sel.startswith("under"):
        return "under"
    return None


def brahma_score(selection: str, ev: float, flag: str, *, xg_live: tuple[float, float] | None,
                 goals: tuple[int, int], xg_is_proxy: bool, prematch_estimated: bool,
                 home: str, away: str, omen_flags: list[str] | None = None) -> Score:
    parts: list[tuple[str, int]] = []
    # Artha: the size of the edge (±40 at ±10% EV)
    edge = int(round(max(-1.0, min(1.0, ev / 0.10)) * 40))
    parts.append(("edge", edge))

    # Yuddha: does the run of play support the selection?
    side = _side(selection)
    if xg_live and xg_live[0] is not None and side:
        dx = xg_live[0] - xg_live[1]
        tot_xg, tot_goals = xg_live[0] + xg_live[1], goals[0] + goals[1]
        pts = 0
        if side == "home":
            pts = 10 if dx >= 0.3 else (-10 if dx <= -0.3 else 0)
        elif side == "away":
            pts = 10 if dx <= -0.3 else (-10 if dx >= 0.3 else 0)
        elif side == "draw":
            pts = 5 if abs(dx) < 0.3 else -5
        elif side == "over":
            pts = 10 if tot_xg >= tot_goals + 0.5 else (-5 if tot_xg < tot_goals else 0)
        elif side == "under":
            pts = 10 if tot_xg < tot_goals else (-5 if tot_xg >= tot_goals + 0.5 else 0)
        parts.append(("battle", pts))

    # Shakuna + Smriti: omens from team news and season form (only after /analyze N full)
    if omen_flags and side in ("home", "away"):
        mine, theirs = (home, away) if side == "home" else (away, home)
        pts = 0
        for f in omen_flags:
            if f.startswith(f"{mine} missing key") or f.startswith(f"{mine} top-value"):
                pts -= 10
            elif f.startswith(f"{theirs} missing key") or f.startswith(f"{theirs} top-value"):
                pts += 10
            elif f.startswith(f"Season xG says {mine} should create more"):
                pts += 5
            elif f.startswith(f"Odds expect more from {mine}"):
                pts -= 5
        parts.append(("omens", max(-20, min(20, pts))))

    # quality of what we can see
    q = (0 if xg_is_proxy else 5) - (10 if prematch_estimated else 0)
    parts.append(("clarity", q))

    value = 50 + sum(p for _, p in parts)
    # "the faces agree" needs faces that actually spoke: market alone can't reach Radiant
    spoke = 1 + sum(1 for k, _ in parts if k in ("battle", "omens"))
    if spoke == 1 and value > 65:
        value = 65
        parts.append(("only the market spoke", 0))
    elif spoke == 2 and value > 79:
        value = 79
        parts.append(("two faces spoke", 0))
    if flag == "CHECK":
        value = min(value, 35)
        parts.append(("suspicious edge cap", 0))
    return Score(int(max(0, min(100, value))), parts)


def format_score(sc: Score) -> str:
    name, line = sc.stage
    caps = {"suspicious edge cap": " (capped: edge looks too good)",
            "only the market spoke": " (capped: only the market has spoken)",
            "two faces spoke": " (capped: two faces silent)"}
    detail = ", ".join(f"{k} {v:+d}" for k, v in sc.parts if k not in caps)
    cap = next((caps[k] for k, _ in sc.parts if k in caps and k == "suspicious edge cap"), None) or \
        next((caps[k] for k, _ in sc.parts if k in caps), "")
    return (f"<b>Brahma Score {sc.value}</b> {sc.petals} · {name}{cap}\n<i>{line}</i>\n"
            f"<i>base 50, {detail}. A measure of conviction, not a probability.</i>")


FACE = {
    "artha": "🌕 <b>Artha</b> · the market",
    "yuddha": "⚔️ <b>Yuddha</b> · the battle",
    "shakuna": "🔮 <b>Shakuna</b> · the omens",
    "smriti": "📜 <b>Smriti</b> · memory",
    "vision": "🪷 <b>Brahma's vision</b>",
}
SLEEPING = "<i>sleeping: send /analyze {n} full to wake this face (~7 requests the first time)</i>"
