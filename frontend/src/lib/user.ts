import type { User } from '@/types/auth'

/**
 * Read the /user/me answer, or return null when it is not a user.
 *
 * A misrouted request is answered with an HTML page and status 200, so the
 * status code alone does not prove that anyone is signed in.
 */
export function parseUser(data: unknown): User | null {
  if (typeof data !== 'object' || data === null) {
    return null
  }
  const { email, user_id: userId, groups } = data as Record<string, unknown>
  if (typeof email !== 'string' || email === '') {
    return null
  }
  return {
    email,
    user_id: typeof userId === 'string' ? userId : null,
    groups: Array.isArray(groups) ? groups.filter((group) => typeof group === 'string') : [],
  }
}
