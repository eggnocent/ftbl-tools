import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query"
import api from "../api/client"

const getAccuracyStats = () => api.get("/accuracy/stats").then((r) => r.data)
const getCalibration = () => api.get("/accuracy/calibration").then((r) => r.data)
const getSchedulerStatus = () => api.get("/scheduler/status").then((r) => r.data)
const runSchedulerJob = (jobId) => api.post(`/scheduler/run/${jobId}`).then((r) => r.data)

const TYPE_LABELS = {
  "1x2": "1X2",
  asian_handicap: "Asian Handicap",
  over_under: "Over / Under",
  btts: "BTTS",
  eu_handicap: "EU Handicap",
}

const JOB_LABELS = {
  scrape_fixtures: "Scrape Fixtures",
  scrape_standings: "Scrape Standings",
  scrape_fbref_stats: "Scrape FBref Stats",
  auto_predict: "Auto Predict",
  check_accuracy: "Check Accuracy",
}

function AccuracyRing({ pct }) {
  const color =
    pct >= 65 ? "text-green-400" : pct >= 50 ? "text-yellow-400" : "text-red-400"
  return (
    <div className={`text-5xl font-black ${color}`}>
      {pct !== null ? `${pct}%` : "—"}
    </div>
  )
}

function AccuracyRow({ label, data }) {
  const pct = data?.accuracy != null ? Math.round(data.accuracy * 100) : null
  const barColor =
    pct >= 65 ? "bg-green-500" : pct >= 50 ? "bg-yellow-500" : "bg-red-500"

  return (
    <tr className="border-t border-gray-800 hover:bg-gray-800/40">
      <td className="px-4 py-3 text-gray-200 font-medium">{label}</td>
      <td className="px-4 py-3 text-gray-400 text-center">{data?.total ?? 0}</td>
      <td className="px-4 py-3 text-green-400 text-center">{data?.correct ?? 0}</td>
      <td className="px-4 py-3 w-48">
        {pct !== null ? (
          <div className="flex items-center gap-2">
            <div className="flex-1 h-1.5 bg-gray-700 rounded-full overflow-hidden">
              <div className={`h-full rounded-full ${barColor}`} style={{ width: `${pct}%` }} />
            </div>
            <span className="text-xs text-gray-300 w-10 text-right">{pct}%</span>
          </div>
        ) : (
          <span className="text-gray-600 text-xs">Belum ada data</span>
        )}
      </td>
    </tr>
  )
}

function CalibrationBuckets({ buckets }) {
  if (!buckets?.length) return null
  const hasData = buckets.some((b) => b.total > 0)
  if (!hasData) return <p className="text-gray-500 text-sm text-center py-4">Belum ada data cukup untuk kalibrasi.</p>

  return (
    <table className="w-full text-sm">
      <thead>
        <tr className="bg-gray-800 text-xs text-gray-400 uppercase">
          <th className="px-4 py-2 text-left">Confidence</th>
          <th className="px-4 py-2 text-center">Diharapkan</th>
          <th className="px-4 py-2 text-center">Aktual</th>
          <th className="px-4 py-2 text-center">n</th>
          <th className="px-4 py-2 text-left">Gap</th>
        </tr>
      </thead>
      <tbody>
        {buckets.map((b) => {
          const gapColor =
            b.gap === null ? "text-gray-600"
            : b.gap >= -0.03 ? "text-green-400"
            : b.gap >= -0.10 ? "text-yellow-400"
            : "text-red-400"
          const gapLabel =
            b.gap === null ? "—"
            : b.gap >= -0.03 ? `${b.gap > 0 ? "+" : ""}${Math.round(b.gap * 100)}% ✓`
            : `${Math.round(b.gap * 100)}% overconfident`
          return (
            <tr key={b.range} className="border-t border-gray-800 hover:bg-gray-800/40">
              <td className="px-4 py-3 font-medium text-gray-200">{b.range}</td>
              <td className="px-4 py-3 text-center text-gray-400">{Math.round(b.expected * 100)}%</td>
              <td className="px-4 py-3 text-center text-white">
                {b.actual !== null ? `${Math.round(b.actual * 100)}%` : "—"}
              </td>
              <td className="px-4 py-3 text-center text-gray-500">{b.total}</td>
              <td className={`px-4 py-3 text-sm ${gapColor}`}>{b.total > 0 ? gapLabel : "—"}</td>
            </tr>
          )
        })}
      </tbody>
    </table>
  )
}

function MarketCalibration({ perMarket }) {
  const TYPE_LABELS = {
    "1x2": "1X2", asian_handicap: "Asian HDP", over_under: "O/U",
    btts: "BTTS", eu_handicap: "EU HDP",
  }
  if (!perMarket) return null
  return (
    <table className="w-full text-sm">
      <thead>
        <tr className="bg-gray-800 text-xs text-gray-400 uppercase">
          <th className="px-4 py-2 text-left">Market</th>
          <th className="px-4 py-2 text-center">n</th>
          <th className="px-4 py-2 text-center">Avg Conf</th>
          <th className="px-4 py-2 text-center">Aktual</th>
          <th className="px-4 py-2 text-left">Gap</th>
        </tr>
      </thead>
      <tbody>
        {Object.entries(perMarket).map(([mkt, d]) => {
          const gap = d.calibration_gap
          const gapColor =
            gap === null ? "text-gray-600"
            : gap >= -0.03 ? "text-green-400"
            : gap >= -0.10 ? "text-yellow-400"
            : "text-red-400"
          return (
            <tr key={mkt} className="border-t border-gray-800 hover:bg-gray-800/40">
              <td className="px-4 py-3 font-medium text-gray-200">{TYPE_LABELS[mkt] ?? mkt}</td>
              <td className="px-4 py-3 text-center text-gray-400">{d.total}</td>
              <td className="px-4 py-3 text-center text-gray-300">
                {d.avg_confidence !== null ? `${Math.round(d.avg_confidence * 100)}%` : "—"}
              </td>
              <td className="px-4 py-3 text-center text-white">
                {d.actual_accuracy !== null ? `${Math.round(d.actual_accuracy * 100)}%` : "—"}
              </td>
              <td className={`px-4 py-3 text-sm ${gapColor}`}>
                {gap !== null && d.total > 0
                  ? `${gap > 0 ? "+" : ""}${Math.round(gap * 100)}%`
                  : "—"}
              </td>
            </tr>
          )
        })}
      </tbody>
    </table>
  )
}

export default function Accuracy() {
  const qc = useQueryClient()

  const { data: stats, isLoading } = useQuery({
    queryKey: ["accuracy-stats"],
    queryFn: getAccuracyStats,
    refetchInterval: 30000,
  })

  const { data: calibration } = useQuery({
    queryKey: ["accuracy-calibration"],
    queryFn: getCalibration,
    refetchInterval: 60000,
  })

  const { data: scheduler } = useQuery({
    queryKey: ["scheduler-status"],
    queryFn: getSchedulerStatus,
    refetchInterval: 10000,
  })

  const runJob = useMutation({
    mutationFn: runSchedulerJob,
    onSuccess: () => {
      setTimeout(() => {
        qc.invalidateQueries({ queryKey: ["accuracy-stats"] })
        qc.invalidateQueries({ queryKey: ["scheduler-status"] })
      }, 2000)
    },
  })

  const overallPct =
    stats?.overall?.accuracy !== null && stats?.overall?.accuracy !== undefined
      ? Math.round(stats.overall.accuracy * 100)
      : null

  if (isLoading) {
    return <div className="text-center text-gray-500 py-16">Memuat data akurasi...</div>
  }

  return (
    <div className="space-y-6">
      <h1 className="text-2xl font-bold text-white">Akurasi & Scheduler</h1>

      {/* Overall accuracy */}
      <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
        <div className="card text-center">
          <p className="text-xs text-gray-400 uppercase tracking-wide mb-2">Akurasi Keseluruhan</p>
          <AccuracyRing pct={overallPct} />
          <p className="text-gray-500 text-sm mt-2">
            {stats?.overall?.correct ?? 0} / {stats?.overall?.total ?? 0} prediksi benar
          </p>
        </div>

        <div className="card text-center">
          <p className="text-xs text-gray-400 uppercase tracking-wide mb-2">Total Prediksi Dicek</p>
          <div className="text-5xl font-black text-white">{stats?.overall?.total ?? 0}</div>
          <p className="text-gray-500 text-sm mt-2">dari semua tipe & liga</p>
        </div>

        <div className="card text-center">
          <p className="text-xs text-gray-400 uppercase tracking-wide mb-2">Scheduler</p>
          <div className={`text-2xl font-bold ${scheduler?.running ? "text-green-400" : "text-red-400"}`}>
            {scheduler?.running ? "● Running" : "● Stopped"}
          </div>
          <p className="text-gray-500 text-sm mt-2">
            {scheduler?.jobs?.length ?? 0} jobs terdaftar
          </p>
        </div>
      </div>

      {/* Per type accuracy */}
      <div className="card overflow-hidden p-0">
        <div className="px-4 py-3 border-b border-gray-800">
          <h2 className="text-sm font-semibold text-gray-400 uppercase tracking-wide">
            Akurasi per Tipe Prediksi
          </h2>
        </div>
        <table className="w-full text-sm">
          <thead>
            <tr className="bg-gray-800 text-xs text-gray-400 uppercase">
              <th className="px-4 py-2 text-left">Tipe</th>
              <th className="px-4 py-2 text-center">Total</th>
              <th className="px-4 py-2 text-center">Benar</th>
              <th className="px-4 py-2 text-left">Akurasi</th>
            </tr>
          </thead>
          <tbody>
            {Object.entries(TYPE_LABELS).map(([key, label]) => (
              <AccuracyRow key={key} label={label} data={stats?.per_type?.[key]} />
            ))}
          </tbody>
        </table>
      </div>

      {/* Calibration analysis */}
      <div className="card overflow-hidden p-0">
        <div className="px-4 py-3 border-b border-gray-800">
          <h2 className="text-sm font-semibold text-gray-400 uppercase tracking-wide">
            Kalibrasi Kepercayaan Diri
          </h2>
          <p className="text-xs text-gray-600 mt-0.5">
            Gap negatif = model terlalu percaya diri (overconfident). Idealnya gap mendekati 0%.
          </p>
        </div>
        <CalibrationBuckets buckets={calibration?.buckets} />
      </div>

      {/* Per-market calibration gap */}
      <div className="card overflow-hidden p-0">
        <div className="px-4 py-3 border-b border-gray-800">
          <h2 className="text-sm font-semibold text-gray-400 uppercase tracking-wide">
            Kalibrasi per Market
          </h2>
        </div>
        <MarketCalibration perMarket={calibration?.per_market} />
      </div>

      {/* Per league accuracy */}
      {stats?.per_league && Object.keys(stats.per_league).length > 0 && (
        <div className="card overflow-hidden p-0">
          <div className="px-4 py-3 border-b border-gray-800">
            <h2 className="text-sm font-semibold text-gray-400 uppercase tracking-wide">
              Akurasi per Liga
            </h2>
          </div>
          <table className="w-full text-sm">
            <thead>
              <tr className="bg-gray-800 text-xs text-gray-400 uppercase">
                <th className="px-4 py-2 text-left">Liga</th>
                <th className="px-4 py-2 text-center">Total</th>
                <th className="px-4 py-2 text-center">Benar</th>
                <th className="px-4 py-2 text-left">Akurasi</th>
              </tr>
            </thead>
            <tbody>
              {Object.entries(stats.per_league).map(([league, data]) => (
                <AccuracyRow key={league} label={league} data={data} />
              ))}
            </tbody>
          </table>
        </div>
      )}

      {/* Scheduler jobs */}
      <div className="card">
        <h2 className="text-sm font-semibold text-gray-400 uppercase tracking-wide mb-4">
          Scheduler Jobs
        </h2>
        <div className="space-y-3">
          {scheduler?.jobs?.map((job) => (
            <div
              key={job.id}
              className="flex items-center justify-between border border-gray-800 rounded-lg px-4 py-3"
            >
              <div>
                <p className="text-sm font-medium text-white">{JOB_LABELS[job.id] ?? job.name}</p>
                <p className="text-xs text-gray-500 mt-0.5">
                  Next run:{" "}
                  {job.next_run
                    ? new Date(job.next_run).toLocaleString("id-ID")
                    : "—"}{" "}
                  {job.last_run && (
                    <span className="ml-2 text-gray-600">
                      • Last: {new Date(job.last_run).toLocaleString("id-ID")}
                    </span>
                  )}
                </p>
              </div>
              <button
                className="btn-ghost text-xs px-3 py-1.5"
                onClick={() => runJob.mutate(job.id)}
                disabled={runJob.isPending}
              >
                ▶ Run Now
              </button>
            </div>
          ))}

          {(!scheduler?.jobs || scheduler.jobs.length === 0) && (
            <p className="text-gray-500 text-sm text-center py-4">
              Tidak ada jobs. Pastikan backend berjalan.
            </p>
          )}
        </div>
      </div>

      {/* Recent predictions */}
      {stats?.recent?.length > 0 && (
        <div className="card overflow-hidden p-0">
          <div className="px-4 py-3 border-b border-gray-800">
            <h2 className="text-sm font-semibold text-gray-400 uppercase tracking-wide">
              Prediksi Terbaru (sudah dicek)
            </h2>
          </div>
          <div className="divide-y divide-gray-800">
            {stats.recent.map((r, i) => (
              <div key={i} className="flex items-center px-4 py-3 gap-4">
                <span
                  className={`text-lg ${r.was_correct ? "text-green-400" : "text-red-400"}`}
                >
                  {r.was_correct ? "✓" : "✗"}
                </span>
                <div className="flex-1 min-w-0">
                  <p className="text-sm font-medium text-white truncate">{r.match}</p>
                  <p className="text-xs text-gray-500">
                    {r.league} • {TYPE_LABELS[r.prediction_type] ?? r.prediction_type}:{" "}
                    <span className="text-gray-300">{r.prediction_value}</span>
                    {r.actual_score && (
                      <span className="ml-2 text-gray-600">skor: {r.actual_score}</span>
                    )}
                  </p>
                </div>
                <span className="text-xs text-gray-500 shrink-0">
                  {r.confidence ? `${Math.round(r.confidence * 100)}%` : "—"}
                </span>
              </div>
            ))}
          </div>
        </div>
      )}

    </div>
  )
}
