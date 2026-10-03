"""Forward-only exact-line Asian Handicap evidence and settlement.

The service is deliberately downstream of production selection.  It records
what was selected and what quote was available at that moment; it never
recomputes or changes ``Prediction`` or ``Match.best_bet``.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from backend.core.ah_quote import implied_cover_ceiling, resolve_ah_quote
from backend.core.ah_settlement import settle_ah
from backend.core.best_bet_surface import bb_surface_debug
from backend.core.prediction.ah_ev_calibration import build_exact_ev_diagnostic
from backend.core.prediction.ah_margin_surface import (
    TARGET_MATCHED_EXACT_SELECTOR_ARM,
    select_price_aware_ah,
)
from backend.models.database import AhForwardEvaluation, FotMobMatchLineup, Match, Prediction


BOOKMAKER = "1xBet"
PRODUCTION_SELECTOR_ARM = TARGET_MATCHED_EXACT_SELECTOR_ARM
PRICE_AWARE_SELECTOR_ARM = "price_aware_shadow_v1"
FWB_POLICY_SELECTOR_ARM = "fwb_policy_shadow_v1"
BEST_BET_LINE_POLICY_SELECTOR_ARM = "best_bet_line_policy_shadow_v1"
MODEL_EDGE_CAPTURE_VERSION = "explicit_units_v1"
# Menandai baris yang di-capture SETELAH guard harga di `_profit_units` diperbaiki
# (2026-09-24): baris tanpa `entry_odds` tidak lagi menyumbang kerugian phantom.
# Baris pra-fix tak bisa dibedakan dari baris sah hanya dari nilainya, jadi marker
# ini dipakai tool agregasi untuk memisahkan kohort lama.
PROFIT_UNITS_VERSION = "phantom_fixed_v1"
# The shadow selector's rule is intentionally fixed in code for the duration of
# an experiment.  Changing this threshold would create incomparable rows under
# one selector arm.
PRICE_AWARE_MIN_EDGE = 0.05
CLOSE_OPEN_BEFORE = timedelta(minutes=15)
CLOSE_OPEN_AFTER = timedelta(minutes=5)
_REASONING = re.compile(
    r"side=(Home|Away)\s+line=([+-]?\d+(?:\.\d+)?)\s+"
    r"model=([+-]?\d+(?:\.\d+)?)%.*?edge=([+-]?\d+(?:\.\d+)?)%"
)


def _as_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def _normalise_selection(selected: dict[str, Any] | None) -> dict[str, Any] | None:
    selected = selected or {}
    side = str(selected.get("side") or "")
    line = _as_float(selected.get("line"))
    if side not in {"Home", "Away"} or line is None:
        return None
    return {**selected, "side": side, "line": line}


def _selected_ah(result: dict[str, Any]) -> dict[str, Any] | None:
    return _normalise_selection(result.get("asian_handicap") or {})


def _exact_ah_quote(summary: dict[str, Any] | None, side: str, line: float) -> dict[str, float] | None:
    """Return an executable quote only for the exact selected line."""
    quote = resolve_ah_quote(
        side,
        line,
        (summary or {}).get("spreads"),
        (summary or {}).get("spreads_lines"),
    )
    if not quote["executable"]:
        return None
    odds = float(quote["raw_odds"])
    implied = float(quote["implied_prob"])
    # `implied_home`/`implied_away` dari feed odds adalah angka yang DISUPLAI data,
    # bukan hasil devig atas pasangan odds di baris ini. Kita hanya menolak nilai
    # yang mustahil sebagai devig. Batasnya BUKAN `1/odds`: untuk kontrak dengan
    # refund (integer/quarter) effective cover *fair* boleh melebihi `1/odds`,
    # karena seri/dorong mengembalikan sebagian stake (audit 2026-09-29: odds 3,00
    # pada −0,25 + draw 25% → 35,42% > 1/3). Asumsi `1/odds` yang lama keliru dan
    # membuang 35 baris produksi yang sah. `implied_cover_ceiling` memakai batas
    # refund-aware; nilainya tetap < 1 sehingga nilai mustahil tetap ditolak.
    #
    # Sengaja TIDAK menggantinya dengan devig hitungan sendiri: `model_edge` di
    # baris yang sama dihitung produksi terhadap angka ini, sehingga menggantinya
    # membuat (edge, implied) tak lagi koheren.
    ceiling = implied_cover_ceiling(odds, float(quote["line"]))
    return {
        "odds": odds,
        "devig_implied": implied if implied <= ceiling else None,
        "line": float(quote["line"]),
        "source": str(quote["source"]),
    }


def _model_probability(selected: dict[str, Any]) -> float | None:
    value = _as_float(selected.get("model_probability"))
    if value is None:
        value = _as_float(selected.get("model_pct"))
        if value is not None:
            value /= 100.0
    if value is None:
        match = _REASONING.search(str(selected.get("reasoning") or ""))
        if match:
            value = float(match.group(3)) / 100.0
    return value if value is not None and 0.0 <= value <= 1.0 else None


def _model_edge(selected: dict[str, Any], *, input_unit: str | None = None) -> float | None:
    """Return a fractional edge from an explicitly known source unit.

    Production cards use percentage points; shadow probability edges are
    already fractions. Magnitude cannot distinguish 0.8pp from a 0.8 fraction.
    """
    unit = input_unit or selected.get("edge_unit") or "percentage_points"
    if unit not in {"percentage_points", "fraction"}:
        return None
    value = _as_float(selected.get("edge"))
    if value is not None:
        if unit == "percentage_points":
            return value / 100.0
        return value
    match = _REASONING.search(str(selected.get("reasoning") or ""))
    return float(match.group(4)) / 100.0 if match else None


def _model_edge_metric(raw_metric: str | None) -> str:
    return {
        "effective_cover_pp": "effective_cover_probability_minus_devig",
    }.get(raw_metric or "legacy_unlabelled", raw_metric or "legacy_unlabelled")


def capture_entry_snapshot(
    db: Session,
    *,
    match: Match,
    result: dict[str, Any],
    market_odds: dict[str, Any] | None,
    selection: dict[str, Any] | None = None,
    selector_arm: str | None = None,
    entry_debug: dict[str, Any] | None = None,
    captured_at: datetime | None = None,
) -> AhForwardEvaluation | None:
    """Freeze the selected AH line and exact quote, including missing evidence."""
    selected = _normalise_selection(selection) if selection is not None else _selected_ah(result)
    if selected is None:
        return None
    selector_arm = str(
        selector_arm
        or selected.get("selector_arm")
        or PRODUCTION_SELECTOR_ARM
    )

    now = (captured_at or datetime.utcnow()).replace(tzinfo=None)
    prediction = (
        db.query(Prediction)
        .filter(Prediction.match_id == match.id, Prediction.prediction_type == "asian_handicap")
        .order_by(Prediction.id.desc())
        .first()
    )
    snapshot_at = _as_datetime((market_odds or {}).get("fetched_at")) or now
    kickoff_at = _as_datetime(match.match_date)
    quote = _exact_ah_quote(market_odds, selected["side"], selected["line"])

    if not kickoff_at or snapshot_at >= kickoff_at or now >= kickoff_at:
        status = "EXCLUDED_NOT_PRE_KICKOFF"
    elif quote is None:
        status = (
            "MISSING_ALLOWED_EXACT_QUOTE"
            if selected.get("execution_status") == "MISSING_ALLOWED_EXACT_QUOTE"
            else "MISSING_EXACT_QUOTE"
        )
    else:
        status = "VALID"

    # A forward performance sample is a match-level decision, not a count of
    # prediction refreshes.  Freeze the first executable contract per arm.
    # Missing/post-kickoff diagnostics remain observable, but each status is
    # retained at most once until an executable entry can be frozen.
    existing = (
        db.query(AhForwardEvaluation)
        .filter(
            AhForwardEvaluation.match_id == match.id,
            AhForwardEvaluation.selector_arm == selector_arm,
            AhForwardEvaluation.entry_status == ("VALID" if status == "VALID" else status),
        )
        .order_by(AhForwardEvaluation.id)
        .first()
    )
    if existing is not None:
        return existing

    raw_direction_policy_version = (
        selected.get("direction_policy_version")
        or (result.get("asian_handicap") or {}).get("direction_policy_version")
    )
    direction_policy_version = (
        str(raw_direction_policy_version).strip()
        if raw_direction_policy_version is not None and str(raw_direction_policy_version).strip()
        else None
    )
    edge_input_unit = selected.get("edge_unit")
    if edge_input_unit is None:
        # The production AH card's edge is defined in percentage points. An
        # unlabeled ad-hoc shadow edge has no such contract and stays unknown.
        edge_input_unit = (
            "percentage_points"
            if selection is None or selector_arm in (FWB_POLICY_SELECTOR_ARM, BEST_BET_LINE_POLICY_SELECTOR_ARM)
            else "UNSPECIFIED"
        )
    model_edge = _model_edge(selected, input_unit=edge_input_unit)
    edge_unit = "fraction" if model_edge is not None else None
    edge_metric = _model_edge_metric(selected.get("edge_metric")) if model_edge is not None else None
    target_line = _as_float(selected.get("target_line"))
    if target_line is None:
        target_line = selected["line"]
    debug = {
        "quote_source": quote["source"] if quote else "missing",
        "captured_at": now.isoformat(),
        "selector_arm": selector_arm,
        "edge_metric": selected.get("edge_metric", "legacy_unlabelled"),
        "model_edge_capture_version": MODEL_EDGE_CAPTURE_VERSION,
        "model_edge_input_unit": edge_input_unit,
        "profit_units_version": PROFIT_UNITS_VERSION,
        # Metrik ekonomi eksplisit: EV settlement pada exact quote (unit return per
        # stake), bukan `edge` kartu (poin persen vs referensi tanpa margin).
        "settlement_ev": _as_float(selected.get("settlement_ev")),
        "settlement_ev_unit": selected.get("settlement_ev_unit"),
        "settlement_ev_metric": selected.get("settlement_ev_metric"),
        "selected_line": selected["line"],
        "target_line": target_line,
        "was_snapped": bool(selected.get("was_snapped")),
        "depth_cap": _as_float(selected.get("depth_cap")),
        "snap_status": selected.get("snap_status"),
        "snap_policy_rejections": dict(selected.get("snap_policy_rejections") or {}),
        "snap_fallback_used": bool(selected.get("snap_fallback_used")),
        "home_perspective_line": (selected["line"] if selected["side"] == "Home" else -selected["line"]),
        "best_bet_selected": bool(
            ((result.get("best_bet") or {}).get("market")) == "asian_handicap"
        ),
        "best_bet_hard_eligible": selected.get("best_bet_hard_eligible"),
        "best_bet_hard_exclusion_reasons": list(
            selected.get("best_bet_hard_exclusion_reasons") or []
        ),
        "decision_role": selected.get("decision_role", "PRODUCTION"),
        "decision_status": selected.get("decision_status", "BET"),
        # Permukaan BB dari kanal gate. Di sini `best_bet_hard_eligible` di atas
        # sudah terekam (telemetri AH) — `bb_excluded` melengkapinya dengan sumber
        # yang sama yang dipakai seluruh market lain, sehingga pembaca tak perlu
        # tahu perbedaan konvensi antar-market.
        **bb_surface_debug(result, "asian_handicap"),
        # Formasi sisi yang dipilih — fitur untuk hipotesis non-4-bek, direkam
        # bukan dipasang (lihat `_pick_side_formation`).
        **_pick_side_formation(db, match.id, selected.get("side")),
    }
    if entry_debug:
        debug.update(entry_debug)
    if status == "VALID" and selector_arm == PRODUCTION_SELECTOR_ARM:
        debug["exact_ev_calibration"] = build_exact_ev_diagnostic(
            result=result,
            market_odds=market_odds,
            side=selected["side"],
            line=selected["line"],
            entry_odds=quote["odds"],
        )

    row = AhForwardEvaluation(
        prediction_id=prediction.id if prediction else None,
        match_id=match.id,
        bookmaker=BOOKMAKER,
        selector_arm=selector_arm,
        direction_policy_version=direction_policy_version,
        side=selected["side"],
        line=selected["line"],
        home_perspective_line=(selected["line"] if selected["side"] == "Home" else -selected["line"]),
        model_probability=_model_probability(selected),
        model_edge=model_edge,
        model_edge_unit=edge_unit,
        model_edge_metric=edge_metric,
        confidence=_as_float(selected.get("confidence")),
        is_gated=bool(selected.get("gated")),
        entry_odds=quote["odds"] if quote and status == "VALID" else None,
        entry_devig_implied_prob=quote["devig_implied"] if quote and status == "VALID" else None,
        entry_snapshot_at=snapshot_at,
        entry_status=status,
        entry_debug_json=debug,
    )
    db.add(row)
    db.commit()
    return row


def capture_target_matched_shadow_snapshot(
    db: Session,
    *,
    match: Match,
    result: dict[str, Any],
    market_odds: dict[str, Any] | None,
    captured_at: datetime | None = None,
) -> AhForwardEvaluation | None:
    """Freeze the nearest executable exact-line alternative for later cutover.

    The production target remains the input; this helper never changes the
    result, Prediction, or Match.best_bet.  If no exact alternative exists, it
    deliberately records the target as missing evidence so coverage loss is
    measurable rather than silently dropped.
    """
    target = _selected_ah(result)
    if target is None:
        return None
    margin_distribution = ((result.get("poisson_probs") or {}).get("margin_distribution") or {})
    if margin_distribution:
        from backend.core.prediction.ah_shadow_selector import select_target_matched_shadow_ah

        selector = select_target_matched_shadow_ah(
            {
                "engine": "production_ensemble_margin_distribution",
                "margin_distribution": margin_distribution,
            },
            market_odds,
            target=target,
        )
        candidate = selector.get("best_candidate")
    else:
        selector = {"selector": "ah_target_matched_exact_selector_v1", "reason": "MARGIN_DISTRIBUTION_MISSING"}
        candidate = None

    selection = target
    if candidate is not None:
        selection = {
            "side": candidate["side"],
            "line": candidate["line"],
            "model_probability": candidate["model_probability"],
            "edge": candidate["edge"],
            "edge_unit": "fraction",
            "edge_metric": "normalized_ev_per_odds",
            "confidence": target.get("confidence"),
            "gated": False,
        }
    return capture_entry_snapshot(
        db,
        match=match,
        result=result,
        market_odds=market_odds,
        selection=selection,
        selector_arm="exact_shadow",
        entry_debug={
            "shadow_selector": selector.get("selector"),
            "shadow_target": {"side": target["side"], "line": target["line"]},
            "shadow_candidate_found": candidate is not None,
            "decision_role": "LEGACY_TARGET_MATCHED_COUNTERFACTUAL",
        },
        captured_at=captured_at,
    )


def capture_price_aware_shadow_snapshot(
    db: Session,
    *,
    match: Match,
    result: dict[str, Any],
    market_odds: dict[str, Any] | None,
    captured_at: datetime | None = None,
) -> AhForwardEvaluation | None:
    """Freeze the EV-ranked exact-line alternative without changing production.

    The production ensemble margin distribution is deliberately reused here.
    This isolates the selection-policy question (target depth vs price-aware)
    from any simultaneous model change.
    """
    target = _selected_ah(result)
    margin_distribution = ((result.get("poisson_probs") or {}).get("margin_distribution") or {})
    if target is None or not margin_distribution:
        return None

    selector = select_price_aware_ah(
        margin_distribution,
        market_odds,
        min_edge=PRICE_AWARE_MIN_EDGE,
    )
    candidate = selector.get("best_candidate")
    # A no-bet is still a decision.  Freeze the best observed contract (or the
    # production target when no quote exists) as a diagnostic-only row, then
    # exclude it from ROI/CLV comparison.  Without this marker, price-aware
    # coverage would be inflated by silently dropping every rejected fixture.
    observed = candidate
    if observed is None:
        def _observed_profit(item: dict[str, Any]) -> float:
            value = _as_float(item.get("conservative_expected_profit"))
            return value if value is not None else float("-inf")

        observed = max(
            selector.get("candidates") or [],
            key=_observed_profit,
            default=None,
        )
    selected = observed or target
    decision_status = "BET" if candidate is not None else "NO_BET"
    production_depth_cap = _as_float(target.get("depth_cap"))
    selected_line = _as_float(selected.get("line"))
    outside_production_depth_cap = bool(
        production_depth_cap is not None
        and selected_line is not None
        and abs(selected_line) > production_depth_cap + 1e-9
    )
    selection = {
        "side": selected["side"],
        "line": selected["line"],
        "target_line": selected["line"],
        "model_probability": selected.get("model_probability", target.get("model_probability")),
        # Store the directly comparable effective-cover probability edge.  EV
        # remains in debug because it has different units from production edge.
        "edge": selected.get("probability_edge", target.get("edge")),
        "edge_unit": "fraction" if observed is not None else "percentage_points",
        "edge_metric": (
            "effective_cover_probability_minus_devig" if observed is not None
            else target.get("edge_metric", "effective_cover_pp")
        ),
        "confidence": target.get("confidence"),
        "gated": decision_status == "NO_BET",
        "decision_role": "PRICE_AWARE_COUNTERFACTUAL",
        "decision_status": decision_status,
    }
    return capture_entry_snapshot(
        db,
        match=match,
        result=result,
        market_odds=market_odds,
        selection=selection,
        selector_arm=PRICE_AWARE_SELECTOR_ARM,
        entry_debug={
            "price_aware_selector": selector.get("selector"),
            "price_aware_decision": decision_status,
            "price_aware_min_edge": PRICE_AWARE_MIN_EDGE,
            "price_aware_expected_profit": selected.get("expected_profit"),
            "price_aware_conservative_expected_profit": selected.get("conservative_expected_profit"),
            "price_aware_normalized_ev": selected.get("edge"),
            "price_aware_probability_edge": selected.get("probability_edge"),
            "price_aware_target": {"side": target["side"], "line": target["line"]},
            "price_aware_candidate_count": len(selector.get("candidates") or []),
            "production_depth_cap": production_depth_cap,
            "price_aware_outside_production_depth_cap": outside_production_depth_cap,
            "price_aware_ineligible_reasons": selector.get("ineligible_reasons") or {},
        },
        captured_at=captured_at,
    )


def capture_fwb_policy_shadow_snapshot(
    db: Session,
    *,
    match: Match,
    result: dict[str, Any],
    market_odds: dict[str, Any] | None,
    captured_at: datetime | None = None,
) -> AhForwardEvaluation | None:
    """Freeze the former FwB flip/skip counterfactual, if one was triggered."""
    ah = _selected_ah(result)
    counterfactual = (ah or {}).get("fwb_policy_shadow")
    if not isinstance(counterfactual, dict):
        return None
    selection = _normalise_selection(counterfactual)
    if selection is None:
        return None
    selection = {
        **selection,
        "edge_metric": "effective_cover_pp",
        "edge_unit": "percentage_points",
        "decision_role": "FWB_COUNTERFACTUAL",
    }
    return capture_entry_snapshot(
        db,
        match=match,
        result=result,
        market_odds=market_odds,
        selection=selection,
        selector_arm=FWB_POLICY_SELECTOR_ARM,
        entry_debug={
            "fwb_action": counterfactual.get("fwb_action"),
            "fwb_reason": counterfactual.get("fwb_reason"),
            "fwb_bucket": counterfactual.get("fwb_bucket"),
            "fwb_base_selection": counterfactual.get("fwb_base_selection"),
        },
        captured_at=captured_at,
    )


def capture_best_bet_line_policy_shadow_snapshot(
    db: Session,
    *,
    match: Match,
    result: dict[str, Any],
    market_odds: dict[str, Any] | None,
    captured_at: datetime | None = None,
) -> AhForwardEvaluation | None:
    """Freeze a line-policy-only Best Bet exclusion as a counterfactual."""
    ah = _selected_ah(result)
    if ah is None or not ah.get("best_bet_line_policy_shadow_eligible"):
        return None
    selection = {
        **ah,
        "decision_role": "BEST_BET_LINE_POLICY_COUNTERFACTUAL",
        "gated": False,
    }
    return capture_entry_snapshot(
        db,
        match=match,
        result=result,
        market_odds=market_odds,
        selection=selection,
        selector_arm=BEST_BET_LINE_POLICY_SELECTOR_ARM,
        entry_debug={
            "counterfactual_reason": "BEST_BET_LINE_POLICY_ONLY",
            "best_bet_line_policy_reasons": list(
                ah.get("best_bet_hard_exclusion_reasons") or []
            ),
        },
        captured_at=captured_at,
    )


def capture_closing_snapshot(
    db: Session,
    *,
    match: Match,
    closing_odds: dict[str, Any] | None,
    captured_at: datetime | None = None,
) -> dict[str, int]:
    """Attach exact-line close quotes to pending valid AH evidence rows."""
    now = (captured_at or datetime.utcnow()).replace(tzinfo=None)
    rows = db.query(AhForwardEvaluation).filter(
        AhForwardEvaluation.match_id == match.id,
        AhForwardEvaluation.entry_status == "VALID",
        AhForwardEvaluation.closing_status == "PENDING",
    ).all()
    kickoff_at = _as_datetime(match.match_date)
    stats = {"updated": 0, "valid": 0, "missing_exact_quote": 0, "outside_window": 0}
    for row in rows:
        quote = _exact_ah_quote(closing_odds, row.side, float(row.line))
        snapshot_at = _as_datetime((closing_odds or {}).get("fetched_at")) or now
        row.closing_snapshot_at = snapshot_at
        row.closing_debug_json = {
            "quote_source": quote["source"] if quote else "missing",
            "captured_at": now.isoformat(),
        }
        if quote is None:
            row.closing_status = "MISSING_EXACT_QUOTE"
            stats["missing_exact_quote"] += 1
        elif not kickoff_at or not (kickoff_at - CLOSE_OPEN_BEFORE <= snapshot_at <= kickoff_at + CLOSE_OPEN_AFTER):
            row.closing_odds = quote["odds"]
            row.closing_devig_implied_prob = quote["devig_implied"]
            row.closing_status = "EXCLUDED_OUTSIDE_CLOSE_WINDOW"
            stats["outside_window"] += 1
        else:
            row.closing_odds = quote["odds"]
            row.closing_devig_implied_prob = quote["devig_implied"]
            row.closing_status = "VALID"
            # `or 0.0` dulu membuat entry yang tidak terbit (None) menghasilkan CLV =
            # closing − 0, yaitu angka besar yang tampak berarti. CLV hanya bermakna
            # bila KEDUA sisi ada.
            if row.entry_devig_implied_prob is not None:
                row.clv = round(row.closing_devig_implied_prob - row.entry_devig_implied_prob, 4)
            stats["valid"] += 1
        stats["updated"] += 1
    if rows:
        db.commit()
    return stats


def _defensive_line(formation: str | None) -> int | None:
    """Jumlah bek dari string formasi ("4-2-3-1" → 4). None bila tak terbaca."""
    if not formation:
        return None
    try:
        return int(str(formation).split("-")[0])
    except (ValueError, IndexError):
        return None


def _pick_side_formation(db: Session, match_id: int, side: str | None) -> dict[str, Any]:
    """Formasi sisi yang dipilih + garis bek lawannya, dari `fotmob_match_lineups`.

    Direkam sebagai FITUR, bukan gate. Hipotesisnya: sisi yang field bukan 4 bek
    tampil di bawah harganya. Terukur 2026-09-24 pada korpus luas (residual −3,5pp;
    −7,0pp di pita implied < 0,35) DAN pada arm AH sendiri (ROI 4-bek −12,1% vs
    non-4 −35,7%, n=75, keduanya signifikan). Perlakukan sebagai kandidat yang
    BELUM teruji: itu potongan post-hoc dari 75 observasi, dan di uji cermin luas
    efek ini tidak berubah menjadi ROI positif. Karena itu ia direkam supaya bisa
    diuji forward, bukan dipasang sekarang.

    Batas yang wajib dibaca bersama angkanya: pada 97% match formasinya sudah
    di-scrape SEBELUM capture kita (median 12,3 vs 12,8 jam sebelum kickoff), jadi
    ini BUKAN bukti "informasi telat" — pasar punya akses yang sama, dan mekanisme
    di balik efeknya masih belum dijelaskan.

    Ketiadaan data dikembalikan sebagai None, bukan False/"4": baris tanpa lineup
    bukan bukti pemain ber-4-bek.
    """
    out: dict[str, Any] = {
        "pick_side_formation": None,
        "pick_side_defensive_line": None,
        "opponent_defensive_line": None,
    }
    rows = db.query(FotMobMatchLineup).filter(
        FotMobMatchLineup.match_id == str(match_id)
    ).all()
    ours = str(side or "").strip().lower()
    for r in rows:
        line = _defensive_line(r.formation)
        if str(r.side or "").strip().lower() == ours:
            out["pick_side_formation"] = r.formation
            out["pick_side_defensive_line"] = line
        else:
            out["opponent_defensive_line"] = line
    return out


def _profit_units(entry_odds: float | None, outcome: str) -> float | None:
    if outcome == "push":
        return 0.0
    # Guard harga HARUS mendahului cabang kalah. Sebelumnya `half_loss`/`loss`
    # mengembalikan −0,5/−1,0 walau tak ada harga eksekutabel, sementara `win`
    # (di bawah) mengembalikan None — jadi baris tanpa kuotasi menyumbang
    # KERUGIAN PHANTOM sambil kemenangannya dibuang, dan tiap ROI dari tabel ini
    # bias ke bawah. Terukur 2026-09-24: 49 baris arm produksi AH tanpa
    # `entry_odds` (MISSING_EXACT_QUOTE 15, MISSING_ALLOWED_EXACT_QUOTE 21,
    # EXCLUDED_NOT_PRE_KICKOFF 13) membawa ≈−43 unit kerugian palsu, menarik ROI
    # arm dari −16,3% (dengan kuotasi) ke −26,4% (seluruh baris). Tanpa harga,
    # tak ada taruhan: jangan catat menang MAUPUN kalah.
    if entry_odds is None or entry_odds <= 1.0:
        return None
    if outcome == "half_loss":
        return -0.5
    if outcome == "loss":
        return -1.0
    if outcome == "win":
        return entry_odds - 1.0
    if outcome == "half_win":
        return 0.5 * (entry_odds - 1.0)
    return None


def settle_finished_evaluations(db: Session, *, limit: int | None = None) -> dict[str, int]:
    """Settle finished AH evidence rows from final scores only."""
    query = db.query(AhForwardEvaluation, Match).join(
        Match, Match.id == AhForwardEvaluation.match_id
    ).filter(
        AhForwardEvaluation.settlement_status == "PENDING",
        Match.status == "finished",
        Match.home_score.isnot(None),
        Match.away_score.isnot(None),
    ).order_by(AhForwardEvaluation.id)
    if limit:
        query = query.limit(limit)
    settled = 0
    for row, match in query.all():
        outcome = settle_ah(row.side, row.line, int(match.home_score), int(match.away_score))
        if outcome is None:
            row.settlement_status = "VOID"
            continue
        row.actual_home_score = int(match.home_score)
        row.actual_away_score = int(match.away_score)
        row.settlement_result = outcome.outcome
        # Price-aware NO_BET diagnostics may have an executable observed quote,
        # but they were not a counterfactual stake and must never enter ROI.
        decision_status = (row.entry_debug_json or {}).get("decision_status", "BET")
        row.profit_units = (
            _profit_units(row.entry_odds, outcome.outcome)
            if decision_status == "BET"
            else None
        )
        row.settlement_status = "SETTLED"
        row.settled_at = datetime.utcnow()
        settled += 1
    if settled:
        db.commit()
    return {"settled": settled}
