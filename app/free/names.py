"""Match team names across sources (ESPN 'Manchester United' vs football-data 'Man United')."""
from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

_REPLACE = {
    "manchester": "man", "united": "utd", "nottingham": "nottm", "saint": "st", "sporting": "sp",
    "wolverhampton wanderers": "wolves", "brighton and hove albion": "brighton", "tottenham hotspur": "tottenham",
    "west ham utd": "west ham", "newcastle utd": "newcastle", "leeds utd": "leeds", "sheffield wednesday": "sheffield weds",
    "queens park rangers": "qpr", "paris saint germain": "paris sg", "paris st germain": "paris sg",
    "internazionale": "inter", "athletic club": "ath bilbao", "atletico madrid": "ath madrid", "atletico": "ath",
    "borussia monchengladbach": "mgladbach", "borussia dortmund": "dortmund", "bayer leverkusen": "leverkusen",
    "eintracht frankfurt": "ein frankfurt", "real sociedad": "sociedad", "deportivo alaves": "alaves",
}
_DROP = {"fc", "cf", "afc", "sc", "ac", "the", "club", "de", "cd", "ud", "sv", "fk", "as", "ss", "us", "calcio",
         "albion", "and", "hove", "rovers", "athletic", "wanderers", "hotspur", "1899", "1904", "1909"}


def norm(name: str) -> str:
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ").replace("'", "")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = " ".join(s.split())
    for k in sorted(_REPLACE, key=len, reverse=True):
        s = re.sub(rf"\b{k}\b", _REPLACE[k], s)
    toks = [t for t in s.split() if t not in _DROP]
    return " ".join(toks) or s


def similarity(a: str, b: str) -> float:
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ta, tb = set(na.split()), set(nb.split())
    tok = len(ta & tb) / max(len(ta | tb), 1)
    seq = SequenceMatcher(None, na, nb).ratio()
    contained = 0.9 if (na in nb or nb in na) else 0.0
    return max(seq, tok, contained)


def match_fixture(home: str, away: str, candidates: list, key=lambda c: (c.home, c.away),
                  min_each: float = 0.6, min_total: float = 1.45):
    """Best candidate whose (home, away) both resemble ours; None if nothing is close enough."""
    best, best_score = None, 0.0
    for c in candidates:
        ch, ca = key(c)
        sh, sa = similarity(home, ch), similarity(away, ca)
        if sh >= min_each and sa >= min_each and sh + sa > best_score:
            best, best_score = c, sh + sa
    return best if best_score >= min_total else None
