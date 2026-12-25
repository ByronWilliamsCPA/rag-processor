/**
 * Authentication hook for RAG Processor.
 *
 * Fetches user info from the backend and manages auth state.
 */

import { useCallback, useEffect, useRef } from 'react'
import axios from 'axios'
import { useAuthStore } from '@/store/authStore'
import { apiUrl } from '@/lib/api'
import { parseUser } from '@/lib/user'

const UNREADABLE = 'Could not check your sign-in. Reload the page.'

/** Say what happened and what to do, without status codes and library messages. */
function describeAuthFailure(err: unknown): string {
  if (!axios.isAxiosError(err)) return UNREADABLE
  if (!err.response) return 'Cannot reach the server. Check your connection, then reload the page.'

  const { status } = err.response
  if (status === 403) return 'You do not have access. Ask your operator.'
  if (status === 429) return 'Too many requests. Wait a minute, then reload the page.'
  if (status >= 500) return 'The server is not available. Reload the page in a few minutes.'
  return UNREADABLE
}

/**
 * Hook to manage authentication state.
 *
 * Automatically fetches user info on mount and provides
 * auth state and actions.
 *
 * @returns Auth state and actions
 */
export function useAuth() {
  const { user, isLoading, error, isAuthenticated, setUser, setError, logout } = useAuthStore()

  // Use ref to track abort controller for cleanup
  const abortControllerRef = useRef<AbortController | null>(null)

  const fetchUser = useCallback(async () => {
    // Abort any in-flight request
    abortControllerRef.current?.abort()
    abortControllerRef.current = new AbortController()

    try {
      const response = await axios.get<unknown>(apiUrl('/api/v1/user/me'), {
        withCredentials: true,
        signal: abortControllerRef.current.signal,
        timeout: 10000, // 10 second timeout
      })
      const currentUser = parseUser(response.data)
      setUser(currentUser)
      if (!currentUser) {
        setError(UNREADABLE)
      }
    } catch (err) {
      // Ignore abort errors from cleanup
      if (axios.isCancel(err)) {
        return
      }
      if (axios.isAxiosError(err) && err.response?.status === 401) {
        // Not authenticated - this is expected for unauthenticated users
        setUser(null)
      } else {
        setError(describeAuthFailure(err))
      }
    }
  }, [setUser, setError])

  useEffect(() => {
    fetchUser()

    return () => {
      abortControllerRef.current?.abort()
    }
  }, [fetchUser])

  return {
    user,
    isLoading,
    error,
    isAuthenticated,
    logout,
    refetch: fetchUser,
  }
}
