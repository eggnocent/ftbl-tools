"""Pin (liga, nama) → identitas untuk nama yang dipakai DUA klub berbeda.

Yang paling penting di suite ini adalah kontrol NEGATIF-nya: pin adalah palu
paling tumpul di sistem identitas (ia menang atas anchor provider), jadi ia
harus terbukti TIDAK menyentuh apa pun di luar daftar yang diverifikasi manusia.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.services import team_identity_league_pins as P


def test_pin_resolves_exact_league_and_name():
    assert P.resolve_pin("Salvadoran Primera Division", "Alianza FC") == 341
    assert P.resolve_pin("Liga BetPlay", "Alianza FC") == 340


def test_same_name_different_league_resolves_to_different_clubs():
    """Inti fitur ini: liga adalah satu-satunya pemisah yang tersedia."""
    salvador = P.resolve_pin("Salvadoran Primera Division", "Alianza FC")
    colombia = P.resolve_pin("Copa Colombia", "Alianza FC")
    assert salvador != colombia


def test_unpinned_name_returns_none():
    """KONTROL: klub lain tak boleh ikut terpengaruh."""
    assert P.resolve_pin("Premier League", "Liverpool") is None
    assert P.resolve_pin("La Liga", "Barcelona") is None
    assert P.resolve_pin("Uruguayan Primera", "Nacional") is None


def test_unpinned_league_for_a_pinned_name_returns_none():
    """Nama yang dipin di liga A tak boleh bocor ke liga B."""
    assert P.resolve_pin("Champions League", "Fortaleza") is None
    assert P.resolve_pin("Salvadoran Primera Division", "CD FAS") is None


def test_name_matching_is_accent_and_punctuation_insensitive():
    assert P.resolve_pin("Brasileirão Série A", "FORTALEZA") == 738
    assert P.resolve_pin("Brasileirão Série A", "Fortaleza.") == 738


def test_empty_inputs_never_match():
    assert P.resolve_pin(None, None) is None
    assert P.resolve_pin("", "") is None
    assert P.resolve_pin("Liga BetPlay", None) is None


def test_shipped_pins_have_no_conflicting_duplicates():
    """Dua entri untuk satu (liga, nama) = dua keputusan yang saling menimpa."""
    seen: dict[tuple[str, str], int] = {}
    for pin in P.VERIFIED_PINS:
        key = P._key(pin.league, pin.team_name)
        assert key not in seen or seen[key] == pin.canonical_team_id, (
            f"pin bertentangan untuk {key}"
        )
        seen[key] = pin.canonical_team_id


def test_shipped_pins_every_entry_has_a_reason():
    """Pin tanpa alasan tak bisa direview ulang — dan pasti akan direview ulang."""
    for pin in P.VERIFIED_PINS:
        assert pin.reason.strip(), f"pin tanpa alasan: {pin}"


def test_pins_for_league_filters():
    names = {pin.team_name for pin in P.pins_for_league("Salvadoran Primera Division")}
    assert names == {"Alianza FC"}
