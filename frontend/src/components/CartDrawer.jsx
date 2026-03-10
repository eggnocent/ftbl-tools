import { Link } from "react-router-dom"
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

function StatusIcon({ status }) {
  if (status === "waiting")
    return <span className="text-gray-400 text-xs font-medium px-2 py-0.5 bg-gray-800 rounded-full">Menunggu</span>
  if (status === "processing")
    return (
      <span className="flex items-center gap-1.5 text-yellow-400 text-xs font-medium px-2 py-0.5 bg-yellow-900/30 rounded-full border border-yellow-700/40">
        <span className="inline-block w-1.5 h-1.5 rounded-full bg-yellow-400 animate-pulse" />
        Diproses
      </span>
    )
  if (status === "done")
    return <span className="text-green-400 text-xs font-medium px-2 py-0.5 bg-green-900/30 rounded-full border border-green-700/40">✓ Selesai</span>
  if (status === "error")
    return <span className="text-red-400 text-xs font-medium px-2 py-0.5 bg-red-900/30 rounded-full border border-red-700/40">✗ Error</span>
  return null
}

function QueueProgress({ queueState }) {
  const { total, done, error_count, waiting } = queueState
  const finished = done + error_count
  const pct = total > 0 ? Math.round((finished / total) * 100) : 0

  return (
    <div className="px-4 py-3 bg-gray-800/60 border-b border-gray-700">
      <div className="flex items-center justify-between mb-2">
        <span className="text-xs text-gray-400">Progress Queue</span>
        <span className="text-xs font-semibold text-white">{finished}/{total} selesai</span>
      </div>
      <div className="w-full bg-gray-700 rounded-full h-1.5">
        <div
          className="bg-green-500 h-1.5 rounded-full transition-all duration-500"
          style={{ width: `${pct}%` }}
        />
      </div>
      <div className="flex gap-3 mt-2 text-xs text-gray-500">
        {waiting > 0 && <span>{waiting} menunggu</span>}
        {queueState.items?.some((i) => i.status === "processing") && (
          <span className="text-yellow-400">1 sedang diproses</span>
        )}
        {done > 0 && <span className="text-green-400">{done} berhasil</span>}
        {error_count > 0 && <span className="text-red-400">{error_count} error</span>}
      </div>
    </div>
  )
}

export default function CartDrawer() {
  const {
    cartItems,
    cartIds,
    isDrawerOpen,
    setIsDrawerOpen,
    queueState,
    isGenerating,
    removeFromCart,
    generateCart,
    handleClearAll,
  } = useCart()

  const isRunning = isGenerating || queueState?.is_running
  const backtestCount = cartItems.filter((i) => i.status === "finished").length
  const upcomingCount = cartItems.length - backtestCount

  // Merge cart items dengan queue status
  const getQueueItem = (id) =>
    queueState?.items?.find((q) => q.match_id === id) ?? null

  // Semua match yang ditampilkan: cart items + done items yang sudah tidak di cart
  const allItems = cartItems.map((item) => ({
    ...item,
    queueItem: getQueueItem(item.id),
  }))

  return (
    <>
      {/* Backdrop */}
      {isDrawerOpen && (
        <div
          className="fixed inset-0 bg-black/50 z-40 transition-opacity"
          onClick={() => setIsDrawerOpen(false)}
        />
      )}

      {/* Drawer */}
      <div
        className={`fixed top-0 right-0 h-full w-80 bg-gray-900 border-l border-gray-700 z-50 flex flex-col shadow-2xl transition-transform duration-300 ${
          isDrawerOpen ? "translate-x-0" : "translate-x-full"
        }`}
      >
        {/* Header */}
        <div className="flex items-center justify-between px-4 py-3 border-b border-gray-700">
          <div>
            <h2 className="font-semibold text-white text-sm">
              Keranjang Prediksi
            </h2>
            <p className="text-xs text-gray-400 mt-0.5">
              {cartItems.length} match
              {backtestCount > 0 && upcomingCount > 0
                ? ` · ${upcomingCount} predict, ${backtestCount} backtest`
                : backtestCount > 0
                ? ` · ${backtestCount} backtest`
                : ""
              }
            </p>
          </div>
          <button
            onClick={() => setIsDrawerOpen(false)}
            className="text-gray-400 hover:text-white transition-colors p-1"
          >
            ✕
          </button>
        </div>

        {/* Queue progress (hanya saat generating) */}
        {isRunning && queueState && <QueueProgress queueState={queueState} />}

        {/* Match list */}
        <div className="flex-1 overflow-y-auto py-2">
          {allItems.length === 0 && (
            <div className="text-center text-gray-500 py-16 px-4">
              <p className="text-3xl mb-3">🛒</p>
              <p className="text-sm">Keranjang kosong</p>
              <p className="text-xs mt-1 text-gray-600">
                Klik "+" di match card untuk menambahkan
              </p>
            </div>
          )}

          {allItems.map(({ id, home_team, away_team, league, match_date, queueItem }) => (
            <div
              key={id}
              className={`mx-3 mb-2 p-3 rounded-lg border transition-colors ${
                queueItem?.status === "processing"
                  ? "bg-yellow-900/10 border-yellow-700/30"
                  : queueItem?.status === "done"
                  ? "bg-green-900/10 border-green-700/30"
                  : queueItem?.status === "error"
                  ? "bg-red-900/10 border-red-700/30"
                  : "bg-gray-800 border-gray-700"
              }`}
            >
              {/* League + status */}
              <div className="flex items-center justify-between mb-1.5">
                <span className="text-xs text-gray-500 truncate mr-2">{league}</span>
                {queueItem ? (
                  <StatusIcon status={queueItem.status} />
                ) : (
                  !isRunning && (
                    <button
                      onClick={() => removeFromCart(id)}
                      className="text-xs text-gray-600 hover:text-red-400 transition-colors"
                    >
                      ✕
                    </button>
                  )
                )}
              </div>

              {/* Teams */}
              <div className="text-sm">
                <span className="text-white font-medium">{home_team}</span>
                <span className="text-gray-500 mx-1.5 text-xs">vs</span>
                <span className="text-white font-medium">{away_team}</span>
              </div>

              {/* Date */}
              <p className="text-xs text-gray-500 mt-1">{formatDate(match_date)}</p>

              {/* Detail link */}
              {!isRunning && (
                <Link
                  to={`/match/${id}`}
                  onClick={() => setIsDrawerOpen(false)}
                  className="inline-block mt-2 text-xs text-blue-400 hover:text-blue-300 transition-colors"
                >
                  → Lihat Detail
                </Link>
              )}

              {/* Error message */}
              {queueItem?.error && (
                <p className="text-xs text-red-400 mt-1.5 truncate" title={queueItem.error}>
                  {queueItem.error}
                </p>
              )}

              {/* Timing */}
              {queueItem?.status === "processing" && queueItem.started_at && (
                <p className="text-xs text-yellow-500/70 mt-1">
                  Mulai: {new Date(queueItem.started_at).toLocaleTimeString("id-ID")}
                </p>
              )}
            </div>
          ))}
        </div>

        {/* Footer actions */}
        <div className="border-t border-gray-700 p-4 space-y-2">
          {!isRunning ? (
            <>
              <button
                onClick={generateCart}
                disabled={cartItems.length === 0}
                className="w-full btn-primary py-2.5 text-sm font-semibold disabled:opacity-50 disabled:cursor-not-allowed"
              >
                {backtestCount > 0 && upcomingCount === 0
                ? `🧪 Run Backtest (${backtestCount} match)`
                : backtestCount > 0
                ? `⚡ Generate + Backtest (${cartItems.length})`
                : `⚡ Generate This Cart (${cartItems.length} match)`
              }
              </button>
              {cartItems.length > 0 && (
                <button
                  onClick={handleClearAll}
                  className="w-full text-xs text-gray-500 hover:text-red-400 transition-colors py-1"
                >
                  Hapus Semua
                </button>
              )}
            </>
          ) : (
            <>
              <div className="text-center text-sm text-gray-300 py-1">
                {queueState?.is_running ? (
                  <span className="text-yellow-400">Memproses antrian...</span>
                ) : (
                  <span className="text-green-400">✓ Semua selesai!</span>
                )}
              </div>
              {!queueState?.is_running && (
                <button
                  onClick={handleClearAll}
                  className="w-full btn-ghost py-2 text-sm"
                >
                  Tutup &amp; Reset
                </button>
              )}
            </>
          )}
        </div>
      </div>
    </>
  )
}
