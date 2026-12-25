/**
 * Zustand store for authentication state.
 */

import { create } from 'zustand'
import { goTo } from '@/lib/navigation'
import type { User } from '@/types/auth'

/** Cloudflare Access serves this path on every hostname that it protects. */
const DEFAULT_LOGOUT_URL = '/cdn-cgi/access/logout'

interface AuthStore {
  // State
  user: User | null
  isLoading: boolean
  error: string | null

  // Computed
  isAuthenticated: boolean

  // Actions
  setUser: (user: User | null) => void
  setLoading: (loading: boolean) => void
  setError: (error: string | null) => void
  logout: () => void
  reset: () => void
}

const initialState = {
  user: null,
  isLoading: true, // Start loading until we check auth
  error: null,
  isAuthenticated: false,
}

export const useAuthStore = create<AuthStore>((set) => ({
  ...initialState,

  setUser: (user) =>
    set({
      user,
      isAuthenticated: user !== null,
      isLoading: false,
      error: null,
    }),

  setLoading: (isLoading) => set({ isLoading }),

  setError: (error) =>
    set({
      error,
      isLoading: false,
    }),

  logout: () => {
    set({ ...initialState, isLoading: false })

    // Clearing the store alone leaves the Access session alive, and the next page
    // load would sign the same person in again.
    goTo(import.meta.env.VITE_CLOUDFLARE_LOGOUT_URL || DEFAULT_LOGOUT_URL)
  },

  reset: () => set(initialState),
}))
