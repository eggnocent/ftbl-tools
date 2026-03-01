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
import { getMatchDetail, predictMatch, getPredictStatus, getStats, getStandings, getMatchOdds, scrapeMatchOdds, getLineup, scrapeLineup, getForebetData, scrapeForebetData, predictMatchBacktest } from "../api/client"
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

const POSITION_LABELS = { G: "GK", D: "CB/FB", M: "MF", F: "FW" }

function LineupCard({ homeTeam, awayTeam, lineup }) {
  if (!lineup?.sofascore_event_id) return null
  const homeXI = lineup.home_starting ?? []
  const awayXI = lineup.away_starting ?? []
  const homeMiss = lineup.home_missing ?? []
  const awayMiss = lineup.away_missing ?? []

  const byPos = (players) => {
    const order = ["G", "D", "M", "F"]
    return [...players].sort((a, b) => order.indexOf(a.position) - order.indexOf(b.position))
  }

  const MissingBadge = ({ p }) => (
    <span className={`text-xs px-1.5 py-0.5 rounded ${
      p.type === "missing" ? "bg-red-900/50 text-red-400" : "bg-yellow-900/50 text-yellow-400"
    }`}>
      {p.name} {p.type === "doubtful" ? "?" : "✕"}
    </span>
  )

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
                <span>{p.name}</span>
              </div>
            ))}
          </div>
          {homeMiss.length > 0 && (
            <div>
              <p className="text-xs text-gray-500 mb-1">Absen:</p>
              <div className="flex flex-wrap gap-1">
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
                <span>{p.name}</span>
              </div>
            ))}
          </div>
          {awayMiss.length > 0 && (
            <div>
              <p className="text-xs text-gray-500 mb-1">Absen:</p>
              <div className="flex flex-wrap gap-1">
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

  const pollRef = useRef(null)
  const elapsedRef = useRef(null)
  const taskIdRef = useRef(null)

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

  const { data: homeStats } = useQuery({
    queryKey: ["stats", match?.home_team, match?.league],
    queryFn: () => getStats({ team: match?.home_team, league: match?.league }),
    enabled: !!match,
    select: (d) => d[0],
  })

  const { data: awayStats } = useQuery({
    queryKey: ["stats", match?.away_team, match?.league],
    queryFn: () => getStats({ team: match?.away_team, league: match?.league }),
    enabled: !!match,
    select: (d) => d[0],
  })

  const { data: standings = [] } = useQuery({
    queryKey: ["standings", match?.league],
    queryFn: () => getStandings(match?.league),
    enabled: !!match,
  })

  const { data: oddsData, refetch: refetchOdds } = useQuery({
    queryKey: ["odds", id],
    queryFn: () => getMatchOdds(Number(id)),
    enabled: !!match && match?.status !== "finished",
    retry: false,
  })

  const scrapeOddsMutation = useMutation({
    mutationFn: () => scrapeMatchOdds(Number(id)),
    onSuccess: () => refetchOdds(),
  })

  // ── Backtest state ───────────────────────────────────────────────────────
  const [backtestResult, setBacktestResult] = useState(null)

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

        {match.status !== "finished" && (
          <div className="mt-6 space-y-3">
            {/* Forebet URL input */}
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

            {/* Lineup + Generate buttons */}
            <div className="flex gap-2 justify-center">
              <button
                className="btn-ghost text-sm px-4"
                onClick={() => scrapeLineupMutation.mutate()}
                disabled={scrapeLineupMutation.isPending || lineupScraping}
                title="Ambil lineup & pemain absen dari Sofascore"
              >
                {lineupScraping
                  ? "⏳ Mengambil lineup..."
                  : lineup?.sofascore_event_id
                  ? "🔄 Update Lineup"
                  : "📋 Scrape Lineup"}
              </button>
              <button
                className="btn-primary"
                onClick={() => mutation.mutate()}
                disabled={buttonDisabled}
              >
                {buttonLabel}
              </button>
            </div>
          </div>
        )}

        {/* Backtest button — hanya untuk finished match */}
        {match.status === "finished" && (
          <div className="mt-6">
            <button
              className="btn-ghost text-sm px-5 border border-yellow-700/50 text-yellow-400 hover:border-yellow-500"
              onClick={() => backtestMutation.mutate()}
              disabled={isPolling || backtestMutation.isPending}
            >
              {isPolling
                ? `🔬 Menganalisis... (${elapsed}s)`
                : backtestMutation.isPending
                ? "Mengirim..."
                : "🔬 Backtest Prediksi"}
            </button>
            <p className="text-xs text-gray-600 mt-1">
              Prediksi tanpa melihat hasil, lalu bandingkan vs skor aktual
            </p>
          </div>
        )}

        {isPolling && (
          <p className="text-yellow-400 text-xs mt-2">
            🤖 Ollama sedang menganalisis di background... otomatis update saat selesai.
          </p>
        )}
        {taskStatus === "done" && !isPolling && (
          <p className={`text-xs mt-2 ${backtestResult ? "text-yellow-400" : "text-green-400"}`}>
            {backtestResult ? `🔬 Backtest selesai — ${backtestResult.correct}/${backtestResult.evaluable} benar` : "✓ Prediksi selesai!"}
          </p>
        )}
        {(mutation.isError || backtestMutation.isError || taskStatus === "error") && (
          <p className="text-red-400 text-sm mt-2">
            Gagal: {taskError ?? mutation.error?.message ?? backtestMutation.error?.message ?? "Unknown error"}
          </p>
        )}
      </div>

      {/* Backtest result */}
      <BacktestCard result={backtestResult} />

      {/* Lineup */}
      <LineupCard homeTeam={match.home_team} awayTeam={match.away_team} lineup={lineup} />

      {/* Forebet */}
      <ForebetCard homeTeam={match.home_team} awayTeam={match.away_team} data={forebetResult} />

      {/* Stats comparison */}
      {(homeStats || awayStats) && (
        <div className="card">
          <h2 className="text-sm font-semibold text-gray-400 mb-4 uppercase tracking-wide">
            Statistik Tim
          </h2>
          <div className="flex text-xs text-gray-500 mb-2 text-center">
            <span className="w-1/3 text-right pr-3 font-semibold text-blue-400">{match.home_team}</span>
            <span className="w-1/3" />
            <span className="w-1/3 text-left pl-3 font-semibold text-purple-400">{match.away_team}</span>
          </div>
          <StatRow label="Main" home={homeStats?.matches_played} away={awayStats?.matches_played} />
          <StatRow label="Gol dicetak" home={homeStats?.goals_for} away={awayStats?.goals_for} />
          <StatRow label="Gol kebobolan" home={homeStats?.goals_against} away={awayStats?.goals_against} />
          <StatRow label="Avg gol/match" home={homeStats?.avg_goals_for} away={awayStats?.avg_goals_for} />
          <StatRow label="xG" home={homeStats?.xg} away={awayStats?.xg} />
          <StatRow label="xG/match" home={homeStats?.xg_per_match} away={awayStats?.xg_per_match} />
          <StatRow label="xGA/match" home={homeStats?.xga_per_match} away={awayStats?.xga_per_match} />
          <StatRow label="Possession%" home={homeStats?.avg_possession} away={awayStats?.avg_possession} />
          <StatRow label="Shots/match" home={homeStats?.avg_shots} away={awayStats?.avg_shots} />
          <StatRow label="On target/match" home={homeStats?.avg_shots_on_target} away={awayStats?.avg_shots_on_target} />
          <StatRow label="Corners/match" home={homeStats?.avg_corners} away={awayStats?.avg_corners} />
          <StatRow label="Form" home={homeStats?.form} away={awayStats?.form} />
          {(homeStats?.xg_last5 || awayStats?.xg_last5) && (
            <>
              <div className="py-2 border-b border-gray-800">
                <p className="text-xs text-gray-600 text-center uppercase tracking-wide">— 5 Match Terakhir —</p>
              </div>
              <StatRow label="xG/match (L5)" home={homeStats?.xg_last5} away={awayStats?.xg_last5} />
              <StatRow label="xGA/match (L5)" home={homeStats?.xga_last5} away={awayStats?.xga_last5} />
              <StatRow label="Gol/match (L5)" home={homeStats?.goals_for_last5} away={awayStats?.goals_for_last5} />
              <StatRow label="Kebobolan/match (L5)" home={homeStats?.goals_against_last5} away={awayStats?.goals_against_last5} />
            </>
          )}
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
              <div className="flex text-xs text-gray-500 mb-1">
                <span className="w-1/4"></span>
                <span className="w-1/4 text-center font-semibold text-blue-400">Home</span>
                <span className="w-1/4 text-center font-semibold text-gray-400">Draw</span>
                <span className="w-1/4 text-center font-semibold text-purple-400">Away</span>
              </div>
              {oddsData.summary.h2h && (
                <>
                  <OddsRow
                    label={`1X2 (${oddsData.summary.bookmaker_count} bk)`}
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
              {oddsData.summary.totals && (
                <OddsRow
                  label={`O/U ${oddsData.summary.totals.line}`}
                  home={`Over ${oddsData.summary.totals.over}`}
                  away={`Under ${oddsData.summary.totals.under}`}
                />
              )}
              {oddsData.summary.spreads && (
                <OddsRow
                  label={`AH ${oddsData.summary.spreads.line > 0 ? "+" : ""}${oddsData.summary.spreads.line}`}
                  home={oddsData.summary.spreads.home}
                  away={oddsData.summary.spreads.away}
                />
              )}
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
              <p className="text-xs mt-1">
                Set API key di .env lalu klik "Refresh Odds" atau tambahkan saat generate prediksi.
              </p>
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
    </div>
  )
}
