"""Pemetaan status ESPN — `state == "post"` BUKAN berarti selesai.

Bug yang ditutup (2026-08-05): `_parse_event` memetakan `state == "post"` → `finished`
tanpa melihat flag `completed`. Padahal `post` hanya berarti "jendela waktunya lewat"
dan mencakup STATUS_POSTPONED / CANCELED / ABANDONED / FORFEIT. Akibatnya laga DITUNDA
tersimpan sebagai hasil **0-0 sungguhan** (terukur 12 baris, 7 di antaranya satu
matchday Venezuela).

Kerusakannya bukan tampilan: 0-0 palsu itu lolos filter `status=='finished' AND
home_score IS NOT NULL` sehingga ikut dihitung `form_calculator`, MLE `dc_ratings`,
goal-streak, dan H2H sebagai imbang yang tak pernah terjadi.

Kosakata status mengikuti yang SUDAH dipakai jalur Sofascore (`sofascore._STATUS_MAP`):
scheduled | live | finished | postponed | cancelled — dua scraper untuk hal yang sama
tak boleh punya dua konvensi.
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from backend.scraper.espn import _parse_event


def _event(state: str, name: str, completed: bool, hs="2", as_="1"):
    return {
        "id": "401900000",
        "date": "2026-08-06T01:00Z",
        "competitions": [{
            "status": {"type": {"state": state, "name": name, "completed": completed}},
            "competitors": [
                {"homeAway": "home", "score": hs, "team": {"id": "1", "displayName": "Home FC"}},
                {"homeAway": "away", "score": as_, "team": {"id": "2", "displayName": "Away FC"}},
            ],
        }],
    }


def _parse(**kw):
    return _parse_event(_event(**kw), "Liga Uji")


# ─── Inti bug ────────────────────────────────────────────────────────────────

def test_postponed_is_not_finished():
    p = _parse(state="post", name="STATUS_POSTPONED", completed=False, hs="0", as_="0")
    assert p["status"] == "postponed"


def test_postponed_never_writes_score():
    """ESPN mengembalikan score "0" untuk laga ditunda. Menuliskannya melahirkan
    hasil 0-0 yang tak pernah terjadi — dan itu lolos filter `home_score IS NOT NULL`
    sehingga masuk form/DC-ratings/H2H sebagai imbang sungguhan."""
    p = _parse(state="post", name="STATUS_POSTPONED", completed=False, hs="0", as_="0")
    assert p["home_score"] is None and p["away_score"] is None


@pytest.mark.parametrize("name", [
    "STATUS_CANCELED", "STATUS_CANCELLED", "STATUS_ABANDONED", "STATUS_FORFEIT",
])
def test_cancelled_family_is_not_finished(name):
    p = _parse(state="post", name=name, completed=False, hs="0", as_="0")
    assert p["status"] == "cancelled"
    assert p["home_score"] is None


def test_unknown_post_status_fails_safe_to_cancelled():
    """Status `post` yang belum kita kenal TIDAK boleh jatuh ke `finished` — laga
    tanpa `completed` tak boleh masuk korpus sebagai hasil. Arah gagalnya aman."""
    p = _parse(state="post", name="STATUS_SOMETHING_NEW", completed=False)
    assert p["status"] == "cancelled"
    assert p["home_score"] is None


# ─── Kontrol diskriminatif: laga sungguhan TIDAK boleh ikut berubah ──────────

@pytest.mark.parametrize("name", ["STATUS_FINAL", "STATUS_FULL_TIME"])
def test_completed_match_is_finished_with_score(name):
    """Tanpa kontrol ini, implementasi "semua post → postponed" juga lolos hijau
    dan seluruh hasil pertandingan lenyap dari korpus."""
    p = _parse(state="post", name=name, completed=True, hs="3", as_="1")
    assert p["status"] == "finished"
    assert (p["home_score"], p["away_score"]) == (3, 1)


def test_genuine_nil_nil_is_preserved():
    """0-0 SUNGGUHAN (completed=True) harus tetap tersimpan — fix ini tak boleh
    membuang imbang tanpa gol yang benar-benar terjadi."""
    p = _parse(state="post", name="STATUS_FULL_TIME", completed=True, hs="0", as_="0")
    assert p["status"] == "finished"
    assert (p["home_score"], p["away_score"]) == (0, 0)


def test_scheduled_unchanged():
    p = _parse(state="pre", name="STATUS_SCHEDULED", completed=False)
    assert p["status"] == "scheduled"
    assert p["home_score"] is None


def test_in_progress_not_treated_as_result():
    """Laga berjalan bukan hasil: statusnya tetap non-finished dan skornya tak
    ditulis (perilaku lama juga begitu — dijaga agar tak regresi)."""
    p = _parse(state="in", name="STATUS_FIRST_HALF", completed=False, hs="1", as_="0")
    assert p["status"] != "finished"
    assert p["home_score"] is None


# ─── Konvensi lintas-scraper ─────────────────────────────────────────────────

def test_vocabulary_matches_sofascore():
    """Dua scraper untuk hal yang sama harus memakai satu kosakata. Kalau salah
    satu menambah nilai sendiri, konsumen status akan menemukan nilai tak dikenal
    di sebagian liga saja — kelas bug yang paling sulit dilacak."""
    from backend.scraper.sofascore import _STATUS_MAP
    sofa_vocab = set(_STATUS_MAP.values())
    espn_vocab = set()
    for state, name, done in (
        ("pre", "STATUS_SCHEDULED", False),
        ("in", "STATUS_FIRST_HALF", False),
        ("post", "STATUS_FULL_TIME", True),
        ("post", "STATUS_POSTPONED", False),
        ("post", "STATUS_CANCELED", False),
    ):
        espn_vocab.add(_parse(state=state, name=name, completed=done)["status"])
    assert espn_vocab <= sofa_vocab, f"ESPN memakai nilai di luar konvensi: {espn_vocab - sofa_vocab}"


def test_round_season_and_venue_metadata_are_retained():
    event = _event(state="pre", name="STATUS_SCHEDULED", completed=False)
    event["season"] = {"displayName": "2026-27"}
    event["competitions"][0].update({
        "type": {"text": "2nd Round"},
        "neutralSite": False,
        "venue": {"fullName": "Bloomfield Road", "address": {"city": "Blackpool", "country": "England"}},
    })

    parsed = _parse_event(event, "Carabao Cup")

    assert parsed["season"] == "2026-2027"
    assert parsed["provider"] == "espn"
    context = parsed["competition_context"]
    assert context["round_name"] == "2nd Round"
    assert context["neutral_site"] is False
    assert context["venue_name"] == "Bloomfield Road"


def test_explicit_leg_metadata_is_two_legged():
    event = _event(state="pre", name="STATUS_SCHEDULED", completed=False)
    event["competitions"][0].update({"type": {"text": "Semifinals"}, "leg": 2})

    context = _parse_event(event, "Carabao Cup")["competition_context"]

    assert context["tie_format"] == "TWO_LEG"
    assert context["leg_number"] == 2


def test_alt_game_note_retains_second_round_from_real_scoreboard_shape():
    event = _event(state="pre", name="STATUS_SCHEDULED", completed=False)
    event["season"] = {"year": 2026, "type": 14283, "slug": "second-round"}
    event["competitions"][0]["altGameNote"] = "Carabao Cup, Second Round"

    parsed = _parse_event(event, "Carabao Cup")

    assert parsed["competition_context"]["round_name"] == "Second Round"
