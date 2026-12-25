import { useEffect, useRef } from 'react'
import './App.css'
import { Header } from '@/components/Header'
import { ApiStatus } from '@/components/ApiStatus'
import { BatchHistory } from '@/components/BatchHistory'
import { BatchStatusPanel } from '@/components/BatchStatusPanel'
import { FileUpload } from '@/components/FileUpload'
import { MainNav } from '@/components/MainNav'
import { UploadButton } from '@/components/UploadButton'
import { useHashRoute } from '@/hooks/useHashRoute'
import { shortId } from '@/lib/format'
import { historyHref, type Route } from '@/lib/routes'
import { useUploadStore } from '@/store/uploadStore'

function pageTitle(route: Route): string {
  switch (route.view) {
    case 'history':
      return 'Recent batches'
    case 'batch':
      return `Batch ${shortId(route.batchId)}`
    case 'upload':
      return 'Upload'
  }
}

function App() {
  const route = useHashRoute()
  const title = pageTitle(route)
  const mainRef = useRef<HTMLElement>(null)
  const previousRef = useRef({ route, title })

  // A hash change does not do what a browser does for a new page: update the
  // title, go to the top and move focus. So do that here.
  useEffect(() => {
    document.title = route.view === 'upload' ? 'RAG Processor' : `${title} | RAG Processor`

    const previous = previousRef.current
    previousRef.current = { route, title }
    if (previous.route !== route) window.scrollTo(0, 0)
    if (previous.title !== title) mainRef.current?.focus({ preventScroll: true })
  }, [route, title])

  return (
    <div className="app">
      <Header />
      <MainNav view={route.view} />

      <main className="app-main" ref={mainRef} tabIndex={-1}>
        {route.view === 'upload' && <UploadPage />}

        {route.view === 'history' && (
          <section className="page-section">
            <h2>Recent batches</h2>
            <BatchHistory status={route.status} page={route.page} />
          </section>
        )}

        {route.view === 'batch' && (
          <section className="page-section">
            <h2>Batch status</h2>
            <BatchStatusPanel batchId={route.batchId} />
            <p className="page-section__back">
              <a href={historyHref()}>Show all recent batches</a>
            </p>
          </section>
        )}
      </main>

      <footer className="app-footer">
        <p>
          Built with{' '}
          <a href="https://vite.dev" target="_blank" rel="noopener noreferrer">
            Vite
          </a>
          {' + '}
          <a href="https://react.dev" target="_blank" rel="noopener noreferrer">
            React
          </a>
          {' + '}
          <a href="https://fastapi.tiangolo.com" target="_blank" rel="noopener noreferrer">
            FastAPI
          </a>
        </p>
      </footer>
    </div>
  )
}

function UploadPage() {
  const responses = useUploadStore((state) => state.responses)

  return (
    <>
      <section className="hero-section">
        <h2>RAG Pipeline Ingestion</h2>
        <p>Upload and process documents for your RAG pipeline</p>
      </section>

      <section className="upload-section">
        <h3>Upload Files</h3>
        <FileUpload />
        <UploadButton />
      </section>

      {responses
        .filter((response) => response.tracked)
        .map((response) => (
          <div className="page-section" key={response.batch_id}>
            <BatchStatusPanel batchId={response.batch_id} />
          </div>
        ))}

      <section className="api-section">
        <h3>Backend API Status</h3>
        <ApiStatus />
      </section>
    </>
  )
}

export default App
