import { Link, useLocation } from "react-router-dom"
import { checkOllamaHealth } from "../api/client"
import { useQuery } from "@tanstack/react-query"
import { useCart } from "../contexts/CartContext"

export default function Navbar() {
  const location = useLocation()
  const { cartItems, isDrawerOpen, setIsDrawerOpen, isGenerating } = useCart()
  const cartCount = cartItems.length

  const { data: ollamaStatus } = useQuery({
    queryKey: ["ollama-health"],
    queryFn: checkOllamaHealth,
    refetchInterval: 30000,
    retry: false,
  })

  return (
    <nav className="bg-gray-900 border-b border-gray-800 sticky top-0 z-50">
      <div className="max-w-7xl mx-auto px-4 h-14 flex items-center justify-between">
        <Link to="/" className="flex items-center gap-2 font-bold text-lg text-white">
          <span className="text-2xl">⚽</span>
          <span>Football Predictor</span>
        </Link>

        <div className="flex items-center gap-6">
          <Link
            to="/"
            className={`text-sm font-medium transition-colors ${
              location.pathname === "/"
                ? "text-green-400"
                : "text-gray-400 hover:text-white"
            }`}
          >
            Dashboard
          </Link>
          <Link
            to="/standings"
            className={`text-sm font-medium transition-colors ${
              location.pathname === "/standings"
                ? "text-green-400"
                : "text-gray-400 hover:text-white"
            }`}
          >
            Klasemen
          </Link>
          <Link
            to="/accuracy"
            className={`text-sm font-medium transition-colors ${
              location.pathname === "/accuracy"
                ? "text-green-400"
                : "text-gray-400 hover:text-white"
            }`}
          >
            Akurasi
          </Link>
          <Link
            to="/backtest"
            className={`text-sm font-medium transition-colors ${
              location.pathname === "/backtest"
                ? "text-green-400"
                : "text-gray-400 hover:text-white"
            }`}
          >
            Backtest
          </Link>
          <Link
            to="/history"
            className={`text-sm font-medium transition-colors ${
              location.pathname === "/history"
                ? "text-green-400"
                : "text-gray-400 hover:text-white"
            }`}
          >
            Riwayat
          </Link>

          {/* Ollama status indicator */}
          <div className="flex items-center gap-1.5 text-xs">
            <span
              className={`w-2 h-2 rounded-full ${
                ollamaStatus?.connected ? "bg-green-500" : "bg-red-500"
              }`}
            />
            <span className="text-gray-400">
              {ollamaStatus?.connected
                ? ollamaStatus.model_available
                  ? "Ollama OK"
                  : "Model missing"
                : "Ollama offline"}
            </span>
          </div>

          {/* Cart icon */}
          <button
            onClick={() => setIsDrawerOpen(!isDrawerOpen)}
            className="relative p-1.5 rounded-lg text-gray-400 hover:text-white hover:bg-gray-800 transition-colors"
            title="Keranjang prediksi"
          >
            <svg
              xmlns="http://www.w3.org/2000/svg"
              className="w-5 h-5"
              fill="none"
              viewBox="0 0 24 24"
              stroke="currentColor"
              strokeWidth={2}
            >
              <path
                strokeLinecap="round"
                strokeLinejoin="round"
                d="M3 3h2l.4 2M7 13h10l4-8H5.4M7 13L5.4 5M7 13l-2.293 2.293c-.63.63-.184 1.707.707 1.707H17m0 0a2 2 0 100 4 2 2 0 000-4zm-8 2a2 2 0 11-4 0 2 2 0 014 0z"
              />
            </svg>
            {cartCount > 0 && (
              <span
                className={`absolute -top-1 -right-1 min-w-[18px] h-[18px] px-1 rounded-full text-[10px] font-bold flex items-center justify-center leading-none ${
                  isGenerating
                    ? "bg-yellow-500 text-black animate-pulse"
                    : "bg-green-500 text-black"
                }`}
              >
                {cartCount}
              </span>
            )}
          </button>
        </div>
      </div>
    </nav>
  )
}
