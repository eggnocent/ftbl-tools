import { createContext, useContext, useState, useEffect, useRef, useCallback } from "react"
import { useQueryClient } from "@tanstack/react-query"
import { enqueueQueue, getQueueStatus, clearQueueApi } from "../api/client"

const CartContext = createContext(null)

export function CartProvider({ children }) {
  const [cartItems, setCartItems] = useState([])  // [{id, home_team, away_team, league, match_date}]
  const [isDrawerOpen, setIsDrawerOpen] = useState(false)
  const [queueState, setQueueState] = useState(null)
  const [isGenerating, setIsGenerating] = useState(false)
  const pollRef = useRef(null)
  const qc = useQueryClient()

  const cartIds = new Set(cartItems.map((i) => i.id))

  const toggleCart = useCallback((match) => {
    setCartItems((prev) => {
      const exists = prev.some((i) => i.id === match.id)
      if (exists) return prev.filter((i) => i.id !== match.id)
      return [
        ...prev,
        {
          id: match.id,
          home_team: match.home_team,
          away_team: match.away_team,
          league: match.league,
          match_date: match.match_date,
          status: match.status,
        },
      ]
    })
  }, [])

  const removeFromCart = useCallback((id) => {
    setCartItems((prev) => prev.filter((i) => i.id !== id))
  }, [])

  const clearCart = useCallback(() => setCartItems([]), [])

  const stopPolling = useCallback(() => {
    if (pollRef.current) {
      clearInterval(pollRef.current)
      pollRef.current = null
    }
  }, [])

  const startPolling = useCallback(() => {
    stopPolling()
    pollRef.current = setInterval(async () => {
      try {
        const state = await getQueueStatus()
        setQueueState(state)
        if (!state.is_running) {
          stopPolling()
          setIsGenerating(false)
          qc.invalidateQueries({ queryKey: ["matches"] })
        }
      } catch (e) {
        console.error("[Cart] Queue poll error:", e)
      }
    }, 3000)
  }, [stopPolling, qc])

  const generateCart = useCallback(async () => {
    if (cartItems.length === 0) return
    setIsGenerating(true)
    try {
      const state = await enqueueQueue(cartItems.map((i) => i.id))
      setQueueState(state)
      startPolling()
    } catch (e) {
      console.error("[Cart] Enqueue error:", e)
      setIsGenerating(false)
    }
  }, [cartItems, startPolling])

  const handleClearAll = useCallback(async () => {
    try {
      await clearQueueApi()
    } catch {}
    stopPolling()
    setQueueState(null)
    setIsGenerating(false)
    clearCart()
  }, [stopPolling, clearCart])

  useEffect(() => () => stopPolling(), [stopPolling])

  return (
    <CartContext.Provider
      value={{
        cartItems,
        cartIds,
        isDrawerOpen,
        setIsDrawerOpen,
        queueState,
        isGenerating,
        toggleCart,
        removeFromCart,
        clearCart,
        generateCart,
        handleClearAll,
      }}
    >
      {children}
    </CartContext.Provider>
  )
}

export function useCart() {
  return useContext(CartContext)
}
