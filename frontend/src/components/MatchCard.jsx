import { Link } from "react-router-dom"
import { useMutation, useQueryClient } from "@tanstack/react-query"
import { predictMatch } from "../api/client"
import PredictionBadge from "./PredictionBadge"
import { useCart } from "../contexts/CartContext"

function formatDate(iso) {
  if (!iso) return "TBA"
  const d = new Date(iso)
  return d.toLocaleDateString("id-ID", {
    weekday: "short",
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  })
}

export default function MatchCard({ match }) {
  const qc = useQueryClient()
  const { cartIds, toggleCart, isGenerating, setIsDrawerOpen } = useCart()
  const isInCart = cartIds.has(match.id)
  const hasPredictions = match.predictions?.length > 0

  const mutation = useMutation({
    mutationFn: () => predictMatch(match.id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["matches"] }),
  })

  const predMap = {}
  match.predictions?.forEach((p) => {
    predMap[p.type] = p
  })

  return (
    <div className="card hover:border-gray-700 transition-colors">
      {/* Header */}
      <div className="flex items-start justify-between mb-3">
        <div>
          <span className="badge bg-gray-800 text-gray-400 mb-1">{match.league}</span>
          <p className="text-xs text-gray-500 mt-1">{formatDate(match.match_date)}</p>
        </div>
        <div className="flex items-center gap-2">
          <button
            onClick={(e) => {
              e.preventDefault()
              toggleCart(match)
              if (!isInCart) setIsDrawerOpen(true)
            }}
            disabled={isGenerating}
            className={`w-7 h-7 rounded-full flex items-center justify-center text-sm font-bold transition-all border ${
              isInCart
                ? "text-green-400 bg-green-900/40 border-green-600 scale-110"
                : "text-gray-400 bg-gray-800 border-gray-600 hover:border-green-600 hover:text-green-400"
            } disabled:opacity-40`}
            title={isInCart ? "Hapus dari keranjang" : match.status === "finished" ? "Tambah ke backtest" : "Tambah ke keranjang"}
          >
            {isInCart ? "✓" : "+"}
          </button>
          <span
            className={`badge ${
              match.status === "finished"
                ? "bg-gray-800 text-gray-400"
                : "bg-green-900 text-green-400"
            }`}
          >
            {match.status === "finished" ? "Selesai" : "Upcoming"}
          </span>
        </div>
      </div>

      {/* Teams */}
      <div className="flex items-center justify-between mb-4">
        <span className="font-semibold text-white flex-1">{match.home_team}</span>
        {match.status === "finished" ? (
          <span className="text-xl font-bold text-gray-300 px-4">
            {match.home_score} – {match.away_score}
          </span>
        ) : (
          <span className="text-gray-500 px-4 text-sm">vs</span>
        )}
        <span className="font-semibold text-white flex-1 text-right">{match.away_team}</span>
      </div>

      {/* Predictions row */}
      {hasPredictions && (
        <div className="flex flex-wrap gap-3 mb-4 pb-4 border-b border-gray-800">
          {["1x2", "asian_handicap", "over_under", "btts", "eu_handicap"].map((type) =>
            predMap[type] ? (
              <PredictionBadge
                key={type}
                type={type}
                prediction={
                  type === "1x2"
                    ? { prediction: predMap[type].value?.split(" ")[0] }
                    : type === "over_under"
                    ? {
                        prediction: predMap[type].value?.split(" ")[0],
                        line: predMap[type].value?.split(" ")[1],
                      }
                    : type === "btts"
                    ? { prediction: predMap[type].value }
                    : {
                        side: predMap[type].value?.split(" ")[0],
                        line: predMap[type].value?.split(" ")[1],
                      }
                }
              />
            ) : null
          )}
        </div>
      )}

      {/* Actions */}
      <div className="flex items-center gap-2">
        <Link to={`/match/${match.id}`} className="btn-ghost flex-1 text-center">
          Lihat Detail
        </Link>
        {match.status !== "finished" && (
          <button
            className="btn-primary flex-1"
            onClick={() => mutation.mutate()}
            disabled={mutation.isPending}
          >
            {mutation.isPending
              ? "Memproses..."
              : hasPredictions
              ? "Re-prediksi"
              : "Generate Prediksi"}
          </button>
        )}
      </div>

      {mutation.isError && (
        <p className="text-red-400 text-xs mt-2">
          Gagal: {mutation.error?.response?.data?.detail ?? "Unknown error"}
        </p>
      )}
    </div>
  )
}
