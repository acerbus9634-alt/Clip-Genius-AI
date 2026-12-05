import { useCallback, useEffect, useState } from 'react'
import { CheckCircle2, Download, RefreshCw, X, XCircle } from 'lucide-react'
import { apiPost } from '../lib/api.js'
import { usePoll } from '../lib/hooks.js'
import { useToast } from '../components/Toasts.jsx'
import { ProgressBar, Spinner } from '../components/ui.jsx'

/**
 * Export modal: POST /api/export → poll GET /api/export/:id every 1.5s →
 * show the rendered video + download link.
 */
export default function ExportModal({ open, onClose, state }) {
  const toast = useToast()
  const [exportId, setExportId] = useState(null)
  const [starting, setStarting] = useState(false)
  const [startError, setStartError] = useState(null)

  const startExport = useCallback(async () => {
    setStarting(true)
    setStartError(null)
    setExportId(null)
    try {
      // dual-shape payload: contract says raw state, backend expects {state}
      const res = await apiPost('/api/export', { state, ...state })
      setExportId(res.export_id)
      toast.info('Export queued — rendering on the backend.')
    } catch (err) {
      setStartError(err.message)
      toast.error(err.message)
    } finally {
      setStarting(false)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state])

  // kick off an export whenever the modal opens
  useEffect(() => {
    if (open) startExport()
    else setExportId(null)
  }, [open]) // eslint-disable-line react-hooks/exhaustive-deps

  const { data: job, error: pollError } = usePoll(exportId ? `/api/export/${exportId}` : null, {
    interval: 1500,
    shouldStop: (j) => j?.status === 'done' || j?.status === 'error',
  })

  if (!open) return null

  const status = job?.status
  const done = status === 'done'
  const failed = status === 'error' || !!startError

  return (
    <div
      className="fixed inset-0 z-[90] flex items-center justify-center bg-black/75 p-4 backdrop-blur-sm"
      onClick={onClose}
    >
      <div
        className="panel animate-fade-in flex max-h-[92vh] w-full max-w-xl flex-col overflow-hidden shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex shrink-0 items-center justify-between border-b border-[var(--border)] px-5 py-3.5">
          <div>
            <h2 className="font-semibold">Export video</h2>
            <p className="text-xs text-[var(--muted-foreground)]">
              {state.quality} · {state.aspect} · CRF {state.crf}
            </p>
          </div>
          <button onClick={onClose} className="text-[var(--muted-foreground)] hover:text-[var(--foreground)]" aria-label="Close">
            <X size={18} />
          </button>
        </div>

        <div className="min-h-0 flex-1 space-y-4 overflow-y-auto p-5">
          {startError && (
            <div className="flex items-center gap-2 rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-sm text-red-300">
              <XCircle size={14} /> {startError}
            </div>
          )}

          {starting && (
            <div className="flex items-center gap-2 text-sm text-[var(--muted-foreground)]">
              <Spinner size={14} /> Starting render…
            </div>
          )}

          {exportId && !done && !failed && (
            <div className="space-y-3">
              <ProgressBar
                value={job?.progress ?? 0}
                label={
                  status === 'queued'
                    ? 'Waiting in the render queue…'
                    : status === 'running'
                      ? job?.stage || 'Rendering frames with FFmpeg…'
                      : 'Preparing…'
                }
                sublabel={job?.message || 'Polling GET /api/export/:id every 1.5s'}
              />
              {pollError && (
                <p className="text-[11px] text-[var(--warning)]">
                  Temporary problem polling — retrying… ({pollError.message})
                </p>
              )}
              <div className="flex items-center gap-2 rounded-lg bg-[var(--card-2)] px-3 py-2 text-[11px] text-[var(--muted-foreground)]">
                <span className="live-dot h-1.5 w-1.5 rounded-full bg-[var(--accent)]" />
                export id <span className="mono text-[var(--code-foreground)]">{exportId}</span>
              </div>
            </div>
          )}

          {done && job?.url && (
            <div className="space-y-4">
              <div className="flex items-center gap-2 text-sm text-[var(--success)]">
                <CheckCircle2 size={16} /> Export complete
              </div>
              <video src={job.url} controls className="w-full rounded-lg bg-black" />
              <div className="flex flex-wrap gap-2">
                <a href={job.url} download className="btn btn-primary flex-1">
                  <Download size={15} /> Download video
                </a>
                <button onClick={startExport} className="btn btn-ghost">
                  <RefreshCw size={14} /> Export again
                </button>
              </div>
              <p className="mono truncate text-[11px] text-[var(--muted-foreground)]">{job.url}</p>
            </div>
          )}

          {failed && !done && (
            <div className="space-y-3">
              <div className="rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2.5 text-sm text-red-300">
                {job?.message || startError || pollError?.message || 'Export failed'}
              </div>
              <button onClick={startExport} className="btn btn-primary">
                <RefreshCw size={14} /> Retry export
              </button>
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
