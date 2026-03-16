import { useState, useRef, useCallback } from "react"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { Link } from "react-router-dom"
import { getPredictionsHistory, getMatches, enqueueQueue, getQueueStatus } from "../api/client"

const DAYS_OPTIONS = [
  { label: "7 hari", value: 7 },
  { label: "14 hari", value: 14 },
  { label: "30 hari", value: 30 },
]

const MARKET_LABELS = {
  "1x2": "1X2",
  asian_handicap: "AH",
  over_under: "O/U",
  btts: "BTTS",
  eu_handicap: "EU HDP",
}

const STATUS_COLORS = {
  scheduled: "text-blue-400 bg-blue-900/30",
  finished: "text-gray-400 bg-gray-800/50",
  live: "text-yellow-400 bg-yellow-900/30",
}

function ConfBadge({ confidence }) {
  if (confidence == null) return null
  const pct = Math.round(confidence * 100)
  const color =
    pct >= 70 ? "text-green-400" : pct >= 60 ? "text-yellow-400" : "text-orange-400"
  return <span className={`text-xs font-bold ${color}`}>{pct}%</span>
}

function MatchRow({ match }) {
  const { id, home_team, away_team, match_date, league, status, home_score, away_score, best_bet, generated_at, model, prediction_count } = match

  const kickoff = match_date ? new Date(match_date) : null
  const genTime = generated_at ? new Date(generated_at) : null

  const isFinished = status === "finished"
  const scoreStr = isFinished && home_score != null ? `${home_score}–${away_score}` : null

  return (
    <Link
      to={`/match/${id}`}
      className="flex items-center gap-3 px-4 py-3 hover:bg-gray-800/60 transition-colors group"
    >
      {/* Teams + league */}
      <div className="flex-1 min-w-0">
        <p className="text-sm font-medium text-white truncate">
          {home_team}
          <span className="text-gray-500 mx-1.5">vs</span>
          {away_team}
          {scoreStr && (
            <span className="ml-2 text-xs font-bold text-gray-300 bg-gray-700 px-1.5 py-0.5 rounded">
              {scoreStr}
            </span>
          )}
        </p>
        <p className="text-xs text-gray-500 mt-0.5">
          {league}
          {kickoff && (
            <span className="ml-2">
              • {kickoff.toLocaleDateString("id-ID", { weekday: "short", day: "numeric", month: "short" })}
              {" "}
              {kickoff.toLocaleTimeString("id-ID", { hour: "2-digit", minute: "2-digit" })}
            </span>
          )}
        </p>
      </div>

      {/* Best bet */}
      <div className="flex items-center gap-2 shrink-0">
        {best_bet ? (
          <div className="text-right">
            <p className="text-xs text-gray-400">
              <span className="text-gray-500">{MARKET_LABELS[best_bet.market] ?? best_bet.market}:</span>{" "}
              <span className="text-white font-medium">{best_bet.selection}</span>
            </p>
            <div className="flex items-center justify-end gap-2 mt-0.5">
              <ConfBadge confidence={best_bet.confidence} />
              {best_bet.odds && (
                <span className="text-xs text-gray-500">@ {best_bet.odds}</span>
              )}
            </div>
          </div>
        ) : (
          <span className="text-xs text-gray-600">Belum ada best bet</span>
        )}
      </div>

      {/* Status + meta */}
      <div className="text-right shrink-0 w-28">
        <span className={`text-[10px] font-medium px-1.5 py-0.5 rounded ${STATUS_COLORS[status] ?? "text-gray-500"}`}>
          {status === "finished" ? "Selesai" : status === "live" ? "Live" : "Upcoming"}
        </span>
        <p className="text-[10px] text-gray-600 mt-1">
          {prediction_count} prediksi
          {model && <span className="ml-1">· {model.split(":")[0]}</span>}
        </p>
        {genTime && (
          <p className="text-[10px] text-gray-700">
            {genTime.toLocaleTimeString("id-ID", { hour: "2-digit", minute: "2-digit" })}
          </p>
        )}
      </div>
    </Link>
  )
}

function DateGroup({ date, count, matches, defaultOpen }) {
  const [open, setOpen] = useState(defaultOpen)

  const dateObj = new Date(date + "T00:00:00")
  const today = new Date()
  today.setHours(0, 0, 0, 0)
  const yesterday = new Date(today)
  yesterday.setDate(yesterday.getDate() - 1)

  let dateLabel
  if (dateObj.getTime() === today.getTime()) dateLabel = "Hari ini"
  else if (dateObj.getTime() === yesterday.getTime()) dateLabel = "Kemarin"
  else dateLabel = dateObj.toLocaleDateString("id-ID", { weekday: "long", day: "numeric", month: "long", year: "numeric" })

  return (
    <div className="card overflow-hidden p-0">
      <button
        onClick={() => setOpen((o) => !o)}
        className="w-full flex items-center justify-between px-4 py-3 bg-gray-800/50 hover:bg-gray-800/80 transition-colors"
      >
        <div className="flex items-center gap-3">
          <span className="text-sm font-semibold text-white">{dateLabel}</span>
          <span className="text-xs bg-gray-700 text-gray-300 px-2 py-0.5 rounded-full">{count} match</span>
        </div>
        <span className="text-gray-500 text-xs">{open ? "▲" : "▼"}</span>
      </button>

      {open && (
        <div className="divide-y divide-gray-800/60">
          {matches.map((m) => (
            <MatchRow key={m.id} match={m} />
          ))}
        </div>
      )}
    </div>
  )
}

// ─── Generate Today Button ────────────────────────────────────────────────────

function GenerateTodayButton({ onDone }) {
  const [phase, setPhase] = useState("idle") // idle | fetching | generating | done | error
  const [progress, setProgress] = useState(null) // {done, total}
  const [matchCount, setMatchCount] = useState(0)
  const [errMsg, setErrMsg] = useState("")
  const pollRef = useRef(null)

  const stopPolling = useCallback(() => {
    if (pollRef.current) {
      clearInterval(pollRef.current)
      pollRef.current = null
    }
  }, [])

  const startPolling = useCallback((total) => {
    stopPolling()
    pollRef.current = setInterval(async () => {
      try {
        const state = await getQueueStatus()
        const done = state.items?.filter((i) => i.status === "done" || i.status === "error").length ?? 0
        setProgress({ done, total: state.items?.length ?? total })
        if (!state.is_running) {
          stopPolling()
          setPhase("done")
          setTimeout(() => {
            setPhase("idle")
            setProgress(null)
            onDone()
          }, 2000)
        }
      } catch {
        stopPolling()
        setPhase("error")
        setErrMsg("Gagal polling status.")
      }
    }, 3000)
  }, [stopPolling, onDone])

  const handleClick = useCallback(async () => {
    if (phase !== "idle") return
    setPhase("fetching")
    setErrMsg("")
    try {
      const matches = await getMatches({ status: "scheduled", days_ahead: 1, days_from: 0 })
      if (!matches?.length) {
        setPhase("error")
        setErrMsg("Tidak ada match scheduled hari ini.")
        setTimeout(() => setPhase("idle"), 3000)
        return
      }
      const ids = matches.map((m) => m.id)
      setMatchCount(ids.length)
      setPhase("generating")
      const state = await enqueueQueue(ids)
      startPolling(state.items?.length ?? ids.length)
    } catch (e) {
      setPhase("error")
      setErrMsg(e?.response?.data?.detail ?? "Terjadi error.")
      setTimeout(() => setPhase("idle"), 3000)
    }
  }, [phase, startPolling])

  if (phase === "idle") {
    return (
      <button
        onClick={handleClick}
        className="flex items-center gap-2 bg-green-700 hover:bg-green-600 text-white text-sm font-medium px-4 py-2 rounded-lg transition-colors"
      >
        <span>Generate Hari Ini</span>
      </button>
    )
  }
  if (phase === "fetching") {
    return (
      <button disabled className="flex items-center gap-2 bg-gray-700 text-gray-400 text-sm font-medium px-4 py-2 rounded-lg cursor-not-allowed">
        <span className="animate-spin">⟳</span>
        <span>Mengambil match...</span>
      </button>
    )
  }
  if (phase === "generating") {
    const done = progress?.done ?? 0
    const total = progress?.total ?? matchCount
    return (
      <div className="flex items-center gap-3 bg-gray-800 px-4 py-2 rounded-lg">
        <span className="animate-spin text-green-400">⟳</span>
        <div>
          <p className="text-xs text-gray-400">Generating...</p>
          <p className="text-sm font-medium text-white">{done} / {total} selesai</p>
        </div>
        <div className="w-24 h-1.5 bg-gray-700 rounded-full overflow-hidden">
          <div
            className="h-full bg-green-500 rounded-full transition-all duration-500"
            style={{ width: total > 0 ? `${Math.round((done / total) * 100)}%` : "0%" }}
          />
        </div>
      </div>
    )
  }
  if (phase === "done") {
    return (
      <div className="flex items-center gap-2 bg-green-900/40 text-green-400 text-sm font-medium px-4 py-2 rounded-lg">
        <span>Selesai!</span>
      </div>
    )
  }
  if (phase === "error") {
    return (
      <div className="flex items-center gap-2 bg-red-900/40 text-red-400 text-sm px-4 py-2 rounded-lg max-w-xs">
        <span>{errMsg || "Error"}</span>
      </div>
    )
  }
  return null
}

// ─── Page ─────────────────────────────────────────────────────────────────────

export default function History() {
  const [days, setDays] = useState(14)
  const qc = useQueryClient()

  const { data, isLoading, isError } = useQuery({
    queryKey: ["predictions-history", days],
    queryFn: () => getPredictionsHistory(days),
  })

  const totalMatches = data?.reduce((acc, g) => acc + g.count, 0) ?? 0

  const handleGenerateDone = useCallback(() => {
    qc.invalidateQueries({ queryKey: ["predictions-history"] })
  }, [qc])

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-white">Riwayat Generate</h1>
          {!isLoading && (
            <p className="text-sm text-gray-500 mt-1">
              {totalMatches} match di-generate dalam {days} hari terakhir
            </p>
          )}
        </div>

        <div className="flex items-center gap-3">
          <GenerateTodayButton onDone={handleGenerateDone} />

          {/* Days filter */}
          <div className="flex items-center gap-1 bg-gray-800 rounded-lg p-1">
            {DAYS_OPTIONS.map((opt) => (
              <button
                key={opt.value}
                onClick={() => setDays(opt.value)}
                className={`px-3 py-1.5 rounded-md text-xs font-medium transition-colors ${
                  days === opt.value
                    ? "bg-green-600 text-white"
                    : "text-gray-400 hover:text-white"
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>
        </div>
      </div>

      {isLoading && (
        <div className="text-center text-gray-500 py-16">Memuat riwayat...</div>
      )}

      {isError && (
        <div className="text-center text-red-400 py-16">Gagal memuat data.</div>
      )}

      {!isLoading && !isError && data?.length === 0 && (
        <div className="card text-center py-16">
          <p className="text-gray-500">Belum ada prediksi yang di-generate dalam {days} hari terakhir.</p>
        </div>
      )}

      {!isLoading && data?.map((group, i) => (
        <DateGroup
          key={group.date}
          date={group.date}
          count={group.count}
          matches={group.matches}
          defaultOpen={i === 0}
        />
      ))}
    </div>
  )
}
