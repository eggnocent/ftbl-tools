import { useState } from "react"
import { useQuery } from "@tanstack/react-query"
import { getBacktestSummary } from "../api/client"

const LEAGUES = ["Premier League", "La Liga", "Serie A", "Bundesliga", "Ligue 1"]

const MARKET_LABELS = {
  "1x2": "1X2",
  asian_handicap: "Asian HDP",
  over_under: "Over/Under",
  btts: "BTTS",
  eu_handicap: "EU HDP",
}

function AccPct({ pct }) {
  if (pct === null || pct === undefined) return <span className="text-gray-500">—</span>
  const color = pct >= 65 ? "text-green-400" : pct >= 50 ? "text-yellow-400" : "text-red-400"
  return <span className={`font-bold ${color}`}>{pct}%</span>
}

function MarketBadge({ correct }) {
  if (correct === null || correct === undefined)
    return <span className="text-gray-600 text-xs">—</span>
  return correct ? (
    <span className="text-green-400 font-bold">✓</span>
  ) : (
    <span className="text-red-400 font-bold">✗</span>
  )
}

function MatchRow({ match }) {
  const [open, setOpen] = useState(false)

  return (
    <>
      <tr
        className="border-b border-gray-800 hover:bg-gray-800/50 cursor-pointer"
        onClick={() => setOpen((v) => !v)}
      >
        <td className="py-2 px-3 text-gray-400 text-xs whitespace-nowrap">
          {match.match_date ? new Date(match.match_date).toLocaleDateString("id-ID") : "—"}
        </td>
        <td className="py-2 px-3 text-sm">
          <span className="text-white">{match.home_team}</span>
          <span className="text-gray-500 mx-1">vs</span>
          <span className="text-white">{match.away_team}</span>
        </td>
        <td className="py-2 px-3 text-center">
          <span className="font-mono text-yellow-300 text-sm">{match.actual_score}</span>
        </td>
        <td className="py-2 px-3 text-center text-xs text-gray-400">{match.league}</td>
        <td className="py-2 px-3 text-center">
          <AccPct pct={match.accuracy_pct} />
        </td>
        <td className="py-2 px-3 text-center text-gray-500 text-xs">
          {match.correct}/{match.evaluable}
        </td>
        {/* per-market columns */}
        {["1x2", "over_under", "btts", "asian_handicap", "eu_handicap"].map((mkt) => (
          <td key={mkt} className="py-2 px-3 text-center">
            <MarketBadge correct={match.markets?.[mkt]?.correct} />
          </td>
        ))}
        <td className="py-2 px-3 text-center text-gray-600 text-xs">{open ? "▲" : "▼"}</td>
      </tr>

      {open && (
        <tr className="bg-gray-900">
          <td colSpan={12} className="px-6 py-3">
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
              {Object.entries(match.markets || {}).map(([mkt, data]) => (
                <div
                  key={mkt}
                  className={`rounded p-3 border text-xs ${
                    data.correct === true
                      ? "border-green-700 bg-green-900/20"
                      : data.correct === false
                      ? "border-red-700 bg-red-900/20"
                      : "border-gray-700 bg-gray-800/40"
                  }`}
                >
                  <div className="flex items-center justify-between mb-1">
                    <span className="text-gray-300 font-semibold">
                      {MARKET_LABELS[mkt] || mkt}
                    </span>
                    <MarketBadge correct={data.correct} />
                  </div>
                  <div className="text-white font-mono">{data.predicted}</div>
                  <div className="text-gray-500 mt-0.5">
                    Confidence: {data.confidence ? `${Math.round(data.confidence * 100)}%` : "—"}
                  </div>
                  {data.reasoning && (
                    <div className="text-gray-600 mt-1 text-[10px] leading-tight line-clamp-2">
                      {data.reasoning}
                    </div>
                  )}
                </div>
              ))}
            </div>
          </td>
        </tr>
      )}
    </>
  )
}

export default function Backtest() {
  const [league, setLeague] = useState("")

  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ["backtest-summary", league],
    queryFn: () => getBacktestSummary(league || null),
  })

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-white">Backtest Summary</h1>
          <p className="text-sm text-gray-400 mt-1">
            Evaluasi prediksi vs hasil aktual untuk semua finished matches
          </p>
        </div>

        <div className="flex items-center gap-3">
          <select
            value={league}
            onChange={(e) => setLeague(e.target.value)}
            className="bg-gray-800 border border-gray-700 rounded px-3 py-1.5 text-sm text-white"
          >
            <option value="">Semua Liga</option>
            {LEAGUES.map((l) => (
              <option key={l} value={l}>
                {l}
              </option>
            ))}
          </select>
          <button
            onClick={() => refetch()}
            className="text-xs px-3 py-1.5 rounded border border-gray-700 text-gray-400 hover:text-white hover:border-gray-500"
          >
            Refresh
          </button>
        </div>
      </div>

      {isLoading && (
        <div className="text-center text-gray-400 py-12">Menghitung backtest...</div>
      )}
      {isError && (
        <div className="text-center text-red-400 py-12">Gagal memuat data backtest.</div>
      )}

      {data && (
        <>
          {/* Summary cards */}
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-4">
            <div className="bg-gray-800 rounded-lg p-4 text-center">
              <div className="text-3xl font-black text-white">{data.total_matches}</div>
              <div className="text-xs text-gray-400 mt-1">Match Dievaluasi</div>
            </div>
            <div className="bg-gray-800 rounded-lg p-4 text-center">
              <div className="text-3xl font-black text-white">{data.total_evaluable}</div>
              <div className="text-xs text-gray-400 mt-1">Total Prediksi</div>
            </div>
            <div className="bg-gray-800 rounded-lg p-4 text-center">
              <div className="text-3xl font-black text-white">{data.total_correct}</div>
              <div className="text-xs text-gray-400 mt-1">Prediksi Benar</div>
            </div>
            <div className="bg-gray-800 rounded-lg p-4 text-center">
              <div
                className={`text-3xl font-black ${
                  data.overall_accuracy_pct >= 65
                    ? "text-green-400"
                    : data.overall_accuracy_pct >= 50
                    ? "text-yellow-400"
                    : "text-red-400"
                }`}
              >
                {data.overall_accuracy_pct !== null ? `${data.overall_accuracy_pct}%` : "—"}
              </div>
              <div className="text-xs text-gray-400 mt-1">Overall Akurasi</div>
            </div>
          </div>

          {/* Per-market breakdown */}
          {data.per_market && Object.keys(data.per_market).length > 0 && (
            <div className="bg-gray-800 rounded-lg p-4">
              <h2 className="text-sm font-semibold text-gray-300 mb-3">Akurasi per Market</h2>
              <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-3">
                {Object.entries(data.per_market).map(([mkt, stats]) => (
                  <div key={mkt} className="bg-gray-900 rounded p-3 text-center">
                    <div className="text-xs text-gray-400 mb-2">{MARKET_LABELS[mkt] || mkt}</div>
                    <AccPct pct={stats.accuracy_pct} />
                    <div className="text-[10px] text-gray-600 mt-1">
                      {stats.correct}/{stats.evaluable}
                    </div>
                    {/* Mini bar */}
                    <div className="mt-2 h-1 bg-gray-700 rounded overflow-hidden">
                      <div
                        className={`h-full rounded ${
                          stats.accuracy_pct >= 65
                            ? "bg-green-500"
                            : stats.accuracy_pct >= 50
                            ? "bg-yellow-500"
                            : "bg-red-500"
                        }`}
                        style={{ width: `${stats.accuracy_pct || 0}%` }}
                      />
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* Match-by-match table */}
          {data.matches && data.matches.length > 0 ? (
            <div className="bg-gray-800 rounded-lg overflow-hidden">
              <div className="px-4 py-3 border-b border-gray-700">
                <h2 className="text-sm font-semibold text-gray-300">
                  Detail per Match ({data.matches.length})
                </h2>
                <p className="text-xs text-gray-500 mt-0.5">Klik baris untuk lihat detail per market</p>
              </div>
              <div className="overflow-x-auto">
                <table className="w-full text-sm">
                  <thead>
                    <tr className="text-xs text-gray-500 border-b border-gray-700">
                      <th className="py-2 px-3 text-left">Tanggal</th>
                      <th className="py-2 px-3 text-left">Match</th>
                      <th className="py-2 px-3 text-center">Skor</th>
                      <th className="py-2 px-3 text-center">Liga</th>
                      <th className="py-2 px-3 text-center">Akurasi</th>
                      <th className="py-2 px-3 text-center">✓/Total</th>
                      <th className="py-2 px-3 text-center">1X2</th>
                      <th className="py-2 px-3 text-center">O/U</th>
                      <th className="py-2 px-3 text-center">BTTS</th>
                      <th className="py-2 px-3 text-center">AH</th>
                      <th className="py-2 px-3 text-center">EU</th>
                      <th className="py-2 px-3 text-center"></th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.matches.map((match) => (
                      <MatchRow key={match.match_id} match={match} />
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          ) : (
            <div className="text-center text-gray-500 py-12">
              Belum ada finished matches dengan prediksi.
              <br />
              <span className="text-xs">
                Gunakan tombol "Backtest Prediksi" di halaman Match Detail untuk men-generate prediksi
                pada finished matches.
              </span>
            </div>
          )}
        </>
      )}
    </div>
  )
}
