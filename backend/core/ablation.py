"""Ablation toggle — matikan koreksi λ individual untuk leave-one-out study.

Satu sumber kebenaran: env `ABLATE` = daftar nama komponen dipisah koma yang
DINONAKTIFKAN. Kosong/unset → semua aktif → perilaku produksi IDENTIK (guard
`if not disabled(name)` selalu False saat ABLATE kosong).

Dibaca FRESH tiap call (tanpa cache module-level) → runner ablation bisa ganti
config antar-batch dengan set os.environ["ABLATE"] tanpa restart proses. Karena
proses ablation TERPISAH dari uvicorn produksi, mutasi env aman (tak ada predict
produksi concurrent di proses ini — beda dgn audit #2 yg soal env global di
server produksi). JANGAN set ABLATE di server produksi.

Nama komponen kanonik (lihat instrumentasi di prediction_service / llm_service):
    adj_lambda     opponent-adjusted λ (Dixon-Coles style)         [PIT-testable]
    ha_cal         league venue→overall blend (HA-Cal)             [PIT-testable]
    league_eff     league-wide xG efficiency scaling               [PIT-testable]
    l5_momentum    L5 attacking momentum blend                     [PIT-testable]
    rest_adj       rest-days λ adjustment (Lago-Peñas)             [PIT-testable]
    off_eff        finishing efficiency (Malikov&Kim)              [forward only*]
    dvi            defensive-vulnerability → λ_opponent            [forward only*]
    ibq            in-box-quality → λ_self                         [forward only*]
    cup_blend      cup venue blend (Cup-C)                         [cup corpus]
    cup_dampen     UEFA/domestic cup λ dampen (Cup-B)              [cup corpus]
    nt_shrink      NT λ shrinkage                                  [NT corpus]
    nt_anchor      NT x-confed market-λ anchor                     [NT corpus]
    nt_amplify     NT dominant-amplify                             [NT corpus]

* forward only = input-nya fitur agregat-musim (sc_*, xG-Understat) yang di-NULL
  di korpus PIT → komponen ini INERT di PIT, hanya bisa divalidasi forward
  (snapshot pre-KO leak-free). Lihat ablation plan Track 2.
"""
import os


def _disabled_set() -> set[str]:
    raw = os.getenv("ABLATE", "")
    return {x.strip() for x in raw.split(",") if x.strip()}


def disabled(name: str) -> bool:
    """True bila komponen `name` dimatikan via env ABLATE."""
    return name in _disabled_set()
