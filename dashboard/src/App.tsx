import { useEffect, useState } from 'react'

type Health = { status: string; service: string } | null

function App() {
  const [health, setHealth] = useState<Health>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    fetch('/api/health')
      .then((res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`)
        return res.json()
      })
      .then(setHealth)
      .catch((err: Error) => setError(err.message))
  }, [])

  return (
    <main style={{ padding: '2rem' }}>
      <h1>Bridgewatch</h1>
      <p>Upload a repository to check whether dependency upgrades are safe to adopt.</p>
      <p>
        RAG service:{' '}
        {error ? `unreachable (${error})` : health ? health.status : 'checking…'}
      </p>
    </main>
  )
}

export default App
