#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Calendrier des séances NYSE (jours fériés compris), sans dépendance externe.

Règles NYSE (Rule 7.2) :
  - Jour de l'An (1er janvier ; dimanche -> lundi ; samedi -> PAS de report au vendredi)
  - Martin Luther King (3e lundi de janvier), Presidents' Day (3e lundi de février)
  - Vendredi saint, Memorial Day (dernier lundi de mai)
  - Juneteenth (19 juin, depuis 2022), Independence Day (4 juillet), Noël (25 décembre) :
    samedi -> vendredi, dimanche -> lundi
  - Labor Day (1er lundi de septembre), Thanksgiving (4e jeudi de novembre)
  - Fermetures exceptionnelles annoncées par le NYSE : liste SPECIAL_CLOSURES (à compléter).

Usage en ligne de commande (utilisé par le workflow) :
  python pipeline/nyse.py expected            -> dernière séance close (AAAA-MM-JJ)
  python pipeline/nyse.py lag AAAA-MM-JJ      -> nombre de séances manquantes depuis cette date
  python pipeline/nyse.py session-of-meta FICHIER_META_JSON -> séance contenue dans les données
"""

import json, sys
from datetime import date, datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
# Après cette heure (New York), la séance du jour est considérée comme close et ses cours publiés.
CLOSE_CUTOFF = dtime(16, 30)
OPEN_TIME = dtime(9, 30)

# Fermetures exceptionnelles (deuil national, etc.). Source : annonces NYSE.
SPECIAL_CLOSURES = {
    date(2018, 12, 5),   # funérailles de George H. W. Bush
    date(2025, 1, 9),    # funérailles de Jimmy Carter
}


def _easter(y):
    a = y % 19; b = y // 100; c = y % 100; d = b // 4; e = b % 4
    f = (b + 8) // 25; g = (b - f + 1) // 3; h = (19 * a + b - d - g + 15) % 30
    i = c // 4; k = c % 4; l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31; day = ((h + l - 7 * m + 114) % 31) + 1
    return date(y, month, day)


def _nth_weekday(y, month, weekday, n):
    d = date(y, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _last_weekday(y, month, weekday):
    d = date(y + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d):
    if d.weekday() == 5: return d - timedelta(days=1)
    if d.weekday() == 6: return d + timedelta(days=1)
    return d


def holidays(y):
    h = set()
    ny = date(y, 1, 1)
    if ny.weekday() == 6: h.add(ny + timedelta(days=1))
    elif ny.weekday() != 5: h.add(ny)
    h.add(_nth_weekday(y, 1, 0, 3))            # Martin Luther King
    h.add(_nth_weekday(y, 2, 0, 3))            # Washington's Birthday
    h.add(_easter(y) - timedelta(days=2))      # Vendredi saint
    h.add(_last_weekday(y, 5, 0))              # Memorial Day
    if y >= 2022: h.add(_observed(date(y, 6, 19)))   # Juneteenth
    h.add(_observed(date(y, 7, 4)))            # Independence Day
    h.add(_nth_weekday(y, 9, 0, 1))            # Labor Day
    h.add(_nth_weekday(y, 11, 3, 4))           # Thanksgiving
    h.add(_observed(date(y, 12, 25)))          # Noël
    return h


def is_trading_day(d):
    return d.weekday() < 5 and d not in holidays(d.year) and d not in SPECIAL_CLOSURES


def previous_trading_day(d):
    d -= timedelta(days=1)
    while not is_trading_day(d): d -= timedelta(days=1)
    return d


def last_completed_session(now=None):
    """Dernière séance dont la clôture est passée (heure de New York)."""
    now = (now or datetime.now(timezone.utc)).astimezone(NY)
    d = now.date()
    if is_trading_day(d) and now.time() >= CLOSE_CUTOFF:
        return d
    return previous_trading_day(d)


def market_open_now(now=None):
    now = (now or datetime.now(timezone.utc)).astimezone(NY)
    return is_trading_day(now.date()) and OPEN_TIME <= now.time() < CLOSE_CUTOFF


def sessions_between(a, b):
    """Nombre de séances d telles que a < d <= b."""
    n, d = 0, a
    while d < b:
        d += timedelta(days=1)
        if is_trading_day(d): n += 1
    return n


def session_of_meta(meta):
    """Séance de clôture contenue dans un meta.json. Les anciens fichiers (sans session_date)
    sont datés par la dernière séance close au moment de leur génération."""
    s = meta.get("session_date")
    if s: return date.fromisoformat(s)
    g = meta.get("generated_at")
    if g: return last_completed_session(datetime.fromisoformat(g))
    return None


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "expected"
    if cmd == "expected":
        print(last_completed_session().isoformat())
    elif cmd == "lag":
        print(sessions_between(date.fromisoformat(sys.argv[2]), last_completed_session()))
    elif cmd == "session-of-meta":
        try:
            s = session_of_meta(json.load(open(sys.argv[2], encoding="utf-8")))
            print(s.isoformat() if s else "")
        except Exception:
            print("")
    else:
        sys.exit(f"commande inconnue : {cmd}")
