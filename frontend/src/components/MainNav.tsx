/**
 * Links to the main pages.
 */

import { historyHref, UPLOAD_HREF, type Route } from '@/lib/routes'
import './MainNav.css'

export function MainNav({ view }: { view: Route['view'] }) {
  return (
    <nav className="main-nav" aria-label="Main">
      <a href={UPLOAD_HREF} aria-current={view === 'upload' ? 'page' : undefined}>
        Upload
      </a>
      <a
        href={historyHref()}
        // On a batch page this is the section you are in, not the page itself
        aria-current={view === 'history' ? 'page' : view === 'batch' ? 'true' : undefined}
      >
        Recent batches
      </a>
    </nav>
  )
}
