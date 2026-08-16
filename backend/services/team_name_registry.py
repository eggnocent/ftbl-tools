"""Jaga nama tim di `matches` tetap STABIL saat provider mengganti nama tampilan.

MASALAH YANG DICEGAH
--------------------
`form_calculator` dan `dc_ratings` mengunci pada `Match.home_team`/`away_team`
MENTAH. Ketika ESPN mengganti label sebuah klub di tengah jalan (`Liverpool FC`
→ `Liverpool`, `CD Tenerife` → `Tenerife`), riwayat klub itu terbelah dua: form
L5 dihitung dari sisa yang sedikit dan MLE Dixon-Coles membangun DUA node untuk
satu tim. Terukur 2026-08-05: 107 pasangan di 33 liga, semuanya nol tumpang
tindih tanggal — pola khas pergantian label, bukan dua klub.

`backend/tools/merge_split_team_names.py` MENYEMBUHKAN pecahan yang sudah ada.
Modul ini MENCEGAH yang baru lahir — tanpanya pekerjaan itu berulang tiap
rollover.

KENAPA ANCHOR-NYA PROVIDER TEAM ID DAN BUKAN KEMIRIPAN NAMA
-----------------------------------------------------------
Karena persis nama-lah yang berubah. `espn_team_id` stabil melintasi pergantian
label, jadi pencocokannya EKSAK. Resolusi berbasis nama (fuzzy/alias) sempat
dipertimbangkan dan DITOLAK: detektor nama terbukti menyatukan entitas yang
berbeda (`Guinea-Bissau` vs `Guinea`, `Congo DR` vs `Congo` = negara berbeda),
dan di jalur INGEST kesalahan seperti itu menulis nama klub lain ke pertandingan
— gagal-senyap yang jauh lebih mahal daripada sekadar melewatkan normalisasi.

Konsekuensi yang harus disadari: guard ini baru AKTIF setelah satu kali scrape
mengisi `home_team_espn_id`/`away_team_espn_id` (kolom itu 0/42.381 terisi per
2026-08-05 — dideklarasikan tapi tak pernah ditulis oleh `_save_espn_fixtures`).
Sebelum kolom terisi, `build_team_name_anchors` mengembalikan peta kosong dan
setiap nama dibiarkan apa adanya.
"""
from __future__ import annotations

import logging
import re

from sqlalchemy.orm import Session

from backend.models.database import Match

logger = logging.getLogger(__name__)

_PLACEHOLDER_TEAM_RE = re.compile(
    r"^(?:group\s+.+|quarterfinal\s+\d+\s+(?:winner|loser)|"
    r"semifinal\s+\d+\s+(?:winner|loser)|final\s+(?:winner|loser)|"
    r"tbd|to be determined)$",
    re.IGNORECASE,
)


def build_team_name_anchors(db: Session, league: str | None = None) -> dict[str, str]:
    """Peta `espn_team_id` → nama yang dipakai pertandingan TERBARU klub itu.

    `league=None` = lingkup global; dipakai untuk timnas, yang main di banyak
    kompetisi sekaligus (Bosnia ada di Nations League, WC Qualifiers, dan
    Friendlies) sehingga anchor per-liga justru akan MENAMBAH pecahan.

    Dipakai "terbaru", bukan "terbanyak": sesudah sebuah pecahan disembuhkan
    `merge_split_team_names.py`, laga terbaru sudah memakai nama hasil
    penyembuhan — jadi anchor ikut sembuh dengan sendirinya, sementara
    "terbanyak" akan tetap menunjuk nama lama sampai riwayatnya kalah jumlah.
    """
    anchors: dict[str, tuple[object, str]] = {}

    for id_col, name_col in ((Match.home_team_espn_id, Match.home_team),
                             (Match.away_team_espn_id, Match.away_team)):
        q = db.query(id_col, name_col, Match.match_date).filter(id_col.isnot(None))
        if league is not None:
            q = q.filter(Match.league == league)
        for team_id, name, when in q.all():
            if not team_id or not name:
                continue
            key = str(team_id)
            prev = anchors.get(key)
            # `when` bisa None (baris lama tanpa tanggal) — anggap paling tua.
            if prev is None or (when is not None and (prev[0] is None or when > prev[0])):
                anchors[key] = (when, name)

    return {k: v[1] for k, v in anchors.items()}


def stable_team_name(anchors: dict[str, str], team_id, incoming: str,
                     *, context: str = "") -> str:
    """Kembalikan nama yang sudah mapan untuk klub ini; `incoming` bila tak dikenal.

    Tidak pernah menebak: tanpa `team_id`, atau tanpa anchor untuk id itu, nama
    yang masuk dipakai apa adanya (klub baru promosi memang harus bisa masuk).
    """
    if not team_id or not incoming:
        return incoming
    anchor = anchors.get(str(team_id))
    if not anchor or anchor == incoming:
        return incoming
    # A tournament placeholder must never become the stable name of a real
    # team when a provider later resolves the fixture (e.g. England replacing
    # "Semifinal 2 Loser" in World Cup data).
    if _PLACEHOLDER_TEAM_RE.match(anchor.strip()) and not _PLACEHOLDER_TEAM_RE.match(incoming.strip()):
        logger.warning(
            "[NameGuard] %s: placeholder anchor '%s' ignored for real incoming '%s' id=%s",
            context or "ingest", anchor, incoming, team_id,
        )
        return incoming
    logger.info(
        "[NameGuard] %s: provider mengirim '%s' untuk id=%s → dipakai nama mapan '%s' "
        "(cegah riwayat klub terbelah)", context or "ingest", incoming, team_id, anchor)
    return anchor
