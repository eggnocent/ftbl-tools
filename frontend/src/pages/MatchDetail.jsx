import { useParams, Link } from "react-router-dom"
import { useState, useEffect, useRef, useCallback } from "react"
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query"

function OddsRow({ label, home, draw, away, impliedHome, impliedDraw, impliedAway }) {
  return (
    <div className="flex items-center py-1.5 border-b border-gray-800 last:border-0 text-sm">
      <span className="w-1/4 text-gray-400 text-xs">{label}</span>
      <span className="w-1/4 text-center font-medium text-white">{home ?? "—"}</span>
      <span className="w-1/4 text-center font-medium text-white">{draw ?? "—"}</span>
      <span className="w-1/4 text-center font-medium text-white">{away ?? "—"}</span>
    </div>
  )
}

function ImpliedRow({ home, draw, away }) {
  return (
    <div className="flex items-center py-1 text-xs text-gray-500">
      <span className="w-1/4">Implied %</span>
      <span className="w-1/4 text-center">{home != null ? `${(home*100).toFixed(1)}%` : "—"}</span>
      <span className="w-1/4 text-center">{draw != null ? `${(draw*100).toFixed(1)}%` : "—"}</span>
      <span className="w-1/4 text-center">{away != null ? `${(away*100).toFixed(1)}%` : "—"}</span>
    </div>
  )
}
import { getMatchDetail, predictMatch, getPredictStatus, getStats, getStandings, getMatchOdds, scrapeMatchOdds, getLineup, scrapeLineup, getForebetData, scrapeForebetData, predictMatchBacktest, getPlayerStats, scrapePlayerStats, getWhoScoredUrl, saveWhoScoredUrl } from "../api/client"
import ConfidenceBar from "../components/ConfidenceBar"

const PRED_TYPES = [
  { key: "1x2", label: "1X2 (Hasil Akhir)" },
  { key: "asian_handicap", label: "Asian Handicap" },
  { key: "over_under", label: "Over / Under" },
  { key: "btts", label: "BTTS (Both Teams To Score)" },
  { key: "eu_handicap", label: "European Handicap" },
]

function StatRow({ label, home, away }) {
  return (
    <div className="flex items-center py-1.5 border-b border-gray-800 last:border-0">
      <span className="w-1/3 text-sm font-medium text-white text-right pr-3">{home ?? "—"}</span>
      <span className="w-1/3 text-xs text-gray-400 text-center">{label}</span>
      <span className="w-1/3 text-sm font-medium text-white text-left pl-3">{away ?? "—"}</span>
    </div>
  )
}

function StreamLogBox({ log }) {
  const bottomRef = useRef(null)
  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" })
  }, [log])
  return (
    <div className="mt-3 rounded-lg border border-gray-700 bg-gray-950 p-3 max-h-52 overflow-y-auto">
      <p className="text-[10px] text-gray-500 mb-1 uppercase tracking-wider">Live Ollama Output</p>
      <pre className="font-mono text-xs text-green-400 whitespace-pre-wrap break-words leading-relaxed">{log}</pre>
      <div ref={bottomRef} />
    </div>
  )
}

const POSITION_LABELS = { G: "GK", D: "CB/FB", M: "MF", F: "FW" }

function PlayerStatsModal({ player, allPlayerStats, onClose }) {
  const [tab, setTab] = useState("summary")
  const [venue, setVenue] = useState("overall")
  if (!player) return null

  const stats = allPlayerStats?.find(
    (p) => p.player_id === player.player_id || p.player_name === player.name
  )

  const TABS = ["summary", "defensive", "offensive", "passing", "xg"]
  const TAB_LABELS = { summary: "Summary", defensive: "Def", offensive: "Off", passing: "Pass", xg: "xG" }

  // Ambil stats berdasarkan venue: overall = flat fields, home/away = dari JSON
  const getVenueStats = (tabKey) => {
    if (!stats) return {}
    if (venue === "overall") return stats
    const src = venue === "home" ? (stats.home_stats ?? {}) : (stats.away_stats ?? {})
    return src[tabKey] ?? {}
  }
  const vs = getVenueStats(tab)

  const fmt = (v) => v == null ? null : typeof v === "number" ? (v % 1 === 0 ? v : v.toFixed(2)) : v
  const Row = ({ label, field, unit = "" }) => {
    const val = vs[field]
    return val != null ? (
      <div className="flex items-center justify-between py-1.5 border-b border-gray-800 last:border-0">
        <span className="text-xs text-gray-400">{label}</span>
        <span className="text-sm font-medium text-white">{fmt(val)}{unit}</span>
      </div>
    ) : null
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/70" onClick={onClose}>
      <div className="bg-gray-900 border border-gray-700 rounded-xl w-full max-w-sm shadow-2xl" onClick={(e) => e.stopPropagation()}>
        {/* Header */}
        <div className="flex items-center justify-between px-4 py-3 border-b border-gray-800">
          <div>
            <p className="font-bold text-white">{player.name}</p>
            <p className="text-xs text-gray-400">
              {player.position && <span className="mr-2 text-gray-500">{POSITION_LABELS[player.position] ?? player.position}</span>}
              {stats?.team_name && <span className="text-blue-400">{stats.team_name}</span>}
              {stats?.source && <span className="ml-2 text-gray-600 text-xs">via {stats.source}</span>}
            </p>
          </div>
          <button onClick={onClose} className="text-gray-500 hover:text-white text-xl leading-none px-2">×</button>
        </div>

        {!stats ? (
          <div className="p-6 text-center text-gray-500 text-sm">
            Stats belum tersedia.<br/>
            <span className="text-xs text-gray-600">Scrape Player Stats untuk mengambil data.</span>
          </div>
        ) : (
          <>
            {/* Tab bar */}
            <div className="flex border-b border-gray-800">
              {TABS.map((t) => (
                <button key={t} onClick={() => setTab(t)}
                  className={`flex-1 py-2 text-xs font-medium transition-colors ${tab === t ? "text-blue-400 border-b-2 border-blue-400" : "text-gray-500 hover:text-gray-300"}`}>
                  {TAB_LABELS[t]}
                </button>
              ))}
            </div>

            {/* Venue toggle */}
            <div className="flex justify-center gap-1 px-4 py-2 border-b border-gray-800">
              {["overall", "home", "away"].map((v) => (
                <button key={v} onClick={() => setVenue(v)}
                  className={`px-3 py-0.5 rounded text-xs font-medium transition-colors ${venue === v ? "bg-blue-600 text-white" : "text-gray-500 hover:text-gray-300"}`}>
                  {v.charAt(0).toUpperCase() + v.slice(1)}
                </button>
              ))}
            </div>

            {/* Content */}
            <div className="px-4 py-3 max-h-72 overflow-y-auto">
              {tab === "summary" && (
                <>
                  <Row label="Penampilan" field="appearances" />
                  <Row label="Menit" field="minutes" />
                  <Row label="Gol" field="goals" />
                  <Row label="Assist" field="assists" />
                  <Row label="Rating" field="avg_rating" />
                  <Row label="Tembakan/match" field="shots_pg" />
                  <Row label="Akurasi umpan" field="pass_accuracy" unit="%" />
                  <Row label="Duel udara/match" field="aerial_won_pg" />
                  <Row label="MoTM" field="motm" />
                  <Row label="Kartu kuning" field="yellow_cards" />
                  <Row label="Kartu merah" field="red_cards" />
                  <Row label="xG total" field="xg_total" />
                  <Row label="xG/match" field="xg_pg" />
                </>
              )}
              {tab === "defensive" && (
                <>
                  <Row label="Rating" field="def_rating" />
                  <Row label="Tekel/match" field="tackles_pg" />
                  <Row label="Intersep/match" field="interceptions_pg" />
                  <Row label="Blok/match" field="blocks_pg" />
                  <Row label="Sapuan/match" field="clearances_pg" />
                  <Row label="Pelanggaran/match" field="fouls_pg" />
                </>
              )}
              {tab === "offensive" && (
                <>
                  <Row label="Rating" field="off_rating" />
                  <Row label="Gol" field="goals" />
                  <Row label="Assist" field="assists" />
                  <Row label="Tembakan/match" field="shots_pg" />
                  <Row label="Key pass/match" field="key_passes_pg" />
                  <Row label="Dribel/match" field="dribbles_pg" />
                  <Row label="Dilanggar/match" field="fouled_pg" />
                  <Row label="Offside/match" field="offsides_pg" />
                  <Row label="Direbut/match" field="dispossessed_pg" />
                  <Row label="Turnover/match" field="turnovers_pg" />
                </>
              )}
              {tab === "passing" && (
                <>
                  <Row label="Rating" field="pass_rating" />
                  <Row label="Umpan/match" field="passes_pg" />
                  <Row label="Akurasi umpan" field="pass_accuracy" unit="%" />
                  <Row label="Key pass/match" field="key_passes_pg" />
                  <Row label="Umpan panjang/match" field="long_balls_pg" />
                  <Row label="Akurasi crossing" field="cross_accuracy" unit="%" />
                  <Row label="Through ball/match" field="through_balls_pg" />
                </>
              )}
              {tab === "xg" && (
                <>
                  <Row label="Rating" field="xg_rating" />
                  <Row label="Penampilan" field="appearances" />
                  <Row label="Menit" field="minutes" />
                  <Row label="xG total" field="xg_total" />
                  <Row label="xG/90" field="xg_pg" />
                  <Row label="Gol" field="goals" />
                  <Row label="xG Diff (Gol−xG)" field="xg_diff" />
                  <Row label="Total tembakan" field="shots_total" />
                  <Row label="xG/tembakan" field="xg_per_shot" />
                </>
              )}
            </div>
          </>
        )}
      </div>
    </div>
  )
}

function LineupCard({ homeTeam, awayTeam, lineup, onPlayerClick }) {
  if (!lineup?.sofascore_event_id) return null
  const homeXI = lineup.home_starting ?? []
  const awayXI = lineup.away_starting ?? []
  const homeMiss = lineup.home_missing ?? []
  const awayMiss = lineup.away_missing ?? []

  const byPos = (players) => {
    const order = ["G", "D", "M", "F"]
    return [...players].sort((a, b) => order.indexOf(a.position) - order.indexOf(b.position))
  }

  const MissingBadge = ({ p }) => {
    const isDoubt = p.type === "doubtful"
    const isInj   = p.type?.toLowerCase().includes("inj") || p.type === "missing"
    const hasStats = p.goals != null || p.assists != null || p.rating != null
    return (
      <div
        className={`inline-flex flex-col px-2 py-1 rounded border text-xs cursor-pointer hover:opacity-80 transition-opacity ${
          isDoubt
            ? "bg-yellow-900/30 border-yellow-800/50 text-yellow-300"
            : "bg-red-900/30 border-red-800/50 text-red-300"
        }`}
        onClick={() => onPlayerClick?.(p)}
      >
        <span className="font-medium leading-tight">
          {p.name}
          <span className="ml-1 opacity-50 font-normal">
            {isDoubt ? "?" : isInj ? "inj" : "sus"}
          </span>
        </span>
        {hasStats && (
          <span className="flex gap-1.5 mt-0.5 text-gray-400">
            {p.goals != null && <span className="text-green-500">{p.goals}G</span>}
            {p.assists != null && <span className="text-blue-400">{p.assists}A</span>}
            {p.rating != null && <span className="text-yellow-500">★{p.rating}</span>}
            {p.appearances != null && <span className="opacity-50">{p.appearances}mp</span>}
          </span>
        )}
      </div>
    )
  }

  return (
    <div className="card">
      <div className="flex items-center justify-between mb-4">
        <h2 className="text-sm font-semibold text-gray-400 uppercase tracking-wide">Lineup & Kondisi</h2>
        <span className="text-xs text-gray-600">via Sofascore</span>
      </div>

      <div className="grid grid-cols-2 gap-4">
        {/* Home */}
        <div>
          <p className="text-xs font-bold text-blue-400 mb-2">
            {homeTeam} <span className="text-gray-500 font-normal">[{lineup.home_formation ?? "?"}]</span>
          </p>
          <div className="space-y-0.5 mb-3">
            {byPos(homeXI).map((p, i) => (
              <div key={i} className="flex items-center gap-1.5 text-xs text-gray-300">
                <span className="text-gray-600 w-4 text-right">{p.number}</span>
                <span className="text-gray-500 w-6">{POSITION_LABELS[p.position] ?? p.position}</span>
                <span
                  className="flex-1 cursor-pointer hover:text-blue-300 transition-colors"
                  onClick={() => onPlayerClick?.(p)}
                >{p.name}</span>
                {p.rating != null && (
                  <span className={`text-xs font-medium ${p.rating >= 7.5 ? "text-yellow-400" : p.rating >= 7 ? "text-green-500" : "text-gray-500"}`}>
                    {p.rating}
                  </span>
                )}
              </div>
            ))}
          </div>
          {homeMiss.length > 0 && (
            <div>
              <p className="text-xs text-gray-500 mb-1.5">Absen:</p>
              <div className="flex flex-wrap gap-1.5">
                {homeMiss.map((p, i) => <MissingBadge key={i} p={p} />)}
              </div>
            </div>
          )}
        </div>

        {/* Away */}
        <div>
          <p className="text-xs font-bold text-purple-400 mb-2">
            {awayTeam} <span className="text-gray-500 font-normal">[{lineup.away_formation ?? "?"}]</span>
          </p>
          <div className="space-y-0.5 mb-3">
            {byPos(awayXI).map((p, i) => (
              <div key={i} className="flex items-center gap-1.5 text-xs text-gray-300">
                <span className="text-gray-600 w-4 text-right">{p.number}</span>
                <span className="text-gray-500 w-6">{POSITION_LABELS[p.position] ?? p.position}</span>
                <span
                  className="flex-1 cursor-pointer hover:text-purple-300 transition-colors"
                  onClick={() => onPlayerClick?.(p)}
                >{p.name}</span>
                {p.rating != null && (
                  <span className={`text-xs font-medium ${p.rating >= 7.5 ? "text-yellow-400" : p.rating >= 7 ? "text-green-500" : "text-gray-500"}`}>
                    {p.rating}
                  </span>
                )}
              </div>
            ))}
          </div>
          {awayMiss.length > 0 && (
            <div>
              <p className="text-xs text-gray-500 mb-1.5">Absen:</p>
              <div className="flex flex-wrap gap-1.5">
                {awayMiss.map((p, i) => <MissingBadge key={i} p={p} />)}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  )
}

function ProbBar({ label, pct, color = "bg-blue-500" }) {
  return (
    <div className="flex items-center gap-2 text-xs">
      <span className="w-12 text-gray-400 text-right shrink-0">{label}</span>
      <div className="flex-1 bg-gray-800 rounded-full h-2">
        <div className={`${color} h-2 rounded-full`} style={{ width: `${pct ?? 0}%` }} />
      </div>
      <span className="w-8 text-gray-300 text-right">{pct ?? "?"}%</span>
    </div>
  )
}

function ForebetCard({ homeTeam, awayTeam, data }) {
  if (!data?.forebet_data) return null
  const fb = data.forebet_data

  const predColor = fb.prediction_1x2 === "Home"
    ? "text-blue-400"
    : fb.prediction_1x2 === "Away"
    ? "text-purple-400"
    : "text-yellow-400"

  return (
    <div className="card">
      <div className="flex items-center justify-between mb-4">
        <h2 className="text-sm font-semibold text-gray-400 uppercase tracking-wide">Forebet Prediction</h2>
        <div className="flex items-center gap-2">
          <span className="text-xs text-gray-600">via Forebet.com</span>
          {data.forebet_url && (
            <a href={data.forebet_url} target="_blank" rel="noopener noreferrer"
              className="text-xs text-blue-500 hover:text-blue-400">↗</a>
          )}
        </div>
      </div>

      {/* Predicted score + avg goals */}
      <div className="flex items-center justify-center gap-6 mb-5 py-3 bg-gray-800/50 rounded-lg">
        <div className="text-center">
          <p className="text-xs text-gray-500 mb-1">Predicted Score</p>
          <p className="text-2xl font-black text-white">{fb.predicted_score ?? "?-?"}</p>
        </div>
        <div className="text-center">
          <p className="text-xs text-gray-500 mb-1">Prediction</p>
          <p className={`text-lg font-bold ${predColor}`}>{fb.prediction_1x2 ?? "?"}</p>
        </div>
        {fb.avg_goals != null && (
          <div className="text-center">
            <p className="text-xs text-gray-500 mb-1">Avg Goals</p>
            <p className="text-lg font-bold text-gray-200">{fb.avg_goals}</p>
          </div>
        )}
        {fb.market_coef != null && (
          <div className="text-center">
            <p className="text-xs text-gray-500 mb-1">Coef</p>
            <p className="text-lg font-bold text-green-400">{fb.market_coef}</p>
          </div>
        )}
      </div>

      {/* Probability bars */}
      <div className="space-y-2 mb-4">
        <ProbBar label={homeTeam.split(" ").at(-1)} pct={fb.prob_home} color="bg-blue-500" />
        <ProbBar label="Draw" pct={fb.prob_draw} color="bg-gray-500" />
        <ProbBar label={awayTeam.split(" ").at(-1)} pct={fb.prob_away} color="bg-purple-500" />
      </div>

      {/* O/U + BTTS */}
      <div className="grid grid-cols-3 gap-2 mb-4 text-center text-xs">
        {fb.prob_over15 != null && (
          <div className="bg-gray-800/50 rounded p-2">
            <p className="text-gray-500">Over 1.5</p>
            <p className="font-bold text-white">{fb.prob_over15}%</p>
          </div>
        )}
        {fb.prob_over25 != null && (
          <div className="bg-gray-800/50 rounded p-2">
            <p className="text-gray-500">Over 2.5</p>
            <p className="font-bold text-white">{fb.prob_over25}%</p>
          </div>
        )}
        {fb.prob_btts_yes != null && (
          <div className="bg-gray-800/50 rounded p-2">
            <p className="text-gray-500">BTTS Yes</p>
            <p className="font-bold text-white">{fb.prob_btts_yes}%</p>
          </div>
        )}
      </div>

      {/* Form */}
      {(fb.home_form || fb.away_form) && (
        <div className="flex gap-4 text-xs mb-4">
          {fb.home_form && (
            <div>
              <span className="text-blue-400 font-semibold">{homeTeam}: </span>
              {fb.home_form.split("").map((c, i) => (
                <span key={i} className={
                  c === "W" ? "text-green-400" : c === "L" ? "text-red-400" : "text-gray-400"
                }>{c}</span>
              ))}
            </div>
          )}
          {fb.away_form && (
            <div>
              <span className="text-purple-400 font-semibold">{awayTeam}: </span>
              {fb.away_form.split("").map((c, i) => (
                <span key={i} className={
                  c === "W" ? "text-green-400" : c === "L" ? "text-red-400" : "text-gray-400"
                }>{c}</span>
              ))}
            </div>
          )}
          {fb.temperature_c != null && (
            <span className="text-gray-500 ml-auto">🌡 {fb.temperature_c}°C</span>
          )}
        </div>
      )}

      {/* H2H table */}
      {fb.h2h?.length > 0 && (
        <div>
          <p className="text-xs text-gray-500 mb-2 uppercase tracking-wide">H2H (Forebet)</p>
          <div className="space-y-1">
            {fb.h2h.map((m, i) => (
              <div key={i} className="flex items-center gap-2 text-xs text-gray-400">
                <span className="text-gray-600 w-16 shrink-0">{m.date}</span>
                <span className={`flex-1 text-right ${m.home_team === homeTeam ? "text-blue-400" : ""}`}>{m.home_team}</span>
                <span className="font-bold text-white w-10 text-center">
                  {m.home_score}-{m.away_score}
                </span>
                <span className={`flex-1 ${m.away_team === awayTeam ? "text-purple-400" : ""}`}>{m.away_team}</span>
                <span className="text-gray-600 w-8 text-right">{m.competition}</span>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  )
}

function H2HCard({ homeTeam, awayTeam, h2h, lineupAvailable }) {
  const [activeTab, setActiveTab] = useState("home")

  // Tampilkan placeholder jika data belum tersedia
  if (!h2h || (h2h.home_wins === 0 && h2h.draws === 0 && h2h.away_wins === 0 && h2h.events?.length === 0 && h2h.home_form?.length === 0)) {
    return (
      <div className="card">
        <div className="flex items-center justify-between mb-3">
          <h2 className="text-sm font-semibold text-gray-400 uppercase tracking-wide">Head to Head</h2>
          <span className="text-xs text-gray-600">via Sofascore</span>
        </div>
        <p className="text-xs text-gray-600 text-center py-3">
          {!lineupAvailable ? "Scrape Sofascore untuk mengambil data H2H" : "Data H2H belum tersedia — coba scrape ulang"}
        </p>
      </div>
    )
  }

  const { home_wins = 0, draws = 0, away_wins = 0, events = [], home_form = [], away_form = [] } = h2h
  const total = home_wins + draws + away_wins

  const homePct = total ? Math.round((home_wins / total) * 100) : 0
  const drawPct = total ? Math.round((draws / total) * 100) : 0
  const awayPct = total ? 100 - homePct - drawPct : 0

  const fmtDate = (iso) => {
    if (!iso) return ""
    const [yr, mo, dy] = iso.split("-")
    return `${parseInt(dy)}/${parseInt(mo)}/${yr.slice(2)}`
  }

  const getResult = (ev, forTeam) => {
    if (ev.home_score == null) return null
    const last = forTeam?.split(" ").at(-1)?.toLowerCase() ?? ""
    const isHome = ev.home_team?.toLowerCase().includes(last)
    const win  = isHome ? ev.home_score > ev.away_score : ev.away_score > ev.home_score
    const loss = isHome ? ev.home_score < ev.away_score : ev.away_score < ev.home_score
    return win ? "W" : loss ? "L" : "D"
  }

  // Insert competition header whenever competition changes
  const withHeaders = (evList) => {
    const rows = []
    let last = null
    for (const ev of evList) {
      if (ev.competition !== last) {
        rows.push({ _type: "header", name: ev.competition })
        last = ev.competition
      }
      rows.push({ _type: "match", ...ev })
    }
    return rows
  }

  const CompHeader = ({ name }) => (
    <div className="px-3 py-1.5 bg-gray-800/30 border-b border-gray-800">
      <span className="text-[11px] text-gray-500 font-medium">{name || "—"}</span>
    </div>
  )

  // Match row — vertical layout (home on top, away on bottom), like Sofascore
  const MatchRow = ({ ev, forTeam }) => {
    const hasScore = ev.home_score != null
    const hw = hasScore && ev.home_score > ev.away_score
    const aw = hasScore && ev.away_score > ev.home_score
    const result = forTeam ? getResult(ev, forTeam) : null
    const badgeBg = { W: "bg-green-600", D: "bg-gray-600", L: "bg-red-600" }
    const status = hasScore ? "FT" : (ev.status || "–")

    return (
      <div className="flex items-center gap-2 px-3 py-2 border-b border-gray-800/40 last:border-0">
        {/* Date + status */}
        <div className="w-12 shrink-0 text-center">
          <div className="text-[10px] text-gray-500">{fmtDate(ev.match_date)}</div>
          <div className="text-[10px] text-gray-600">{status}</div>
        </div>

        {/* Teams stacked */}
        <div className="flex-1 min-w-0 space-y-0.5">
          <div className="flex items-center justify-between gap-2">
            <span className={`text-xs truncate ${hw ? "text-white font-semibold" : "text-gray-400"}`}>
              {ev.home_team}
            </span>
            {hasScore && (
              <span className={`text-xs font-bold shrink-0 w-4 text-right ${hw ? "text-white" : "text-gray-500"}`}>
                {ev.home_score}
              </span>
            )}
          </div>
          <div className="flex items-center justify-between gap-2">
            <span className={`text-xs truncate ${aw ? "text-white font-semibold" : "text-gray-400"}`}>
              {ev.away_team}
            </span>
            {hasScore && (
              <span className={`text-xs font-bold shrink-0 w-4 text-right ${aw ? "text-white" : "text-gray-500"}`}>
                {ev.away_score}
              </span>
            )}
          </div>
        </div>

        {/* W/D/L badge */}
        <div className="shrink-0 w-6 flex justify-center">
          {result && (
            <div className={`w-5 h-5 rounded-full flex items-center justify-center text-[10px] font-bold text-white ${badgeBg[result]}`}>
              {result}
            </div>
          )}
        </div>
      </div>
    )
  }

  const currentForm = activeTab === "home" ? home_form : away_form
  const currentTeam = activeTab === "home" ? homeTeam : awayTeam

  return (
    <div className="card">
      <div className="flex items-center justify-between mb-4">
        <h2 className="text-sm font-semibold text-gray-400 uppercase tracking-wide">Head to Head</h2>
        <span className="text-xs text-gray-600">via Sofascore</span>
      </div>

      {/* H2H Record bar */}
      {total > 0 && (
        <div className="mb-5">
          <div className="flex items-center justify-between mb-1.5 text-xs">
            <span className="text-blue-400 font-semibold">{homeTeam.split(" ").at(-1)}</span>
            <div className="flex gap-4">
              <span className="text-xl font-black text-blue-400">{home_wins}</span>
              <span className="text-xl font-black text-gray-500">{draws}</span>
              <span className="text-xl font-black text-purple-400">{away_wins}</span>
            </div>
            <span className="text-purple-400 font-semibold">{awayTeam.split(" ").at(-1)}</span>
          </div>
          <div className="flex rounded-full overflow-hidden h-1.5">
            {homePct > 0 && <div className="bg-blue-500 h-1.5" style={{ width: `${homePct}%` }} />}
            {drawPct > 0 && <div className="bg-gray-600 h-1.5" style={{ width: `${drawPct}%` }} />}
            {awayPct > 0 && <div className="bg-purple-500 h-1.5" style={{ width: `${awayPct}%` }} />}
          </div>
          <p className="text-center text-[10px] text-gray-700 mt-1">{total} pertemuan</p>
        </div>
      )}

      {/* H2H meetings (grouped by competition) */}
      {events.length > 0 && (
        <div className="mb-5 rounded-lg border border-gray-800 overflow-hidden">
          <div className="px-3 py-2 border-b border-gray-800">
            <span className="text-xs font-semibold text-gray-300">Rekor pertemuan</span>
          </div>
          {withHeaders(events).map((row, i) =>
            row._type === "header"
              ? <CompHeader key={i} name={row.name} />
              : <MatchRow key={i} ev={row} />
          )}
        </div>
      )}

      {/* Per-team last 5 with tabs */}
      {(home_form.length > 0 || away_form.length > 0) && (
        <div className="rounded-lg border border-gray-800 overflow-hidden">
          {/* Tabs */}
          <div className="flex border-b border-gray-800">
            <button
              onClick={() => setActiveTab("home")}
              className={`flex-1 py-2 text-xs font-medium transition-colors border-b-2 ${
                activeTab === "home"
                  ? "text-blue-400 border-blue-400"
                  : "text-gray-500 border-transparent hover:text-gray-300"
              }`}
            >
              {homeTeam}
            </button>
            <button
              onClick={() => setActiveTab("away")}
              className={`flex-1 py-2 text-xs font-medium transition-colors border-b-2 ${
                activeTab === "away"
                  ? "text-purple-400 border-purple-400"
                  : "text-gray-500 border-transparent hover:text-gray-300"
              }`}
            >
              {awayTeam}
            </button>
          </div>

          {currentForm.length > 0
            ? withHeaders(currentForm).map((row, i) =>
                row._type === "header"
                  ? <CompHeader key={i} name={row.name} />
                  : <MatchRow key={i} ev={row} forTeam={currentTeam} />
              )
            : <p className="text-xs text-gray-600 py-4 text-center">Tidak ada data</p>
          }
        </div>
      )}
    </div>
  )
}

const MARKET_LABELS = {
  "1x2":            "1X2",
  "over_under":     "Over/Under",
  "btts":           "BTTS",
  "asian_handicap": "Asian Handicap",
  "eu_handicap":    "EU Handicap",
}

function BacktestCard({ result }) {
  if (!result) return null
  const { actual_score, actual_1x2, actual_total, actual_btts, markets, correct, evaluable, accuracy_pct } = result

  const scoreColor = accuracy_pct >= 60 ? "text-green-400" : accuracy_pct >= 40 ? "text-yellow-400" : "text-red-400"

  return (
    <div className="card border border-yellow-700/40">
      <div className="flex items-center justify-between mb-4">
        <h2 className="text-sm font-semibold text-yellow-400 uppercase tracking-wide">🔬 Hasil Backtest</h2>
        <div className="flex items-center gap-3">
          <span className="text-xs text-gray-500">Actual: <span className="text-white font-bold">{actual_score}</span></span>
          <span className={`text-lg font-black ${scoreColor}`}>{correct}/{evaluable} benar</span>
          {accuracy_pct != null && (
            <span className={`text-sm font-bold px-2 py-0.5 rounded ${accuracy_pct >= 60 ? "bg-green-900/50 text-green-400" : accuracy_pct >= 40 ? "bg-yellow-900/50 text-yellow-400" : "bg-red-900/50 text-red-400"}`}>
              {accuracy_pct}%
            </span>
          )}
        </div>
      </div>

      <div className="space-y-2">
        {Object.entries(markets).map(([type, m]) => {
          const isCorrect  = m.correct === true
          const isWrong    = m.correct === false
          const isPush     = m.correct === null

          return (
            <div key={type} className={`flex items-center gap-3 p-2.5 rounded-lg ${
              isCorrect ? "bg-green-900/20 border border-green-800/40"
              : isWrong ? "bg-red-900/20 border border-red-800/40"
              : "bg-gray-800/40 border border-gray-700/30"
            }`}>
              {/* Icon */}
              <span className="text-base w-5 text-center shrink-0">
                {isCorrect ? "✓" : isWrong ? "✗" : "—"}
              </span>

              {/* Market label */}
              <span className="text-xs text-gray-400 w-28 shrink-0">{MARKET_LABELS[type] ?? type}</span>

              {/* Prediction */}
              <span className={`text-sm font-medium flex-1 ${isCorrect ? "text-green-300" : isWrong ? "text-red-300" : "text-gray-300"}`}>
                {m.predicted}
              </span>

              {/* Confidence */}
              {m.confidence != null && (
                <span className="text-xs text-gray-500">{(m.confidence * 100).toFixed(0)}%</span>
              )}

              {/* Push badge */}
              {isPush && <span className="text-xs text-gray-500 italic">push</span>}
            </div>
          )
        })}
      </div>

      {/* Actual context */}
      <div className="mt-3 pt-3 border-t border-gray-800 flex gap-4 text-xs text-gray-500">
        <span>Total gol: <span className="text-gray-300">{actual_total}</span></span>
        <span>1X2: <span className="text-gray-300">{actual_1x2}</span></span>
        <span>BTTS: <span className="text-gray-300">{actual_btts ? "Yes" : "No"}</span></span>
      </div>
    </div>
  )
}

function formatDate(iso) {
  if (!iso) return "TBA"
  return new Date(iso).toLocaleDateString("id-ID", {
    weekday: "long",
    day: "numeric",
    month: "long",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  })
}

export default function MatchDetail() {
  const { id } = useParams()
  const qc = useQueryClient()

  // ── Polling state ────────────────────────────────────────────────────────
  const [taskId, setTaskId] = useState(null)
  const [taskStatus, setTaskStatus] = useState(null)  // "processing" | "done" | "error"
  const [taskError, setTaskError] = useState(null)
  const [elapsed, setElapsed] = useState(0)
  const [streamLog, setStreamLog] = useState("")

  const pollRef = useRef(null)
  const elapsedRef = useRef(null)
  const taskIdRef = useRef(null)
  const streamLogRef = useRef("")
  const esRef = useRef(null)

  const isPolling = taskStatus === "processing"

  const stopPolling = useCallback(() => {
    clearInterval(pollRef.current)
    clearInterval(elapsedRef.current)
    pollRef.current = null
    elapsedRef.current = null
  }, [])

  useEffect(() => () => stopPolling(), [stopPolling])

  const poll = useCallback(async () => {
    const tid = taskIdRef.current
    if (!tid) return
    try {
      const data = await getPredictStatus(tid)
      if (data.status === "done") {
        stopPolling()
        setTaskStatus("done")
        if (data.result?.backtest) setBacktestResult(data.result.backtest)
        qc.invalidateQueries({ queryKey: ["match", id] })
        qc.invalidateQueries({ queryKey: ["matches"] })
      } else if (data.status === "error") {
        stopPolling()
        setTaskStatus("error")
        setTaskError(data.error ?? "Unknown error")
      }
    } catch (err) {
      if (err.response?.status === 404) {
        stopPolling()
        setTaskStatus("error")
        setTaskError("Task hilang (server restart?). Coba generate ulang.")
      }
      // Network error → retry at next interval
    }
  }, [id, qc, stopPolling])

  useEffect(() => {
    if (!taskId) return
    taskIdRef.current = taskId
    setElapsed(0)
    setTaskStatus("processing")

    elapsedRef.current = setInterval(() => setElapsed((s) => s + 1), 1000)
    poll()
    pollRef.current = setInterval(poll, 10_000)

    return () => stopPolling()
  }, [taskId, poll, stopPolling])

  // ── SSE stream log ────────────────────────────────────────────────────────
  useEffect(() => {
    if (!taskId) return
    streamLogRef.current = ""
    setStreamLog("")

    if (esRef.current) {
      esRef.current.close()
    }

    const es = new EventSource(`/api/predict/task/${taskId}/logs`)
    esRef.current = es

    es.onmessage = (e) => {
      if (e.data === "__DONE__") {
        es.close()
        esRef.current = null
        return
      }
      // Unescape \n yang di-escape di backend
      const token = e.data.replace(/\\n/g, "\n")
      streamLogRef.current += token
      setStreamLog(streamLogRef.current)
    }

    es.onerror = () => {
      es.close()
      esRef.current = null
    }

    return () => {
      es.close()
      esRef.current = null
    }
  }, [taskId])

  // ── Submit mutation ──────────────────────────────────────────────────────
  const mutation = useMutation({
    mutationFn: () => predictMatch(Number(id)),
    onSuccess: (data) => {
      setTaskId(data.task_id)
      setTaskError(null)
    },
    onError: (err) => {
      setTaskStatus("error")
      setTaskError(err.response?.data?.detail ?? err.message ?? "Gagal mengirim request")
    },
  })

  // ── Backtest mutation ────────────────────────────────────────────────────
  const backtestMutation = useMutation({
    mutationFn: () => predictMatchBacktest(Number(id)),
    onSuccess: (data) => {
      setBacktestResult(null)
      setTaskId(data.task_id)
      setTaskError(null)
    },
    onError: (err) => {
      setTaskStatus("error")
      setTaskError(err.response?.data?.detail ?? err.message ?? "Gagal memulai backtest")
    },
  })

  // ── Queries ──────────────────────────────────────────────────────────────
  const { data: match, isLoading } = useQuery({
    queryKey: ["match", id],
    queryFn: () => getMatchDetail(Number(id)),
  })

  const UEFA_COMPETITIONS = new Set([
    "Champions League", "Europa League", "Conference League",
    "FA Cup", "Carabao Cup", "Copa del Rey", "Coppa Italia",
    "DFB-Pokal", "Coupe de France", "CONMEBOL Libertadores",
    "CONMEBOL Sudamericana", "AFC Champions League Elite",
    "Concacaf Champions Cup", "Concacaf League", "U.S. Open Cup",
  ])

  const pickBestStats = (rows) => {
    if (!rows?.length) return undefined
    const domestic = rows.filter((r) => !UEFA_COMPETITIONS.has(r.league))
    const pool = domestic.length ? domestic : rows
    return pool.reduce((best, r) =>
      (r.matches_played ?? 0) > (best.matches_played ?? 0) ? r : best
    )
  }

  const { data: homeStats } = useQuery({
    queryKey: ["stats", match?.home_team],
    queryFn: () => getStats({ team: match?.home_team }),
    enabled: !!match,
    select: pickBestStats,
  })

  const { data: awayStats } = useQuery({
    queryKey: ["stats", match?.away_team],
    queryFn: () => getStats({ team: match?.away_team }),
    enabled: !!match,
    select: pickBestStats,
  })

  const { data: standings = [] } = useQuery({
    queryKey: ["standings", match?.league],
    queryFn: () => getStandings(match?.league),
    enabled: !!match,
  })

  const { data: oddsData, refetch: refetchOdds } = useQuery({
    queryKey: ["odds", id],
    queryFn: () => getMatchOdds(Number(id)),
    enabled: !!match,
    retry: false,
  })

  const scrapeOddsMutation = useMutation({
    mutationFn: () => scrapeMatchOdds(Number(id)),
    onSuccess: () => {
      // Browser scraper butuh ~15-20 detik, poll setiap 5 detik sampai ada data
      let attempts = 0
      const poll = setInterval(() => {
        refetchOdds()
        attempts++
        if (attempts >= 8) clearInterval(poll)
      }, 5000)
    },
  })

  // ── Backtest state ───────────────────────────────────────────────────────
  const [backtestResult, setBacktestResult] = useState(null)

  // Auto-populate backtest result dari DB jika match sudah finished & punya prediksi
  useEffect(() => {
    if (match?.backtest && !backtestResult) {
      setBacktestResult(match.backtest)
    }
  }, [match?.backtest])

  // ── Forebet ──────────────────────────────────────────────────────────────
  const [forebetUrl, setForebetUrl] = useState("")
  const [forebetScraping, setForebetScraping] = useState(false)
  const forebetPollRef = useRef(null)

  const { data: forebetResult, refetch: refetchForebet } = useQuery({
    queryKey: ["forebet", id],
    queryFn: () => getForebetData(Number(id)),
    retry: false,
  })

  // Sinkronkan forebetUrl dari DB ke state input jika sudah tersimpan
  const [forebetUrlInitialized, setForebetUrlInitialized] = useState(false)
  if (forebetResult?.forebet_url && !forebetUrlInitialized) {
    setForebetUrl(forebetResult.forebet_url)
    setForebetUrlInitialized(true)
  }

  const scrapeForebetMutation = useMutation({
    mutationFn: () => scrapeForebetData(Number(id), forebetUrl),
    onSuccess: () => {
      setForebetScraping(true)
      let tries = 0
      forebetPollRef.current = setInterval(async () => {
        tries++
        const res = await refetchForebet()
        if (res?.data?.forebet_data || tries >= 36) {
          clearInterval(forebetPollRef.current)
          setForebetScraping(false)
        }
      }, 5000)
    },
  })

  useEffect(() => () => clearInterval(forebetPollRef.current), [])

  // ── Player Stats ─────────────────────────────────────────────────────────
  const [playerStatsScraping, setPlayerStatsScraping] = useState(false)
  const [selectedPlayer, setSelectedPlayer] = useState(null)
  const playerStatsPollRef = useRef(null)

  const { data: playerStatsData, refetch: refetchPlayerStats } = useQuery({
    queryKey: ["playerStats", id],
    queryFn: () => getPlayerStats(Number(id)),
    retry: false,
    enabled: false,  // manual fetch saja
  })

  const scrapePlayerStatsMutation = useMutation({
    mutationFn: () => scrapePlayerStats(Number(id)),
    onSuccess: () => {
      setPlayerStatsScraping(true)
      let tries = 0
      playerStatsPollRef.current = setInterval(async () => {
        tries++
        const res = await refetchPlayerStats()
        if ((res?.data?.home?.length > 0 || res?.data?.away?.length > 0) || tries >= 36) {
          clearInterval(playerStatsPollRef.current)
          setPlayerStatsScraping(false)
        }
      }, 5000)
    },
  })

  useEffect(() => () => clearInterval(playerStatsPollRef.current), [])

  // Flat list semua player stats untuk modal lookup
  const allPlayerStats = [
    ...(playerStatsData?.home ?? []),
    ...(playerStatsData?.away ?? []),
  ]

  // ── WhoScored URL ─────────────────────────────────────────────────────────
  const [whoScoredUrl, setWhoScoredUrl] = useState("")
  const [whoScoredScraping, setWhoScoredScraping] = useState(false)
  const whoScoredPollRef = useRef(null)

  const { data: whoScoredData } = useQuery({
    queryKey: ["whoScoredUrl", id],
    queryFn: () => getWhoScoredUrl(Number(id)),
    retry: false,
  })

  const [whoScoredUrlInitialized, setWhoScoredUrlInitialized] = useState(false)
  if (whoScoredData?.whoscored_url && !whoScoredUrlInitialized) {
    setWhoScoredUrl(whoScoredData.whoscored_url)
    setWhoScoredUrlInitialized(true)
  }

  const saveWhoScoredMutation = useMutation({
    mutationFn: () => saveWhoScoredUrl(Number(id), whoScoredUrl),
    onSuccess: () => {
      setWhoScoredScraping(true)
      let tries = 0
      whoScoredPollRef.current = setInterval(async () => {
        tries++
        const res = await refetchPlayerStats()
        if ((res?.data?.home?.length > 0 || res?.data?.away?.length > 0) || tries >= 60) {
          clearInterval(whoScoredPollRef.current)
          setWhoScoredScraping(false)
        }
      }, 5000)
    },
  })

  useEffect(() => () => clearInterval(whoScoredPollRef.current), [])

  // ── Lineup (Sofascore) ───────────────────────────────────────────────────
  const [lineupScraping, setLineupScraping] = useState(false)
  const lineupPollRef = useRef(null)

  const { data: lineup, refetch: refetchLineup } = useQuery({
    queryKey: ["lineup", id],
    queryFn: () => getLineup(Number(id)),
    retry: false,
  })

  const scrapeLineupMutation = useMutation({
    mutationFn: () => scrapeLineup(Number(id)),
    onSuccess: () => {
      setLineupScraping(true)
      let tries = 0
      lineupPollRef.current = setInterval(async () => {
        tries++
        const data = await refetchLineup()
        if (data?.data?.sofascore_event_id || tries >= 24) {
          clearInterval(lineupPollRef.current)
          setLineupScraping(false)
          // Refresh odds juga — di-scrape bersamaan dalam satu sesi
          refetchOdds()
        }
      }, 5000)
    },
  })

  useEffect(() => () => clearInterval(lineupPollRef.current), [])

  const homeStanding = standings.find((s) => s.team_name === match?.home_team)
  const awayStanding = standings.find((s) => s.team_name === match?.away_team)
  const predMap = {}
  match?.predictions?.forEach((p) => { predMap[p.type] = p })

  if (isLoading) return <div className="text-center text-gray-500 py-16">Memuat data...</div>
  if (!match) return <div className="text-center text-red-400 py-16">Match tidak ditemukan.</div>

  const buttonDisabled = isPolling || mutation.isPending
  const buttonLabel = isPolling
    ? `Menganalisis... (${elapsed}s)`
    : mutation.isPending
    ? "Mengirim..."
    : match.predictions?.length > 0
    ? "🔄 Re-generate Prediksi"
    : "⚡ Generate Prediksi"

  return (
    <div className="space-y-6">
      <Link to="/" className="text-sm text-gray-400 hover:text-white transition-colors">
        ← Kembali ke Dashboard
      </Link>

      {/* Match header */}
      <div className="card text-center">
        <span className="badge bg-gray-800 text-gray-400 mb-3">{match.league}</span>
        <p className="text-sm text-gray-400 mb-4">{formatDate(match.match_date)}</p>
        <div className="flex items-center justify-center gap-8">
          <div className="flex-1 text-right">
            <p className="text-xl font-bold text-white">{match.home_team}</p>
            {homeStanding && (
              <p className="text-xs text-gray-500 mt-1">#{homeStanding.position} • {homeStanding.points} poin</p>
            )}
          </div>
          <div className="text-3xl font-black text-gray-300 px-4">
            {match.status === "finished"
              ? `${match.home_score} – ${match.away_score}`
              : "vs"}
          </div>
          <div className="flex-1 text-left">
            <p className="text-xl font-bold text-white">{match.away_team}</p>
            {awayStanding && (
              <p className="text-xs text-gray-500 mt-1">#{awayStanding.position} • {awayStanding.points} poin</p>
            )}
          </div>
        </div>

        {/* ── Actions: beda layout untuk finished vs upcoming ── */}
        {match.status === "finished" ? (
          /* Finished match — WhoScored (untuk konteks player backtest) + Backtest */
          <div className="mt-5 space-y-3">
            <div className="border-t border-gray-800 pt-4">
              <p className="text-xs text-gray-600 uppercase tracking-wide mb-3 text-center">Data Pre-match untuk Backtest</p>
              {/* Sofascore — lineup, H2H, odds */}
              <div className="flex justify-center mb-2">
                <button
                  className="btn-ghost text-sm px-4"
                  onClick={() => scrapeLineupMutation.mutate()}
                  disabled={scrapeLineupMutation.isPending || lineupScraping}
                  title="Ambil lineup, H2H & odds pre-match dari Sofascore"
                >
                  {lineupScraping
                    ? "⏳ Mengambil data Sofascore..."
                    : lineup?.sofascore_event_id
                    ? "🔄 Update Sofascore"
                    : "📋 Scrape Sofascore"}
                </button>
              </div>
              {/* WhoScored — player season stats */}
              <div className="flex gap-2 justify-center">
                <input
                  type="url"
                  className="bg-gray-800 border border-gray-700 rounded px-3 py-1.5 text-sm text-gray-200 placeholder-gray-600 focus:outline-none focus:border-blue-500 w-80"
                  placeholder="https://www.whoscored.com/matches/.../preview/..."
                  value={whoScoredUrl}
                  onChange={(e) => setWhoScoredUrl(e.target.value)}
                />
                <button
                  className="btn-ghost text-sm px-4 shrink-0"
                  onClick={() => saveWhoScoredMutation.mutate()}
                  disabled={!whoScoredUrl || saveWhoScoredMutation.isPending || whoScoredScraping}
                  title="Scrape statistik pemain dari WhoScored match preview page"
                >
                  {whoScoredScraping
                    ? "⏳ Scraping..."
                    : allPlayerStats.length > 0
                    ? "🔄 Update WhoScored"
                    : "📊 Scrape WhoScored"}
                </button>
              </div>
            </div>

            <div className="flex flex-col items-center gap-1 pt-1">
              <button
                className="btn-ghost text-sm px-6 border border-yellow-700/50 text-yellow-400 hover:border-yellow-500"
                onClick={() => backtestMutation.mutate()}
                disabled={isPolling || backtestMutation.isPending}
              >
                {isPolling
                  ? `🔬 Menganalisis... (${elapsed}s)`
                  : backtestMutation.isPending
                  ? "Mengirim..."
                  : "🔬 Backtest Prediksi"}
              </button>
              <p className="text-xs text-gray-600">Prediksi tanpa melihat hasil, lalu bandingkan vs skor aktual</p>
            </div>

            {isPolling && (
              <p className="text-yellow-400 text-xs text-center">
                🤖 Ollama sedang menganalisis... otomatis update saat selesai.
              </p>
            )}
            {isPolling && streamLog && (
              <StreamLogBox log={streamLog} />
            )}
            {taskStatus === "done" && !isPolling && backtestResult && (
              <p className="text-yellow-400 text-xs text-center">
                🔬 Backtest selesai — {backtestResult.correct}/{backtestResult.evaluable} benar
              </p>
            )}
            {(backtestMutation.isError || taskStatus === "error") && (
              <p className="text-red-400 text-sm text-center">
                Gagal: {taskError ?? backtestMutation.error?.message ?? "Unknown error"}
              </p>
            )}
          </div>
        ) : (
          /* Upcoming match — semua scraping + generate */
          <div className="mt-4 space-y-3">
            {/* WhoScored URL */}
            <div className="flex gap-2 justify-center">
              <input
                type="url"
                className="bg-gray-800 border border-gray-700 rounded px-3 py-1.5 text-sm text-gray-200 placeholder-gray-600 focus:outline-none focus:border-blue-500 w-80"
                placeholder="https://www.whoscored.com/matches/.../preview/..."
                value={whoScoredUrl}
                onChange={(e) => setWhoScoredUrl(e.target.value)}
              />
              <button
                className="btn-ghost text-sm px-4 shrink-0"
                onClick={() => saveWhoScoredMutation.mutate()}
                disabled={!whoScoredUrl || saveWhoScoredMutation.isPending || whoScoredScraping}
                title="Scrape statistik pemain dari WhoScored match preview page"
              >
                {whoScoredScraping
                  ? "⏳ Scraping WhoScored..."
                  : allPlayerStats.length > 0
                  ? "🔄 Update Player Stats"
                  : "📊 Scrape WhoScored"}
              </button>
            </div>

            {/* Forebet URL */}
            <div className="flex gap-2 justify-center">
              <input
                type="url"
                className="bg-gray-800 border border-gray-700 rounded px-3 py-1.5 text-sm text-gray-200 placeholder-gray-600 focus:outline-none focus:border-blue-500 w-80"
                placeholder="https://www.forebet.com/en/football/matches/..."
                value={forebetUrl}
                onChange={(e) => setForebetUrl(e.target.value)}
              />
              <button
                className="btn-ghost text-sm px-4 shrink-0"
                onClick={() => scrapeForebetMutation.mutate()}
                disabled={!forebetUrl || scrapeForebetMutation.isPending || forebetScraping}
                title="Scrape prediksi matematis dari Forebet"
              >
                {forebetScraping
                  ? "⏳ Scraping Forebet..."
                  : forebetResult?.forebet_data
                  ? "🔄 Update Forebet"
                  : "📊 Scrape Forebet"}
              </button>
            </div>

            {/* Sofascore + Player Stats + Generate */}
            <div className="flex gap-2 justify-center flex-wrap">
              <button
                className="btn-ghost text-sm px-4"
                onClick={() => scrapeLineupMutation.mutate()}
                disabled={scrapeLineupMutation.isPending || lineupScraping}
                title="Ambil lineup, H2H & odds dari Sofascore dalam satu sesi"
              >
                {lineupScraping
                  ? "⏳ Mengambil data Sofascore..."
                  : lineup?.sofascore_event_id
                  ? "🔄 Update Sofascore"
                  : "📋 Scrape Sofascore"}
              </button>
              {lineup?.sofascore_event_id && (
                <button
                  className="btn-ghost text-sm px-4"
                  onClick={() => {
                    scrapePlayerStatsMutation.mutate()
                    refetchPlayerStats()
                  }}
                  disabled={scrapePlayerStatsMutation.isPending || playerStatsScraping || whoScoredScraping}
                  title="Ambil statistik musim per pemain via Sofascore"
                >
                  {playerStatsScraping
                    ? "⏳ Scraping stats..."
                    : allPlayerStats.length > 0
                    ? "🔄 Update Player Stats (SC)"
                    : "📊 Scrape Player Stats (SC)"}
                </button>
              )}
              <button
                className="btn-primary"
                onClick={() => mutation.mutate()}
                disabled={buttonDisabled}
              >
                {buttonLabel}
              </button>
            </div>

            {isPolling && (
              <p className="text-yellow-400 text-xs text-center">
                🤖 Ollama sedang menganalisis di background... otomatis update saat selesai.
              </p>
            )}
            {isPolling && streamLog && (
              <StreamLogBox log={streamLog} />
            )}
            {taskStatus === "done" && !isPolling && (
              <p className="text-green-400 text-xs text-center">✓ Prediksi selesai!</p>
            )}
            {(mutation.isError || taskStatus === "error") && (
              <p className="text-red-400 text-sm text-center">
                Gagal: {taskError ?? mutation.error?.message ?? "Unknown error"}
              </p>
            )}
          </div>
        )}
      </div>

      {/* Backtest result */}
      <BacktestCard result={backtestResult} />

      {/* Lineup */}
      <LineupCard
        homeTeam={match.home_team}
        awayTeam={match.away_team}
        lineup={lineup}
        onPlayerClick={(p) => {
          refetchPlayerStats()
          setSelectedPlayer(p)
        }}
      />

      {/* Forebet */}
      <ForebetCard homeTeam={match.home_team} awayTeam={match.away_team} data={forebetResult} />

      {/* H2H */}
      <H2HCard
        homeTeam={match.home_team}
        awayTeam={match.away_team}
        h2h={lineup?.h2h}
        lineupAvailable={!!lineup?.sofascore_event_id}
      />

      {/* Stats comparison */}
      {(homeStats || awayStats) && (
        <div className="card">
          <h2 className="text-sm font-semibold text-gray-400 mb-4 uppercase tracking-wide">
            Statistik Tim
          </h2>

          {/* Header */}
          <div className="flex text-xs text-gray-500 mb-2 text-center">
            <span className="w-1/3 text-right pr-3 font-semibold text-blue-400">{match.home_team}</span>
            <span className="w-1/3" />
            <span className="w-1/3 text-left pl-3 font-semibold text-purple-400">{match.away_team}</span>
          </div>

          {/* Ringkasan */}
          <StatRow label="Main" home={homeStats?.matches_played} away={awayStats?.matches_played} />
          <StatRow label="Gol" home={homeStats?.goals_for} away={awayStats?.goals_for} />
          <StatRow label="Kebobolan" home={homeStats?.goals_against} away={awayStats?.goals_against} />
          <StatRow label="Gol/match" home={homeStats?.avg_goals_for} away={awayStats?.avg_goals_for} />
          {(homeStats?.sc_avg_rating || awayStats?.sc_avg_rating) && (
            <StatRow label="SC Rating" home={homeStats?.sc_avg_rating} away={awayStats?.sc_avg_rating} />
          )}
          {(homeStats?.sc_assists_pm || awayStats?.sc_assists_pm) && (
            <StatRow label="Asis/match" home={homeStats?.sc_assists_pm} away={awayStats?.sc_assists_pm} />
          )}
          <StatRow label="Form" home={homeStats?.form} away={awayStats?.form} />
          {(homeStats?.ppda || awayStats?.ppda) && (
            <StatRow label="PPDA" home={homeStats?.ppda} away={awayStats?.ppda} />
          )}

          {/* xG & Performa */}
          {(homeStats?.xg_last5 || awayStats?.xg_last5 || homeStats?.xg_per_match || awayStats?.xg_per_match) && (
            <>
              <div className="py-2 border-b border-gray-800">
                <p className="text-xs text-gray-600 text-center uppercase tracking-wide">— xG & Performa (Season) —</p>
              </div>
              <StatRow label="xG/match" home={homeStats?.xg_per_match} away={awayStats?.xg_per_match} />
              <StatRow label="xGA/match" home={homeStats?.xga_per_match} away={awayStats?.xga_per_match} />
              {(homeStats?.xg_last5 || awayStats?.xg_last5) && (
                <>
                  <StatRow label="xG/match (L5)" home={homeStats?.xg_last5} away={awayStats?.xg_last5} />
                  <StatRow label="xGA/match (L5)" home={homeStats?.xga_last5} away={awayStats?.xga_last5} />
                  <StatRow label="Gol/match (L5)" home={homeStats?.goals_for_last5} away={awayStats?.goals_for_last5} />
                  <StatRow label="Kebobolan/match (L5)" home={homeStats?.goals_against_last5} away={awayStats?.goals_against_last5} />
                </>
              )}
            </>
          )}

          {/* xG Venue Split */}
          {(homeStats?.xg_home_pm || awayStats?.xg_home_pm || homeStats?.xg_away_pm || awayStats?.xg_away_pm) && (
            <>
              <div className="py-2 border-b border-gray-800">
                <p className="text-xs text-gray-600 text-center uppercase tracking-wide">— xG Venue Split —</p>
              </div>
              <StatRow label="xG/match (Kandang)" home={homeStats?.xg_home_pm} away={awayStats?.xg_home_pm} />
              <StatRow label="xGA/match (Kandang)" home={homeStats?.xga_home_pm} away={awayStats?.xga_home_pm} />
              <StatRow label="xG/match (Tandang)" home={homeStats?.xg_away_pm} away={awayStats?.xg_away_pm} />
              <StatRow label="xGA/match (Tandang)" home={homeStats?.xga_away_pm} away={awayStats?.xga_away_pm} />
            </>
          )}

          {/* Sofascore sections — hanya tampil jika ada data */}
          {(homeStats?.avg_shots || awayStats?.avg_shots) && <>

            {/* Serangan */}
            <div className="py-2 border-b border-gray-800">
              <p className="text-xs text-gray-600 text-center uppercase tracking-wide">— Serangan —</p>
            </div>
            {(homeStats?.avg_possession || awayStats?.avg_possession) && (
              <StatRow label="Penguasaan bola" home={homeStats?.avg_possession != null ? `${homeStats.avg_possession}%` : null} away={awayStats?.avg_possession != null ? `${awayStats.avg_possession}%` : null} />
            )}
            <StatRow label="Tembakan/match" home={homeStats?.avg_shots} away={awayStats?.avg_shots} />
            <StatRow label="Tepat sasaran/match" home={homeStats?.avg_shots_on_target} away={awayStats?.avg_shots_on_target} />
            {(homeStats?.sc_shots_off_target_pm || awayStats?.sc_shots_off_target_pm) && (
              <StatRow label="Meleset/match" home={homeStats?.sc_shots_off_target_pm} away={awayStats?.sc_shots_off_target_pm} />
            )}
            {(homeStats?.sc_blocked_shots_pm || awayStats?.sc_blocked_shots_pm) && (
              <StatRow label="Diblok/match" home={homeStats?.sc_blocked_shots_pm} away={awayStats?.sc_blocked_shots_pm} />
            )}
            {(homeStats?.sc_big_chances_pm || awayStats?.sc_big_chances_pm) && (
              <StatRow label="Peluang emas/match" home={homeStats?.sc_big_chances_pm} away={awayStats?.sc_big_chances_pm} />
            )}
            {(homeStats?.big_chances_created_pm || awayStats?.big_chances_created_pm) && (
              <StatRow label="Peluang diciptakan/match" home={homeStats?.big_chances_created_pm} away={awayStats?.big_chances_created_pm} />
            )}
            {(homeStats?.big_chances_missed_pm || awayStats?.big_chances_missed_pm) && (
              <StatRow label="Peluang terbuang/match" home={homeStats?.big_chances_missed_pm} away={awayStats?.big_chances_missed_pm} />
            )}
            {(homeStats?.dribbles_pm || awayStats?.dribbles_pm) && (
              <StatRow label="Dribel sukses/match" home={homeStats?.dribbles_pm} away={awayStats?.dribbles_pm} />
            )}
            <StatRow label="Tendangan pojok/match" home={homeStats?.avg_corners} away={awayStats?.avg_corners} />
            {(homeStats?.sc_free_kicks_pm || awayStats?.sc_free_kicks_pm) && (
              <StatRow label="Tendangan bebas/match" home={homeStats?.sc_free_kicks_pm} away={awayStats?.sc_free_kicks_pm} />
            )}
            {(homeStats?.sc_hit_woodwork || awayStats?.sc_hit_woodwork) && (
              <StatRow label="Kena tiang" home={homeStats?.sc_hit_woodwork} away={awayStats?.sc_hit_woodwork} />
            )}
            {(homeStats?.sc_fast_breaks || awayStats?.sc_fast_breaks) && (
              <StatRow label="Serangan balik" home={homeStats?.sc_fast_breaks} away={awayStats?.sc_fast_breaks} />
            )}

            {/* Gol breakdown */}
            {(homeStats?.sc_penalty_goals != null || awayStats?.sc_penalty_goals != null) && (
              <>
                <div className="py-1.5 border-b border-gray-800">
                  <p className="text-xs text-gray-700 text-center uppercase tracking-wide">Jenis Gol</p>
                </div>
                {(homeStats?.sc_penalty_goals != null || awayStats?.sc_penalty_goals != null) && (
                  <StatRow
                    label="Penalti (cetak/tendang)"
                    home={homeStats?.sc_penalty_goals != null ? `${homeStats.sc_penalty_goals}/${homeStats.sc_penalties_taken ?? "?"}` : null}
                    away={awayStats?.sc_penalty_goals != null ? `${awayStats.sc_penalty_goals}/${awayStats.sc_penalties_taken ?? "?"}` : null}
                  />
                )}
                {(homeStats?.sc_free_kick_goals != null || awayStats?.sc_free_kick_goals != null) && (
                  <StatRow
                    label="Gol TBebas (gol/tendang)"
                    home={homeStats?.sc_free_kick_goals != null ? `${homeStats.sc_free_kick_goals}/${homeStats.sc_free_kick_shots ?? "?"}` : null}
                    away={awayStats?.sc_free_kick_goals != null ? `${awayStats.sc_free_kick_goals}/${awayStats.sc_free_kick_shots ?? "?"}` : null}
                  />
                )}
                {(homeStats?.sc_goals_inside_box != null || awayStats?.sc_goals_inside_box != null) && (
                  <StatRow
                    label="Dari dalam kotak"
                    home={homeStats?.sc_goals_inside_box != null ? `${homeStats.sc_goals_inside_box}/${homeStats.sc_shots_inside_box ?? "?"}` : null}
                    away={awayStats?.sc_goals_inside_box != null ? `${awayStats.sc_goals_inside_box}/${awayStats.sc_shots_inside_box ?? "?"}` : null}
                  />
                )}
                {(homeStats?.sc_goals_outside_box != null || awayStats?.sc_goals_outside_box != null) && (
                  <StatRow
                    label="Dari luar kotak"
                    home={homeStats?.sc_goals_outside_box != null ? `${homeStats.sc_goals_outside_box}/${homeStats.sc_shots_outside_box ?? "?"}` : null}
                    away={awayStats?.sc_goals_outside_box != null ? `${awayStats.sc_goals_outside_box}/${awayStats.sc_shots_outside_box ?? "?"}` : null}
                  />
                )}
                <StatRow label="Kaki kiri / Kanan / Sundul"
                  home={homeStats?.sc_left_foot_goals != null ? `${homeStats.sc_left_foot_goals}/${homeStats.sc_right_foot_goals ?? "?"}/${homeStats.sc_headed_goals ?? "?"}` : null}
                  away={awayStats?.sc_left_foot_goals != null ? `${awayStats.sc_left_foot_goals}/${awayStats.sc_right_foot_goals ?? "?"}/${awayStats.sc_headed_goals ?? "?"}` : null}
                />
              </>
            )}

            {/* Umpan */}
            <div className="py-2 border-b border-gray-800">
              <p className="text-xs text-gray-600 text-center uppercase tracking-wide">— Umpan —</p>
            </div>
            {(homeStats?.accurate_passes_pct || awayStats?.accurate_passes_pct) && (
              <StatRow label="Akurasi umpan" home={homeStats?.accurate_passes_pct != null ? `${homeStats.accurate_passes_pct}%` : null} away={awayStats?.accurate_passes_pct != null ? `${awayStats.accurate_passes_pct}%` : null} />
            )}
            {(homeStats?.sc_own_half_passes_pct || awayStats?.sc_own_half_passes_pct) && (
              <StatRow label="Akurasi area sendiri" home={homeStats?.sc_own_half_passes_pct != null ? `${homeStats.sc_own_half_passes_pm} (${homeStats.sc_own_half_passes_pct}%)` : null} away={awayStats?.sc_own_half_passes_pct != null ? `${awayStats.sc_own_half_passes_pm} (${awayStats.sc_own_half_passes_pct}%)` : null} />
            )}
            {(homeStats?.sc_opp_half_passes_pct || awayStats?.sc_opp_half_passes_pct) && (
              <StatRow label="Akurasi area lawan" home={homeStats?.sc_opp_half_passes_pct != null ? `${homeStats.sc_opp_half_passes_pm} (${homeStats.sc_opp_half_passes_pct}%)` : null} away={awayStats?.sc_opp_half_passes_pct != null ? `${awayStats.sc_opp_half_passes_pm} (${awayStats.sc_opp_half_passes_pct}%)` : null} />
            )}
            {(homeStats?.sc_long_balls_pct || awayStats?.sc_long_balls_pct) && (
              <StatRow label="Umpan panjang" home={homeStats?.sc_long_balls_pm != null ? `${homeStats.sc_long_balls_pm} (${homeStats.sc_long_balls_pct}%)` : null} away={awayStats?.sc_long_balls_pm != null ? `${awayStats.sc_long_balls_pm} (${awayStats.sc_long_balls_pct}%)` : null} />
            )}
            {(homeStats?.sc_crosses_pct || awayStats?.sc_crosses_pct) && (
              <StatRow label="Umpan silang" home={homeStats?.sc_crosses_pm != null ? `${homeStats.sc_crosses_pm} (${homeStats.sc_crosses_pct}%)` : null} away={awayStats?.sc_crosses_pm != null ? `${awayStats.sc_crosses_pm} (${awayStats.sc_crosses_pct}%)` : null} />
            )}

            {/* Pertahanan */}
            <div className="py-2 border-b border-gray-800">
              <p className="text-xs text-gray-600 text-center uppercase tracking-wide">— Pertahanan —</p>
            </div>
            {(homeStats?.clean_sheets != null || awayStats?.clean_sheets != null) && (
              <StatRow label="Clean sheet (CS%)" home={homeStats?.clean_sheets != null ? `${homeStats.clean_sheets} (${homeStats.clean_sheet_pct ?? "?"}%)` : null} away={awayStats?.clean_sheets != null ? `${awayStats.clean_sheets} (${awayStats.clean_sheet_pct ?? "?"}%)` : null} />
            )}
            <StatRow label="Tekel/match" home={homeStats?.tackles_pm} away={awayStats?.tackles_pm} />
            <StatRow label="Intersep/match" home={homeStats?.interceptions_pm} away={awayStats?.interceptions_pm} />
            <StatRow label="Sapuan/match" home={homeStats?.clearances_pm} away={awayStats?.clearances_pm} />
            {(homeStats?.sc_saves_pm || awayStats?.sc_saves_pm) && (
              <StatRow label="Penyelamatan/match" home={homeStats?.sc_saves_pm} away={awayStats?.sc_saves_pm} />
            )}
            {(homeStats?.sc_ball_recovery_pm || awayStats?.sc_ball_recovery_pm) && (
              <StatRow label="Recovery bola/match" home={homeStats?.sc_ball_recovery_pm} away={awayStats?.sc_ball_recovery_pm} />
            )}
            {(homeStats?.sc_errors_leading_to_shot || awayStats?.sc_errors_leading_to_shot) && (
              <StatRow label="Kesalahan→tembakan" home={homeStats?.sc_errors_leading_to_shot} away={awayStats?.sc_errors_leading_to_shot} />
            )}
            {(homeStats?.sc_errors_leading_to_goal || awayStats?.sc_errors_leading_to_goal) && (
              <StatRow label="Kesalahan→gol" home={homeStats?.sc_errors_leading_to_goal} away={awayStats?.sc_errors_leading_to_goal} />
            )}
            {(homeStats?.sc_penalties_committed || awayStats?.sc_penalties_committed) && (
              <StatRow label="Pelanggaran→penalti" home={homeStats?.sc_penalties_committed} away={awayStats?.sc_penalties_committed} />
            )}
            {(homeStats?.sc_penalty_goals_conceded || awayStats?.sc_penalty_goals_conceded) && (
              <StatRow label="Kebobolan penalti" home={homeStats?.sc_penalty_goals_conceded} away={awayStats?.sc_penalty_goals_conceded} />
            )}
            {(homeStats?.sc_clearances_off_line || awayStats?.sc_clearances_off_line) && (
              <StatRow label="Dibuang keluar garis" home={homeStats?.sc_clearances_off_line} away={awayStats?.sc_clearances_off_line} />
            )}
            {(homeStats?.sc_last_man_tackles || awayStats?.sc_last_man_tackles) && (
              <StatRow label="Tekel pemain terakhir" home={homeStats?.sc_last_man_tackles} away={awayStats?.sc_last_man_tackles} />
            )}

            {/* Lainnya */}
            <div className="py-2 border-b border-gray-800">
              <p className="text-xs text-gray-600 text-center uppercase tracking-wide">— Duel & Lainnya —</p>
            </div>
            {(homeStats?.sc_duels_won_pm || awayStats?.sc_duels_won_pm) && (
              <StatRow label="Menang duel/match" home={homeStats?.sc_duels_won_pm != null ? `${homeStats.sc_duels_won_pm} (${homeStats.sc_duels_won_pct ?? "?"}%)` : null} away={awayStats?.sc_duels_won_pm != null ? `${awayStats.sc_duels_won_pm} (${awayStats.sc_duels_won_pct ?? "?"}%)` : null} />
            )}
            {(homeStats?.sc_ground_duels_won_pm || awayStats?.sc_ground_duels_won_pm) && (
              <StatRow label="Duel lapangan" home={homeStats?.sc_ground_duels_won_pm != null ? `${homeStats.sc_ground_duels_won_pm} (${homeStats.sc_ground_duels_won_pct ?? "?"}%)` : null} away={awayStats?.sc_ground_duels_won_pm != null ? `${awayStats.sc_ground_duels_won_pm} (${awayStats.sc_ground_duels_won_pct ?? "?"}%)` : null} />
            )}
            {(homeStats?.sc_aerial_duels_won_pm || awayStats?.sc_aerial_duels_won_pm) && (
              <StatRow label="Duel udara" home={homeStats?.sc_aerial_duels_won_pm != null ? `${homeStats.sc_aerial_duels_won_pm} (${homeStats.sc_aerial_duels_won_pct ?? "?"}%)` : null} away={awayStats?.sc_aerial_duels_won_pm != null ? `${awayStats.sc_aerial_duels_won_pm} (${awayStats.sc_aerial_duels_won_pct ?? "?"}%)` : null} />
            )}
            {(homeStats?.sc_possession_lost_pm || awayStats?.sc_possession_lost_pm) && (
              <StatRow label="Bola hilang/match" home={homeStats?.sc_possession_lost_pm} away={awayStats?.sc_possession_lost_pm} />
            )}
            <StatRow label="Pelanggaran/match" home={homeStats?.fouls_pm} away={awayStats?.fouls_pm} />
            <StatRow label="Kartu kuning/match" home={homeStats?.avg_yellow_cards} away={awayStats?.avg_yellow_cards} />
            {(homeStats?.avg_red_cards || awayStats?.avg_red_cards) && (
              <StatRow label="Kartu merah/match" home={homeStats?.avg_red_cards} away={awayStats?.avg_red_cards} />
            )}
            {(homeStats?.sc_offsides_pm || awayStats?.sc_offsides_pm) && (
              <StatRow label="Offside/match" home={homeStats?.sc_offsides_pm} away={awayStats?.sc_offsides_pm} />
            )}
            {(homeStats?.sc_throw_ins_pm || awayStats?.sc_throw_ins_pm) && (
              <StatRow label="Lemparan ke dalam/match" home={homeStats?.sc_throw_ins_pm} away={awayStats?.sc_throw_ins_pm} />
            )}
            {(homeStats?.sc_goal_kicks_pm || awayStats?.sc_goal_kicks_pm) && (
              <StatRow label="Tendangan gawang/match" home={homeStats?.sc_goal_kicks_pm} away={awayStats?.sc_goal_kicks_pm} />
            )}
          </>}
        </div>
      )}

      {/* Market Odds */}
      {match.status !== "finished" && (
        <div className="card">
          <div className="flex items-center justify-between mb-3">
            <h2 className="text-sm font-semibold text-gray-400 uppercase tracking-wide">
              Odds Pasar
            </h2>
            <button
              className="text-xs text-gray-500 hover:text-white transition-colors"
              onClick={() => scrapeOddsMutation.mutate()}
              disabled={scrapeOddsMutation.isPending}
            >
              {scrapeOddsMutation.isPending ? "Fetching..." : "🔄 Refresh Odds"}
            </button>
          </div>

          {oddsData?.summary ? (
            <>
              <p className="text-xs text-gray-600 mb-2">Sumber: Sofascore/bet365 | Vig: {oddsData.summary.h2h?.vig_pct ?? "?"}%</p>
              <div className="flex text-xs text-gray-500 mb-1">
                <span className="w-1/4"></span>
                <span className="w-1/4 text-center font-semibold text-blue-400">Home</span>
                <span className="w-1/4 text-center font-semibold text-gray-400">Draw</span>
                <span className="w-1/4 text-center font-semibold text-purple-400">Away</span>
              </div>
              {/* 1X2 Full-time */}
              {oddsData.summary.h2h && (
                <>
                  <OddsRow
                    label={`1X2`}
                    home={oddsData.summary.h2h.home}
                    draw={oddsData.summary.h2h.draw}
                    away={oddsData.summary.h2h.away}
                  />
                  <ImpliedRow
                    home={oddsData.summary.h2h.implied_home}
                    draw={oddsData.summary.h2h.implied_draw}
                    away={oddsData.summary.h2h.implied_away}
                  />
                </>
              )}
              {/* Double Chance */}
              {oddsData.summary.double_chance && (
                <OddsRow
                  label="DC"
                  home={oddsData.summary.double_chance["1X"]}
                  draw={oddsData.summary.double_chance["12"]}
                  away={oddsData.summary.double_chance["X2"]}
                />
              )}
              {/* Draw No Bet */}
              {oddsData.summary.dnb && (
                <OddsRow
                  label="DNB"
                  home={oddsData.summary.dnb.home}
                  away={oddsData.summary.dnb.away}
                />
              )}
              {/* First Half */}
              {oddsData.summary.h2h_ht && (
                <>
                  <OddsRow
                    label="HT 1X2"
                    home={oddsData.summary.h2h_ht.home}
                    draw={oddsData.summary.h2h_ht.draw}
                    away={oddsData.summary.h2h_ht.away}
                  />
                  <ImpliedRow
                    home={oddsData.summary.h2h_ht.implied_home}
                    draw={oddsData.summary.h2h_ht.implied_draw}
                    away={oddsData.summary.h2h_ht.implied_away}
                  />
                </>
              )}
              {/* Asian Handicap — semua line */}
              {(oddsData.summary.spreads_lines ?? (oddsData.summary.spreads ? [oddsData.summary.spreads] : [])).map((s, i) => (
                <OddsRow
                  key={`ah-${i}`}
                  label={`AH ${s.line > 0 ? "+" : ""}${s.line}`}
                  home={`${s.home} (${(s.implied_home * 100).toFixed(1)}%)`}
                  away={`${s.away} (${(s.implied_away * 100).toFixed(1)}%)`}
                />
              ))}
              {/* Goals O/U — semua line */}
              {(oddsData.summary.totals_lines ?? (oddsData.summary.totals ? [oddsData.summary.totals] : [])).map((t, i) => (
                <OddsRow
                  key={`ou-${i}`}
                  label={`O/U ${t.line}`}
                  home={`Over ${t.over}`}
                  away={`Under ${t.under}`}
                />
              ))}
              {/* BTTS */}
              {oddsData.summary.btts && (
                <OddsRow
                  label="BTTS"
                  home={`Yes ${oddsData.summary.btts.home_odds} (${(oddsData.summary.btts.implied_yes * 100).toFixed(1)}%)`}
                  away={`No ${oddsData.summary.btts.away_odds} (${(oddsData.summary.btts.implied_no * 100).toFixed(1)}%)`}
                />
              )}
              {/* Cards & Corners */}
              {oddsData.summary.cards_ou && (
                <OddsRow
                  label={`Kartu O/U ${oddsData.summary.cards_ou.line}`}
                  home={`Over ${oddsData.summary.cards_ou.over}`}
                  away={`Under ${oddsData.summary.cards_ou.under}`}
                />
              )}
              {oddsData.summary.corners_ou && (
                <OddsRow
                  label={`Sudut O/U ${oddsData.summary.corners_ou.line}`}
                  home={`Over ${oddsData.summary.corners_ou.over}`}
                  away={`Under ${oddsData.summary.corners_ou.under}`}
                />
              )}
              {/* First to Score */}
              {oddsData.summary.first_to_score && (() => {
                const f = oddsData.summary.first_to_score
                return (
                  <OddsRow
                    label="1st Gol"
                    home={f.home}
                    draw={f.no_goal ? `No Goal ${f.no_goal}` : null}
                    away={f.away}
                  />
                )
              })()}
              {oddsData.summary.fetched_at && (
                <p className="text-xs text-gray-600 mt-2">
                  Update: {new Date(oddsData.summary.fetched_at).toLocaleString("id-ID")}
                </p>
              )}

              {/* Value Bets */}
              {oddsData.value_bets?.length > 0 && (
                <div className="mt-3 border-t border-gray-800 pt-3">
                  <p className="text-xs font-semibold text-yellow-400 mb-2">⭐ Value Bet Terdeteksi</p>
                  {oddsData.value_bets.map((vb, i) => (
                    <div key={i} className="flex items-center justify-between text-xs py-1">
                      <span className="text-gray-300">{vb.type} → {vb.value}</span>
                      <span className="text-yellow-400 font-bold">+{vb.edge_pct}% edge</span>
                    </div>
                  ))}
                </div>
              )}
            </>
          ) : (
            <div className="text-center text-gray-600 py-4 text-sm">
              <p>Belum ada data odds.</p>
              <p className="text-xs mt-1">Klik "Scrape Sofascore" untuk mengambil lineup & odds sekaligus.</p>
            </div>
          )}
        </div>
      )}

      {/* Predictions */}
      {match.predictions?.length > 0 ? (
        <div className="card">
          <h2 className="text-sm font-semibold text-gray-400 mb-4 uppercase tracking-wide">
            Prediksi Ollama
          </h2>
          <div className="space-y-4">
            {PRED_TYPES.map(({ key, label }) => {
              const pred = predMap[key]
              if (!pred) return null
              return (
                <div key={key} className={`border rounded-lg p-4 ${pred.is_value_bet ? "border-yellow-600 bg-yellow-950/20" : "border-gray-800"}`}>
                  <div className="flex items-center justify-between mb-2">
                    <span className="text-xs font-semibold text-gray-400 uppercase tracking-wide">
                      {label}
                    </span>
                    <div className="flex items-center gap-2">
                      {pred.is_value_bet && (
                        <span className="text-xs bg-yellow-500/20 text-yellow-400 px-2 py-0.5 rounded font-semibold">
                          ⭐ VALUE +{(pred.value_bet_edge * 100).toFixed(1)}%
                        </span>
                      )}
                      <span className="text-white font-bold text-sm">{pred.value}</span>
                    </div>
                  </div>
                  <ConfidenceBar value={pred.confidence} />
                  {pred.reasoning && (
                    <p className="text-xs text-gray-500 mt-3 leading-relaxed">{pred.reasoning}</p>
                  )}
                </div>
              )
            })}
          </div>
        </div>
      ) : match.status !== "finished" ? (
        <div className="card text-center text-gray-500 py-8">
          <p className="text-3xl mb-2">🤖</p>
          <p>Belum ada prediksi.</p>
          <p className="text-sm mt-1">Klik "Generate Prediksi" di atas.</p>
        </div>
      ) : null}

      {/* Best Bet Box */}
      {match.best_bet && (
        <div className="rounded-xl border-2 border-green-600 bg-green-950/20 p-5">
          <div className="flex items-center gap-2 mb-3">
            <span className="text-xl">💡</span>
            <h2 className="text-sm font-bold text-green-400 uppercase tracking-wide">
              Rekomendasi Bet Terbaik
            </h2>
          </div>

          {/* Market + selection */}
          <div className="flex items-center justify-between mb-3">
            <div>
              <span className="text-xs text-gray-500 uppercase tracking-wide">
                {match.best_bet.market?.replace("_", " ")}
              </span>
              <p className="text-2xl font-black text-white mt-0.5">
                {match.best_bet.selection}
              </p>
            </div>
            <div className="text-right">
              {match.best_bet.market_odds && (
                <div className="mb-1">
                  <span className="text-xs text-gray-500">Odds pasar</span>
                  <p className="text-xl font-bold text-green-400">{match.best_bet.market_odds}</p>
                </div>
              )}
              {match.best_bet.confidence && (
                <div className="flex items-center gap-1 justify-end">
                  <span className="text-xs text-gray-500">Confidence</span>
                  <span className="text-sm font-bold text-white">
                    {(match.best_bet.confidence * 100).toFixed(0)}%
                  </span>
                </div>
              )}
            </div>
          </div>

          {/* Confidence bar */}
          {match.best_bet.confidence && (
            <ConfidenceBar value={match.best_bet.confidence} />
          )}

          {/* Statistical argument */}
          {match.best_bet.stat_argument && (
            <div className="mt-3 pt-3 border-t border-green-900">
              <p className="text-xs text-gray-400 font-semibold mb-1 uppercase tracking-wide">Argumen Statistik</p>
              <p className="text-sm text-gray-300 leading-relaxed">
                {match.best_bet.stat_argument}
              </p>
            </div>
          )}
        </div>
      )}

      {/* Player Stats Modal */}
      {selectedPlayer && (
        <PlayerStatsModal
          player={selectedPlayer}
          allPlayerStats={allPlayerStats}
          onClose={() => setSelectedPlayer(null)}
        />
      )}
    </div>
  )
}
