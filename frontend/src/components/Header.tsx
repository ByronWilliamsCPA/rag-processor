/**
 * Application header with user authentication status.
 */

import { useAuth } from '@/hooks/useAuth'
import { reloadPage } from '@/lib/navigation'
import './Header.css'

export function Header() {
  const { user, isLoading, error, isAuthenticated, logout } = useAuth()

  return (
    <header className="app-header">
      <div className="header-content">
        <div className="header-brand">
          <h1>RAG Processor</h1>
        </div>

        <div className="header-user">
          {isLoading && <span className="loading-indicator">Loading...</span>}

          {error && (
            <div className="user-info">
              <span className="error-indicator" role="alert">
                {error}
              </span>
              <button type="button" onClick={reloadPage} className="header-button">
                Reload page
              </button>
            </div>
          )}

          {!isLoading && !error && isAuthenticated && user && (
            <div className="user-info">
              <span className="user-email" title={user.email}>
                {user.email}
              </span>
              <button type="button" onClick={logout} className="header-button">
                Logout
              </button>
            </div>
          )}

          {!isLoading && !error && !isAuthenticated && (
            <div className="user-info">
              <span className="not-authenticated">Not authenticated</span>
              <button type="button" onClick={reloadPage} className="header-button">
                Sign in
              </button>
            </div>
          )}
        </div>
      </div>
    </header>
  )
}
