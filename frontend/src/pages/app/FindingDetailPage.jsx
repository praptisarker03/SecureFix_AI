import { useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { useData } from '../../context/DataContext'
import { Icon } from '../../components/ui/Icons'
import { DiffView } from '../../components/ui/DiffView'
import { Card, Confidence, EmptyState, PageHeader, SeverityBadge, StatusBadge } from '../../components/ui/Elements'

export function FindingDetailPage() {
  const { id } = useParams()
  const { getFinding, getProject, setFindingStatus, generateFix, applyFix } = useData()
  const navigate = useNavigate()
  const [copied, setCopied] = useState(false)
  const [generating, setGenerating] = useState(false)
  const [verifying, setVerifying] = useState(false)
  const [fixError, setFixError] = useState('')
  const f = getFinding(id)

  if (!f) {
    return (
      <Card>
        <EmptyState icon="alert" title="Finding not found" action={<Link to="/findings" className="btn btn-primary">Back to findings</Link>}>
          It may belong to a scan that was removed.
        </EmptyState>
      </Card>
    )
  }

  const project = getProject(f.projectId)
  const canFix = f.status === 'open' || f.status === 'fixed'
  const busy = generating || verifying

  const askGemini = async () => {
    setGenerating(true)
    setFixError('')
    try {
      await generateFix(f.id)
    } catch (err) {
      setFixError(err.message)
    } finally {
      setGenerating(false)
    }
  }

  const applyAndVerify = async () => {
    setVerifying(true)
    setFixError('')
    try {
      await applyFix(f.id)
      navigate(`/findings/${f.id}/verification`)
    } catch (err) {
      setFixError(err.message)
    } finally {
      setVerifying(false)
    }
  }

  const copyPatch = async () => {
    try {
      await navigator.clipboard.writeText((f.after || []).join('\n'))
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    } catch {
      // clipboard blocked
    }
  }

  return (
    <>
      <PageHeader
        back={{ to: '/findings', label: 'Findings' }}
        eyebrow={`${f.id} · ${project?.name || f.projectId}`}
        title={f.title}
        subtitle={<span className="mono">{f.file}:{f.line}</span>}
        actions={
          <>
            {f.status !== 'false_positive' ? (
              <button className="btn btn-outline" onClick={() => setFindingStatus(f.id, 'false_positive')}>Mark false positive</button>
            ) : (
              <button className="btn btn-outline" onClick={() => setFindingStatus(f.id, 'open')}>Reopen</button>
            )}
            {f.verification && (
              <Link to={`/findings/${f.id}/verification`} className="btn btn-outline"><Icon name="checkCircle" size={16} /> Verification</Link>
            )}
          </>
        }
      />

      <div className="meta-strip">
        <div><span>Severity</span><SeverityBadge severity={f.severity} /></div>
        <div><span>Status</span><StatusBadge status={f.status} /></div>
        <div><span>CWE</span>{f.cwe ? <a href={`https://cwe.mitre.org/data/definitions/${f.cwe.replace('CWE-', '')}.html`} target="_blank" rel="noreferrer" className="tag">{f.cwe}</a> : <strong>—</strong>}</div>
        <div><span>OWASP</span><strong>{f.owasp || '—'}</strong></div>
        <div><span>AI confidence</span><Confidence value={f.confidence} /></div>
      </div>

      <div className="grid-2">
        <Card title="What's wrong">
          <p>{f.explanation}</p>
          {f.cwe && <p className="small muted">{f.cwe}{f.cweName ? `: ${f.cweName}` : ''}</p>}
        </Card>
        <Card title="Attack scenario" className="attack-card">
          <div className="attack">
            <Icon name="alert" size={20} />
            <p>{f.attack || 'Generate an AI fix to see how an attacker could exploit this code.'}</p>
          </div>
        </Card>
      </div>

      <Card
        title={<><Icon name="sparkles" size={18} /> AI-suggested fix</>}
        action={
          <div className="row-gap">
            {f.after && <button className="btn btn-sm btn-ghost" onClick={copyPatch}>{copied ? 'Copied' : 'Copy patch'}</button>}
            {canFix && (
              <button className={`btn btn-sm ${f.after ? 'btn-outline' : 'btn-primary'}`} onClick={askGemini} disabled={busy}>
                {generating
                  ? <><span className={`spinner ${f.after ? '' : 'light'}`} /> Asking Gemini…</>
                  : <><Icon name="sparkles" size={14} /> {f.after ? 'Regenerate' : 'Generate AI fix'}</>}
              </button>
            )}
            {f.after && canFix && (
              <button className="btn btn-sm btn-primary" onClick={applyAndVerify} disabled={busy}>
                {verifying ? <><span className="spinner light" /> Verifying…</> : <><Icon name="checkCircle" size={14} /> Apply & verify</>}
              </button>
            )}
          </div>
        }
      >
        {fixError && <div className="alert alert-info" role="status">{fixError}</div>}
        {f.after ? (
          <DiffView before={f.before} after={f.after} file={f.file} />
        ) : (
          <>
            <p className="muted">{generating ? 'Gemini is writing a fix for the code below…' : 'No AI fix yet. This is the code Semgrep flagged:'}</p>
            <pre className="log">{f.snippet || `${f.file}, line ${f.line}`}</pre>
          </>
        )}
        <p className="small muted fix-note">Generated by Gemini. Review the change before merging. Verification re-runs rule <code>{f.rule}</code> on the patched file.</p>
      </Card>

      <Card title="Detection details">
        <dl className="details">
          <dt>Semgrep rule</dt><dd className="mono">{f.rule}</dd>
          <dt>Location</dt><dd className="mono">{f.file}, line {f.line}</dd>
          <dt>Language</dt><dd>{f.language}</dd>
          <dt>Project</dt><dd>{project?.name}</dd>
        </dl>
      </Card>
    </>
  )
}
