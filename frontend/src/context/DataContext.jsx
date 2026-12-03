import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'
import { useAuth } from './AuthContext'
import { supabase } from '../lib/supabase'
import { apiFetch } from '../lib/api'
import { SEVERITIES } from '../lib/constants'

const DataContext = createContext(null)

const POLL_MS = 3000
const PAGE_SIZE = 1000
// Findings that still need attention (not fixed, verified or dismissed)
const OPEN = 'open'

// Reads every row of a table. Row Level Security returns only the user's own rows.
async function fetchAll(table, order) {
  const rows = []
  for (let from = 0; ; from += PAGE_SIZE) {
    const { data, error } = await supabase
      .from(table)
      .select('*')
      .order(order, { ascending: true })
      .range(from, from + PAGE_SIZE - 1)
    if (error) throw error
    rows.push(...data)
    if (data.length < PAGE_SIZE) return rows
  }
}

function emptyCounts() {
  return Object.fromEntries(SEVERITIES.map((s) => [s, 0]))
}

function countOpen(findings) {
  const counts = emptyCounts()
  findings.forEach((f) => {
    if (f.status === OPEN) counts[f.severity] += 1
  })
  return counts
}

// 100 = nothing open. Each open finding lowers the score by its weight.
function healthScore(counts) {
  const penalty = counts.critical * 25 + counts.high * 10 + counts.medium * 4 + counts.low
  return Math.max(0, 100 - penalty)
}

const lines = (text) => (text ? text.split('\n') : [])

// Database rows (snake_case) -> the shapes the pages use (camelCase + derived fields)
function buildState(projectRows, scanRows, findingRows) {
  const language = Object.fromEntries(projectRows.map((p) => [p.id, p.language]))

  const findings = findingRows.map((f) => ({
    id: f.id,
    projectId: f.project_id,
    scanId: f.scan_id,
    // Same rule, file and code = same issue across scans, even if lines moved
    key: `${f.rule}|${f.file}|${(f.snippet || '').trim()}`,
    rule: f.rule,
    title: f.title,
    severity: f.severity,
    file: f.file,
    line: f.line,
    snippet: f.snippet,
    cwe: f.cwe,
    cweName: f.cwe_name,
    owasp: f.owasp,
    explanation: f.explanation,
    attack: f.attack,
    before: lines(f.fix_before || f.snippet),
    // '' is a real fix (the AI removed the lines), so only null means "no fix yet"
    after: f.fix_after != null ? lines(f.fix_after) : null,
    confidence: f.confidence,
    verification: f.verification,
    status: f.status,
    language: language[f.project_id],
    createdAt: f.created_at,
  }))

  const byScan = {}
  findings.forEach((f) => (byScan[f.scanId] ||= []).push(f))

  const scans = scanRows.map((s) => {
    const own = byScan[s.id] || []
    const pending = s.status === 'queued' || s.status === 'running'
    const started = new Date(s.started_at)
    const finished = s.finished_at ? new Date(s.finished_at) : null
    return {
      id: s.id,
      projectId: s.project_id,
      status: s.status === 'queued' ? 'running' : s.status,
      stage: s.stage,
      progress: s.progress,
      log: s.log || [],
      error: s.error,
      startedAt: s.started_at,
      finishedAt: s.finished_at,
      durationSec: finished ? Math.max(0, Math.round((finished - started) / 1000)) : 0,
      pending,
      counts: s.status === 'done' ? countOpen(own) : s.counts || emptyCounts(),
      fixed: own.filter((f) => f.status === 'fixed' || f.status === 'verified').length,
      verified: own.filter((f) => f.status === 'verified').length,
      findingKeys: own.map((f) => f.key),
    }
  })

  // Latest finished scan per project = the project's current state
  const latestDone = {}
  scans.forEach((s) => {
    if (s.status !== 'done') return
    const current = latestDone[s.projectId]
    if (!current || new Date(s.startedAt) > new Date(current.startedAt)) latestDone[s.projectId] = s
  })

  const projects = projectRows.map((p) => {
    const latest = latestDone[p.id]
    const counts = latest ? latest.counts : emptyCounts()
    return {
      id: p.id,
      name: p.name,
      language: p.language,
      source: p.source,
      createdAt: p.created_at,
      lastScanAt: p.last_scan_at,
      pending: scans.some((s) => s.projectId === p.id && s.pending),
      counts,
      health: latest ? healthScore(counts) : null,
    }
  })

  const currentScanIds = new Set(Object.values(latestDone).map((s) => s.id))
  return {
    projects,
    scans,
    // Findings pages show each project's latest scan; History needs all of them
    findings: findings.filter((f) => currentScanIds.has(f.scanId)),
    allFindings: findings,
  }
}

const EMPTY = { projects: [], scans: [], findings: [], allFindings: [] }

export function DataProvider({ children }) {
  const { user } = useAuth()
  const userId = user?.id
  // `owner` is the user the data was loaded for; anything else is treated as empty
  const [loaded, setLoaded] = useState({ owner: null, ...EMPTY })
  const [loadError, setLoadError] = useState('')
  const data = loaded.owner === userId ? loaded : EMPTY
  const loading = Boolean(userId) && loaded.owner !== userId
  const [evaluation] = useState([])
  const [fpRules, setFpRules] = useState([])
  const activeUser = useRef(userId)

  const refresh = useCallback(async () => {
    const requestedFor = activeUser.current
    if (!requestedFor) return
    try {
      const [projectRows, scanRows, findingRows] = await Promise.all([
        fetchAll('projects', 'created_at'),
        fetchAll('scans', 'started_at'),
        fetchAll('findings', 'created_at'),
      ])
      // Ignore results that arrive after a logout or account switch
      if (activeUser.current !== requestedFor) return
      setLoaded({ owner: requestedFor, ...buildState(projectRows, scanRows, findingRows) })
      setLoadError('')
    } catch (err) {
      if (activeUser.current !== requestedFor) return
      setLoadError(err.message || 'Could not load your scans')
      // Stop the loading state; pages show their empty states
      setLoaded((current) => (current.owner === requestedFor ? current : { owner: requestedFor, ...EMPTY }))
    }
  }, [])

  // Load whenever the signed-in user changes (data for other users is hidden above)
  useEffect(() => {
    activeUser.current = userId
    if (userId) refresh()
  }, [userId, refresh])

  // While a scan is running, poll so the progress page updates live
  const hasPending = data.scans.some((s) => s.pending)
  useEffect(() => {
    if (!hasPending) return
    const timer = setInterval(refresh, POLL_MS)
    return () => clearInterval(timer)
  }, [hasPending, refresh])

  const startScan = useCallback(
    async ({ file, language, projectName }) => {
      const body = new FormData()
      body.append('file', file)
      body.append('language', language)
      body.append('project_name', projectName)
      const result = await apiFetch('/scans', { method: 'POST', body })
      await refresh()
      return result.scan_id
    },
    [refresh]
  )

  const setFindingStatus = useCallback(
    async (id, status) => {
      const update = (list) => list.map((f) => (f.id === id ? { ...f, status } : f))
      // Show the change immediately, then confirm with the server
      setLoaded((d) => ({ ...d, findings: update(d.findings), allFindings: update(d.allFindings) }))
      try {
        await apiFetch(`/findings/${id}`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ status }),
        })
      } finally {
        await refresh()
      }
    },
    [refresh]
  )

  // Asks the backend for a Gemini fix; it is saved on the finding, then reloaded
  const generateFix = useCallback(
    async (id) => {
      await apiFetch(`/findings/${id}/fix`, { method: 'POST' })
      await refresh()
    },
    [refresh]
  )

  // Applies the fix to a copy of the file, re-scans and syntax-checks it (about 10 s)
  const applyFix = useCallback(
    async (id) => {
      try {
        return await apiFetch(`/findings/${id}/verify`, { method: 'POST' })
      } finally {
        await refresh()
      }
    },
    [refresh]
  )

  const value = useMemo(
    () => ({
      ...data,
      loading,
      loadError,
      refresh,
      evaluation,
      getProject: (id) => data.projects.find((p) => p.id === id),
      getScan: (id) => data.scans.find((s) => s.id === id),
      getFinding: (id) => data.allFindings.find((f) => f.id === id),

      startScan,
      setFindingStatus,
      generateFix,
      applyFix,

      fpRules,
      addFpRule: (rule) => setFpRules((r) => [...r, { ...rule, id: `r${Date.now()}` }]),
      removeFpRule: (id) => setFpRules((r) => r.filter((x) => x.id !== id)),
    }),
    [data, loading, loadError, refresh, evaluation, startScan, setFindingStatus, generateFix, applyFix, fpRules]
  )

  return <DataContext.Provider value={value}>{children}</DataContext.Provider>
}

// eslint-disable-next-line react-refresh/only-export-components
export function useData() {
  const context = useContext(DataContext)
  if (!context) throw new Error('useData must be used within a DataProvider')
  return context
}
