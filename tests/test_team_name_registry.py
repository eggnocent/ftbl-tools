"""Guard nama tim di titik INGEST — cegah pecahan baru lahir tiap rollover.

`merge_split_team_names.py` MENYEMBUHKAN pecahan yang sudah ada; modul ini
MENCEGAH yang baru. Anchor-nya `espn_team_id` (stabil melintasi pergantian label
provider), BUKAN kemiripan nama — di jalur ingest, salah tebak berarti menulis
nama klub LAIN ke pertandingan.

Kontrol diskriminatif yang WAJIB ada di sini: `test_similar_names_different_ids_
are_untouched`. Tanpa itu, implementasi yang menormalisasi berdasarkan kemiripan
nama juga lolos hijau — dan itulah cara `Guinea-Bissau` menjadi `Guinea`.
"""
import sys
import os
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match
from backend.services.team_name_registry import build_team_name_anchors, stable_team_name

BASE = datetime(2026, 1, 10, 18, 0)
LG = "Liga Uji"


@pytest.fixture()
def db():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng)()


def _add(db, mid, home, away, day, *, hid=None, aid=None, league=LG):
    db.add(Match(id=mid, sofascore_id=f"m{mid}", home_team=home, away_team=away,
                 home_team_espn_id=hid, away_team_espn_id=aid, league=league,
                 match_date=BASE + timedelta(days=day), status="finished",
                 home_score=1, away_score=1))


# ── Peta anchor ──────────────────────────────────────────────────────────────

def test_anchor_map_is_empty_when_ids_unpopulated(db):
    """Kontrak yang harus jujur: guard ini INERT sampai satu scrape mengisi
    kolom id (0/42.381 terisi per 2026-08-05)."""
    _add(db, 1, "Tim A", "Tim B", 0)
    db.commit()
    assert build_team_name_anchors(db, LG) == {}


def test_anchor_uses_most_recent_name(db):
    """Sesudah sebuah pecahan disembuhkan, laga TERBARU sudah memakai nama hasil
    penyembuhan — jadi anchor ikut sembuh. "Terbanyak" akan tetap menunjuk nama
    lama sampai riwayatnya kalah jumlah."""
    for i in range(5):
        _add(db, i + 1, "CD Tenerife", f"Lawan{i}", i, hid="1001")
    _add(db, 90, "Tenerife", "LawanZ", 100, hid="1001")
    db.commit()
    assert build_team_name_anchors(db, LG)["1001"] == "Tenerife"


def test_anchor_covers_away_side_too(db):
    _add(db, 1, "LawanA", "CD Eldense", 0, aid="2002")
    db.commit()
    assert build_team_name_anchors(db, LG)["2002"] == "CD Eldense"


def test_league_anchor_does_not_leak_across_leagues(db):
    _add(db, 1, "Nama Liga A", "X", 0, hid="3003", league="Liga A")
    _add(db, 2, "Nama Liga B", "Y", 0, hid="3003", league="Liga B")
    db.commit()
    assert build_team_name_anchors(db, "Liga A")["3003"] == "Nama Liga A"
    assert build_team_name_anchors(db, "Liga B")["3003"] == "Nama Liga B"


def test_global_anchor_spans_all_competitions(db):
    """Timnas main di banyak kompetisi — anchor per-kompetisi akan MENAMBAH
    pecahan alih-alih mencegahnya."""
    _add(db, 1, "Bosnia and Herzegovina", "X", 0, hid="4004", league="UEFA Nations League")
    _add(db, 2, "Bosnia-Herzegovina", "Y", 50, hid="4004", league="FIFA Friendlies")
    db.commit()
    assert build_team_name_anchors(db, None)["4004"] == "Bosnia-Herzegovina"


def test_rows_without_date_do_not_win_anchor(db):
    _add(db, 1, "Nama Mapan", "X", 0, hid="5005")
    db.add(Match(id=2, sofascore_id="m2", home_team="Nama Nyasar", away_team="Y",
                 home_team_espn_id="5005", league=LG, match_date=None, status="scheduled"))
    db.commit()
    assert build_team_name_anchors(db, LG)["5005"] == "Nama Mapan"


# ── Penerapan ────────────────────────────────────────────────────────────────

def test_renamed_team_is_mapped_back_to_established_name():
    anchors = {"1001": "CD Tenerife"}
    assert stable_team_name(anchors, "1001", "Tenerife") == "CD Tenerife"


def test_unknown_team_id_keeps_incoming_name():
    """Klub promosi harus tetap bisa masuk — guard tak boleh jadi tembok."""
    assert stable_team_name({"1001": "CD Tenerife"}, "9999", "Klub Baru") == "Klub Baru"


def test_missing_team_id_keeps_incoming_name():
    """Tanpa id, guard TIDAK menebak. Ini yang membedakannya dari resolusi nama."""
    assert stable_team_name({"1001": "CD Tenerife"}, None, "Tenerife") == "Tenerife"
    assert stable_team_name({"1001": "CD Tenerife"}, "", "Tenerife") == "Tenerife"


def test_same_name_is_passthrough():
    assert stable_team_name({"1001": "Tenerife"}, "1001", "Tenerife") == "Tenerife"


def test_real_team_never_inherits_tournament_placeholder_anchor():
    assert stable_team_name({"448": "Semifinal 2 Loser"}, "448", "England") == "England"


def test_similar_names_different_ids_are_untouched():
    """KONTROL DISKRIMINATIF. `Guinea-Bissau` dan `Guinea` adalah negara berbeda
    dengan id berbeda. Tanpa test ini, implementasi berbasis kemiripan nama juga
    lolos hijau — dan menulis nama negara lain ke pertandingan."""
    anchors = {"7001": "Guinea-Bissau", "7002": "Guinea"}
    assert stable_team_name(anchors, "7002", "Guinea") == "Guinea"
    assert stable_team_name(anchors, "7001", "Guinea-Bissau") == "Guinea-Bissau"


# ── Integrasi jalur ingest ───────────────────────────────────────────────────

def _fixture(espn_id, home, away, day, hid, aid, league=LG):
    return {"espn_id": espn_id, "home_team": home, "away_team": away,
            "league": league, "match_date": BASE + timedelta(days=day),
            "status": "scheduled", "home_team_espn_id": hid, "away_team_espn_id": aid}


def test_ingest_writes_new_fixture_under_established_name(db):
    from backend.api.routes import _upsert_espn_match
    _add(db, 1, "CD Tenerife", "Lawan", 0, hid="1001")
    db.commit()
    anchors = build_team_name_anchors(db, LG)
    _upsert_espn_match(db, _fixture("e99", "Tenerife", "Lawan Baru", 30, "1001", None), anchors)
    db.commit()
    row = db.query(Match).filter(Match.sofascore_id == "e99").first()
    assert row.home_team == "CD Tenerife", "pecahan baru tak boleh lahir"


def test_ingest_persists_espn_ids_to_arm_the_guard(db):
    """Guard baru aktif setelah kolom id terisi — jalur ingest wajib mengisinya,
    termasuk pada baris LAMA yang ditemukan lewat `sofascore_id`."""
    from backend.api.routes import _upsert_espn_match
    _add(db, 1, "Tim A", "Tim B", 0)
    db.query(Match).filter(Match.id == 1).update({Match.sofascore_id: "e1"})
    db.commit()
    _upsert_espn_match(db, _fixture("e1", "Tim A", "Tim B", 0, "8001", "8002"), {})
    db.commit()
    row = db.query(Match).filter(Match.sofascore_id == "e1").first()
    assert (row.home_team_espn_id, row.away_team_espn_id) == ("8001", "8002")


def test_ingest_does_not_rewrite_existing_row_names(db):
    """Menyembuhkan pecahan lama adalah tugas `merge_split_team_names.py` yang
    ber-allow-list. Ingest hanya menentukan nama untuk yang DITULISNYA."""
    from backend.api.routes import _upsert_espn_match
    _add(db, 1, "Nama Lama", "Lawan", 0, hid="1001")
    db.query(Match).filter(Match.id == 1).update({Match.sofascore_id: "e1"})
    db.commit()
    _upsert_espn_match(db, _fixture("e1", "Nama Baru", "Lawan", 0, "1001", None), {})
    db.commit()
    assert db.query(Match).filter(Match.sofascore_id == "e1").first().home_team == "Nama Lama"


def test_normalized_name_prevents_duplicate_row(db):
    """Manfaat turunan: pencocokan teams+tanggal KENA pada baris yang ada alih-alih
    melahirkan duplikat saat provider berganti label."""
    from backend.api.routes import _upsert_espn_match
    _add(db, 1, "CD Tenerife", "Lawan", 5, hid="1001")
    db.query(Match).filter(Match.id == 1).update({Match.sofascore_id: None})
    db.commit()
    anchors = build_team_name_anchors(db, LG)
    _upsert_espn_match(db, _fixture("e5", "Tenerife", "Lawan", 5, "1001", None), anchors)
    db.commit()
    assert db.query(Match).count() == 1, "harus meng-update, bukan menyisipkan baris kedua"


# ── Tie-break resolver: di antara kandidat SEMUSIM, pilih yang datanya ada ────

def test_resolver_prefers_row_with_real_xg_within_same_season(db):
    """Satu klub bisa punya DUA baris di musim yang sama (nama provider berbeda,
    mis. `Boyacá Chicó` vs `Boyacá Chicó FC`). Sebelum perbaikan, urutannya hanya
    `season` menurun dan `sorted` itu stabil → pemenangnya ditentukan urutan
    query, bukan kualitas data, sehingga baris tanpa xG bisa menang dan λ jatuh
    ke placeholder."""
    from backend.models.database import TeamStats, TeamCanonical, TeamAliasCanonical
    from backend.services.team_identity_service import resolve_team_stats_row
    db.add(TeamCanonical(id=501, canonical_name="Boyaca Chico"))
    db.add(TeamAliasCanonical(id=1, canonical_team_id=501, alias="Boyacá Chicó FC"))
    db.add(TeamAliasCanonical(id=2, canonical_team_id=501, alias="Boyacá Chicó"))
    # Baris KOSONG disisipkan lebih dulu — persis urutan yang dulu memenangkannya.
    db.add(TeamStats(id=1, team_name="Boyacá Chicó FC", league="Liga BetPlay",
                     season="2026", matches_played=19))
    db.add(TeamStats(id=2, team_name="Boyacá Chicó", league="Liga BetPlay",
                     season="2026", matches_played=19, xg_per_match=0.70))
    db.commit()
    row = resolve_team_stats_row(db, "Boyacá Chicó FC", "Liga BetPlay",
                                 canonical_team_id=501, preferred_season="2026")
    assert row.team_name == "Boyacá Chicó", "baris ber-xG harus menang"


def test_resolver_still_prefers_newer_season_over_richer_old_one(db):
    """KONTROL: xG hanya TIE-BREAK dalam satu musim. Memilih xG berumur dua musim
    di atas data musim lalu menukar satu bias dengan bias yang lebih buruk
    (rotasi skuad, promosi/degradasi)."""
    from backend.models.database import TeamStats, TeamCanonical
    from backend.services.team_identity_service import resolve_team_stats_row
    db.add(TeamCanonical(id=502, canonical_name="Tim Uji"))
    db.add(TeamStats(id=1, team_name="Tim Uji", league="Liga X",
                     season="2024", matches_played=38, xg_per_match=1.4))
    db.add(TeamStats(id=2, team_name="Tim Uji", league="Liga X",
                     season="2026", matches_played=30))
    db.commit()
    row = resolve_team_stats_row(db, "Tim Uji", "Liga X", canonical_team_id=502)
    assert row.season == "2026", "musim terbaru tetap menang atas xG musim lama"
