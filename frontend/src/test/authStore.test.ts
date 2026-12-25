import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { goTo } from '@/lib/navigation'
import { useAuthStore } from '@/store/authStore'

vi.mock('@/lib/navigation')

describe('authStore logout', () => {
  beforeEach(() => {
    vi.mocked(goTo).mockClear()
    useAuthStore.getState().setUser({ email: 'ada@example.com', user_id: null, groups: [] })
  })

  afterEach(() => {
    vi.unstubAllEnvs()
  })

  it('clears the user and ends the Cloudflare Access session', () => {
    useAuthStore.getState().logout()

    expect(useAuthStore.getState().isAuthenticated).toBe(false)
    expect(useAuthStore.getState().user).toBeNull()
    expect(goTo).toHaveBeenCalledExactlyOnceWith('/cdn-cgi/access/logout')
  })

  it('uses the configured logout URL instead when there is one', () => {
    vi.stubEnv('VITE_CLOUDFLARE_LOGOUT_URL', 'https://team.example.com/logout')
    useAuthStore.getState().logout()

    expect(goTo).toHaveBeenCalledExactlyOnceWith('https://team.example.com/logout')
  })
})
