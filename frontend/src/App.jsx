import { BrowserRouter, Routes, Route } from "react-router-dom"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import Navbar from "./components/Navbar"
import CartDrawer from "./components/CartDrawer"
import Dashboard from "./pages/Dashboard"
import MatchDetail from "./pages/MatchDetail"
import Standings from "./pages/Standings"
import Accuracy from "./pages/Accuracy"
import Backtest from "./pages/Backtest"
import History from "./pages/History"
import { CartProvider } from "./contexts/CartContext"

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 60 * 1000,
      retry: 1,
    },
  },
})

export default function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <CartProvider>
          <div className="min-h-screen flex flex-col">
            <Navbar />
            <CartDrawer />
            <main className="flex-1 max-w-7xl mx-auto w-full px-4 py-6">
              <Routes>
                <Route path="/" element={<Dashboard />} />
                <Route path="/match/:id" element={<MatchDetail />} />
                <Route path="/standings" element={<Standings />} />
                <Route path="/accuracy" element={<Accuracy />} />
                <Route path="/backtest" element={<Backtest />} />
                <Route path="/history" element={<History />} />
              </Routes>
            </main>
          </div>
        </CartProvider>
      </BrowserRouter>
    </QueryClientProvider>
  )
}
