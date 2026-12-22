"use client"

import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import {
  AlertTriangle,
  BookOpen,
  Check,
  ChevronDown,
  ChevronUp,
  Clapperboard,
  Clock,
  Film,
  Layers,
  Loader2,
  Pencil,
  RefreshCw,
  Sparkles,
  Video,
  Wrench,
} from "lucide-react"
import { Button } from "@/components/ui/button"
import { cn } from "@/lib/utils"

type Proposal = {
  id: string
  action: "draft" | "final" | string
  status: string
  revision: number
  storyboard_hash: string
  title: string
  prompt: string
  estimate_text?: string | null
  quality_note?: string | null
  draft_job_id?: string | null
  result?: any
  decision_source?: string | null
  decision_text?: string | null
  created_at?: string | null
  decided_at?: string | null
}

type PreviewFrame = {
  artifact_id: string
  title: string
  url: string
  frame: number
  time_s: number
  time_label: string
  shot_id?: string | null
  phase?: string | null
  phase_label?: string | null
  action?: string | null
}

type PreviewVideo = {
  artifact_id: string
  title: string
  url: string
  mime?: string | null
  size_bytes?: number | null
}

type Preview = {
  job_id: string
  revision: number
  ready: boolean
  video?: PreviewVideo | null
  contact_sheet?: (PreviewVideo & { title: string }) | null
  frames: PreviewFrame[]
  qa?: {
    verdict?: string | null
    integrity_ok?: boolean | null
    dark_frames?: number[]
    dark_shots?: string[]
    note?: string | null
    error?: string | null
    publish_error?: string | null
    quality_gate?: QualityGate | null
  } | null
  quality_gate?: QualityGate | null
  error?: string | null
}

type QualityGate = {
  ok?: boolean | null
  blocked?: boolean
  available?: boolean
  note?: string | null
  errors?: { code?: string; message?: string; shot_id?: string | null }[]
  metrics?: any
}

type RenderJob = {
  job_id?: string | null
  profile?: string | null
  state?: string | null
  phase?: string | null
  frames_total?: number | null
  frames_done?: number | null
  progress?: number | null
  elapsed_s?: number | null
  error?: any
  revision?: number | null
}

type Shot = {
  index: number
  shot_id: string
  purpose: string
  duration_ms: number
  start_ms: number
  end_ms: number
  shot_size: string
  shot_size_label: string
  transition: string
  camera: any
  camera_motion: string
  camera_summary: string
  camera_start: any
  camera_end: any
  lighting: any
}

type ChangeItem = { label: string; from: string; to: string }
type ChangeGroup = { shot_id?: string | null; shot_index?: number | null; items: ChangeItem[] }

type ScriptStep = {
  index: number
  shot_id: string
  start_ms: number
  end_ms: number
  time_label: string
  title?: string | null
  action?: string | null
  purpose?: string | null
  shot_size_label?: string | null
  camera_motion?: string | null
  camera_summary?: string | null
  motion_note?: string | null
}

type StoryboardScript = {
  logline?: string | null
  visual_intent?: string | null
  duration_ms?: number | null
  steps: ScriptStep[]
}

type Revision = {
  revision: number
  storyboard_hash: string
  is_current: boolean
  duration_ms: number
  aspect_ratio: string
  logline?: string | null
  visual_intent?: string | null
  script?: StoryboardScript | null
  shots: Shot[]
  audio?: any
  changes?: { changed_shot_ids?: string[]; changes?: ChangeGroup[] }
  approval?: any
  preview?: Preview | null
  render_jobs?: RenderJob[]
}

type VariantFrame = {
  artifact_id: string
  title: string
  url: string
  frame: number
  time_s: number
  shot_id?: string | null
  shot_index?: number | null
  phase?: string | null
  phase_label?: string | null
}

type Variant = {
  id: string
  variant_index: number
  title: string
  dramaturgy: string
  logline?: string | null
  visual_intent?: string | null
  status: string
  storyboard_hash?: string | null
  metrics?: any
  is_critic_recommended?: boolean
  is_selected?: boolean
  is_user_selected?: boolean
  control_job_id?: string | null
  control_frames?: VariantFrame[]
  contact_sheet?: { artifact_id: string; title?: string; url: string; mime?: string | null; size_bytes?: number | null } | null
  error?: string | null
}

type VariantSet = {
  id: string
  project_id: string
  brief: string
  status: string
  recommended_variant_id?: string | null
  recommended_variant_index?: number | null
  selected_variant_id?: string | null
  user_selected_variant_id?: string | null
  critic_recommended_index?: number | null
  critic_weak_spot?: string | null
  critic?: any
  variants: Variant[]
  timings?: any
  cost?: any
  comparison?: any
  error?: string | null
}

type Project = {
  project_id: string
  status: string
  current_revision?: number | null
  latest_hash?: string | null
  title?: string | null
  original_request?: string | null
  created_by_task_id?: string | null
  revisions: Revision[]
  proposals: Proposal[]
  active_proposal?: Proposal | null
  final_estimate?: string | null
  quality_note?: string | null
  variant_set?: VariantSet | null
}

type ConversationStoryboard = {
  ok: boolean
  conversation_id: string
  projects: Project[]
}

const STATUS_LABEL: Record<string, string> = {
  brief: "Бриф",
  planning: "Готовлю раскадровку",
  awaiting_approval: "Ждёт согласования",
  approved: "Согласовано",
  rendering: "Готовлю черновик",
  review: "Черновик готов",
  completed: "Готово",
  cancelled: "Отменено",
  failed: "Ошибка",
}

const SHOT_COLORS = ["#60a5fa", "#a78bfa", "#34d399", "#fb7185", "#fbbf24"]

function sec(ms: number) {
  return `${(Number(ms || 0) / 1000).toFixed(1)} с`
}

function clock(ms: number) {
  const total = Math.max(0, Number(ms) || 0) / 1000
  return `${String(Math.floor(total / 60)).padStart(2, "0")}:${(total % 60).toFixed(1).padStart(4, "0")}`
}

function plansWord(n: number) {
  const mod10 = n % 10
  const mod100 = n % 100
  if (mod10 === 1 && mod100 !== 11) return "план"
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return "плана"
  return "планов"
}

function statusTone(status: string) {
  if (status === "review" || status === "completed") return "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400"
  if (status === "rendering" || status === "approved") return "bg-blue-500/15 text-blue-600 dark:text-blue-400"
  if (status === "awaiting_approval") return "bg-amber-500/15 text-amber-700 dark:text-amber-300"
  if (status === "failed" || status === "cancelled") return "bg-red-500/15 text-red-600"
  return "bg-muted text-muted-foreground"
}

function proposalError(payload: any): string {
  const err = payload?.error ?? payload?.detail ?? payload
  if (!err) return "Не удалось выполнить действие"
  if (typeof err === "string") return err
  if (typeof err?.message === "string") return err.message
  if (typeof err?.error?.message === "string") return err.error.message
  return "Не удалось выполнить действие"
}

/** Локальная схема кадра: не рендер и не картинка из старой версии. */
function ShotSchematic({ shot, dark }: { shot: Shot; dark?: boolean }) {
  const target = String((shot.camera as any)?.target || "")
  const motion = shot.camera_motion || ""
  const isEarth = target === "earth_limb"
  const isDetail = target === "satellite_detail"
  const accent = dark ? "#f59e0b" : "#60a5fa"
  const cx = isDetail ? 240 : 240
  const cy = isEarth ? 150 : 128
  let camPath = "M 86 214 L 176 170"
  if (motion === "облёт") camPath = "M 88 212 Q 235 40 390 202"
  else if (motion === "отдаление") camPath = "M 176 170 L 86 214"
  else if (motion === "камера неподвижна") camPath = "M 110 208 L 156 208"
  return (
    <div className="relative aspect-video overflow-hidden rounded-xl border border-border bg-[#08111f]">
      <svg viewBox="0 0 480 270" className="h-full w-full" aria-hidden="true">
        <defs>
          <radialGradient id={`space-${shot.shot_id}`} cx="55%" cy="42%" r="70%">
            <stop offset="0%" stopColor="#1e3a5f" stopOpacity="0.55" />
            <stop offset="100%" stopColor="#030712" stopOpacity="0.98" />
          </radialGradient>
          <linearGradient id={`earth-${shot.shot_id}`} x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#2563eb" stopOpacity="0.85" />
            <stop offset="100%" stopColor="#0f172a" stopOpacity="0.9" />
          </linearGradient>
        </defs>
        <rect width="480" height="270" fill={`url(#space-${shot.shot_id})`} />
        {[
          [36, 34], [96, 68], [410, 42], [330, 28], [452, 132], [42, 176], [438, 226],
          [186, 26], [290, 86], [356, 108], [70, 104], [404, 176],
        ].map(([x, y], i) => (
          <circle key={i} cx={x} cy={y} r={i % 3 === 0 ? 1.5 : 1} fill="#dbeafe" opacity={0.45 + (i % 4) * 0.1} />
        ))}
        {isEarth ? (
          <>
            <circle cx="250" cy="350" r="182" fill={`url(#earth-${shot.shot_id})`} stroke="#93c5fd" strokeWidth="2" />
            <path d="M 90 214 Q 250 155 410 214" fill="none" stroke="#bfdbfe" strokeOpacity="0.35" strokeWidth="1" />
            <g transform="translate(164 96)">
              <rect x="0" y="12" width="26" height="18" rx="3" fill="#cbd5e1" />
              <rect x="-34" y="15" width="30" height="12" rx="2" fill="#64748b" />
              <rect x="30" y="15" width="30" height="12" rx="2" fill="#64748b" />
              <line x1="13" y1="12" x2="13" y2="2" stroke="#e2e8f0" strokeWidth="2" />
              <circle cx="13" cy="1" r="3" fill="#f8fafc" />
            </g>
          </>
        ) : (
          <>
            <ellipse cx={cx} cy={cy} rx={isDetail ? 116 : 68} ry={isDetail ? 62 : 48} fill="#0f172a" stroke={accent} strokeOpacity="0.55" />
            {isDetail ? (
              <g>
                <rect x="158" y="84" width="164" height="88" rx="12" fill="#1e293b" stroke="#94a3b8" strokeWidth="2" />
                <path d="M 174 98 h 132 v 60 h -132 z" fill="none" stroke="#60a5fa" strokeOpacity="0.55" strokeWidth="2" strokeDasharray="7 7" />
                <circle cx="240" cy="128" r="22" fill="#0f172a" stroke="#cbd5e1" strokeWidth="2" />
                <circle cx="240" cy="128" r="8" fill="#93c5fd" />
                <path d="M 208 128 h 64 M 240 96 v 64" stroke="#64748b" strokeWidth="1" />
              </g>
            ) : (
              <g>
                <rect x="204" y="108" width="72" height="42" rx="6" fill="#1e293b" stroke="#cbd5e1" strokeWidth="2" />
                <rect x="146" y="113" width="52" height="30" rx="3" fill="#334155" stroke="#93c5fd" strokeOpacity="0.6" />
                <rect x="282" y="113" width="52" height="30" rx="3" fill="#334155" stroke="#93c5fd" strokeOpacity="0.6" />
                <line x1="240" y1="108" x2="240" y2="82" stroke="#e2e8f0" strokeWidth="2" />
                <circle cx="240" cy="80" r="5" fill="#f8fafc" />
              </g>
            )}
          </>
        )}
        <path d={camPath} fill="none" stroke={accent} strokeWidth="2.5" strokeDasharray="8 7" strokeLinecap="round" />
        <circle cx={motion === "отдаление" ? 176 : 86} cy={motion === "отдаление" ? 170 : 214} r="5" fill={accent} />
        <rect x="12" y="12" width={motion.length > 10 ? 196 : 160} height="24" rx="12" fill="#020617" fillOpacity="0.72" />
        <text x="24" y="29" fill="#e2e8f0" fontSize="12" fontFamily="sans-serif">{motion}</text>
        {dark && <rect x="2" y="2" width="476" height="266" rx="14" fill="none" stroke="#f59e0b" strokeWidth="5" strokeDasharray="14 8" />}
      </svg>
      <span className="absolute bottom-2 left-2 rounded-md bg-black/65 px-2 py-1 text-[10px] font-medium text-amber-100">
        Схема кадра — не готовый рендер
      </span>
    </div>
  )
}

function ShotImage({ frame, alt }: { frame: PreviewFrame; alt: string }) {
  const [failed, setFailed] = useState(false)
  const [attempt, setAttempt] = useState(0)
  if (failed) {
    return (
      <div className="flex aspect-video flex-col items-center justify-center gap-1 rounded-md border border-dashed border-red-500/40 bg-red-500/5 p-2 text-center text-[11px] text-red-600">
        <AlertTriangle className="size-4" />
        Не удалось загрузить кадр
        <button
          type="button"
          className="underline"
          onClick={() => { setFailed(false); setAttempt((v) => v + 1) }}
        >
          Повторить загрузку
        </button>
      </div>
    )
  }
  return (
    // eslint-disable-next-line @next/next/no-img-element
    <img
      src={`${frame.url}${frame.url.includes("?") ? "&" : "?"}retry=${attempt}`}
      alt={alt}
      className="aspect-video w-full rounded-md border border-border object-cover"
      onError={() => setFailed(true)}
    />
  )
}

function ProgressBlock({ job, isFinal }: { job: RenderJob; isFinal: boolean }) {
  const state = job.state || "queued"
  const total = Number(job.frames_total || 0)
  const done = Number(job.frames_done || 0)
  const phase = job.phase || ""
  const hasFrameProgress = total > 0 && done > 0
  const pct = Math.max(0, Math.min(100, Math.round((Number(job.progress) || (total ? done / total : 0)) * 100)))
  const failed = state === "failed" || state === "cancelled"
  const phaseLabel = phase === "build" ? "сборка сцены"
    : phase === "render" ? (isFinal ? "рендер 360 кадров 1080p" : "рендер кадров")
    : phase === "encode" ? "кодирование видео"
    : phase === "verify" ? "проверка результата"
    : phase || "подготовка"
  return (
    <div className={cn("rounded-xl border p-3", failed ? "border-red-500/40 bg-red-500/5" : "border-blue-500/30 bg-blue-500/5")} data-testid="draft-progress-block">
      <div className="flex items-center gap-2 text-sm font-medium">
        {failed ? <AlertTriangle className="size-4 text-red-500" /> : <Loader2 className="size-4 animate-spin text-blue-500" />}
        {failed ? "Не удалось подготовить результат" : `${isFinal ? "Готовлю финальное видео" : "Готовлю черновик"}…`}
      </div>
      {!failed && (
        <>
          <div className="mt-2 h-2 overflow-hidden rounded-full bg-background">
            {hasFrameProgress || pct >= 100 ? (
              <div className="h-full rounded-full bg-blue-500 transition-all" style={{ width: `${pct}%` }} />
            ) : (
              <div className="h-full w-1/3 animate-pulse rounded-full bg-blue-500/80" />
            )}
          </div>
          <div className="mt-1.5 flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted-foreground">
            <span>
              {state === "queued"
                ? "В очереди"
                : hasFrameProgress
                  ? `Рендер: ${done}/${total} кадров · ${phaseLabel}`
                  : `Рендер идёт · ${total || "?"} кадров · этап: ${phaseLabel}`}
            </span>
            <span>
              {hasFrameProgress || pct >= 100 ? `${pct}%` : (typeof job.elapsed_s === "number" ? `прошло ${Math.round(job.elapsed_s)} с` : "выполняется")}
            </span>
          </div>
        </>
      )}
      {failed && (
        <div className="mt-1.5 text-xs text-red-600">
          {typeof job.error === "string" ? job.error : "Задание завершилось ошибкой. Попробуйте обновить состояние."}
        </div>
      )}
    </div>
  )
}

function ProjectStoryboard({
  project,
  onDecide,
  busyId,
  actionError,
  onPrefillInput,
  onRefresh,
  onSelectVariant,
  onStartVariants,
}: {
  project: Project
  onDecide: (project: Project, proposal: Proposal) => void
  busyId: string | null
  actionError: string | null
  onPrefillInput: (text: string) => void
  onRefresh: () => void
  onSelectVariant: (project: Project, variantId: string) => void
  onStartVariants: (project: Project) => void
}) {
  const currentRevision = project.current_revision ?? project.revisions[project.revisions.length - 1]?.revision ?? 1
  const [selectedRevision, setSelectedRevision] = useState<number>(currentRevision)
  const lastCurrentRef = useRef<number>(currentRevision)
  useEffect(() => {
    if (project.current_revision && lastCurrentRef.current !== project.current_revision) {
      lastCurrentRef.current = project.current_revision
      setSelectedRevision(project.current_revision)
    }
  }, [project.current_revision])
  const revision = project.revisions.find((r) => r.revision === selectedRevision)
    ?? project.revisions[project.revisions.length - 1]
  const [expandedShot, setExpandedShot] = useState<string | null>(null)
  const [videoError, setVideoError] = useState(false)
  const [videoAttempt, setVideoAttempt] = useState(0)
  const videoRef = useRef<HTMLVideoElement>(null)
  const [activeFrame, setActiveFrame] = useState<number | null>(null)
  const preview = revision?.preview
  const qa = preview?.qa
  const previewGate = preview?.quality_gate ?? qa?.quality_gate ?? null
  const gateBlocked = Boolean(
    previewGate?.blocked
    || previewGate?.ok === false
    || (((qa?.dark_frames?.length || 0) > 0) && preview?.ready === false),
  )
  const gateErrors = previewGate?.errors || []
  const darkShots = new Set(qa?.dark_shots || [])
  const changedShotIds = new Set(revision?.changes?.changed_shot_ids || [])
  const draftProposal = project.proposals.find((p) => p.revision === revision?.revision && p.action === "draft")
  const finalProposal = project.proposals.find((p) => p.revision === revision?.revision && p.action === "final")
  const previewJobs = (revision?.render_jobs || []).filter((j) => j.state === "queued" || j.state === "running")
  const finalJobs = (revision?.render_jobs || []).filter((j) => j.profile === "final" && (j.state === "queued" || j.state === "running"))
  const failedJob = (revision?.render_jobs || []).find((j) => j.state === "failed")

  const frameTimeByFrame = useMemo(() => {
    const map = new Map<number, number>()
    for (const f of preview?.frames || []) map.set(f.frame, f.time_s)
    return map
  }, [preview?.frames])

  function jumpToFrame(frame: PreviewFrame) {
    const el = videoRef.current
    if (!el) return
    el.currentTime = Number(frame.time_s || frameTimeByFrame.get(frame.frame) || 0)
    setActiveFrame(frame.frame)
    void el.play().catch(() => undefined)
  }

  function editShotPrompt(shot: Shot) {
    onPrefillInput(`Изменить план ${shot.index} (${shot.shot_id}): `)
  }

  function fixLightPrompt(shot: Shot) {
    onPrefillInput(`Исправь свет в плане ${shot.index} (${shot.shot_id}): проверка отмечает тёмный кадр.`)
  }

  const revisionNo = revision?.revision ?? currentRevision
  const archived = !revision?.is_current

  return (
    <section
      className="overflow-hidden rounded-2xl border border-border bg-card shadow-sm"
      data-testid={`storyboard-project-${project.project_id}`}
      data-project-id={project.project_id}
    >
      <header className="flex flex-wrap items-start gap-3 border-b border-border/70 bg-muted/30 px-4 py-3">
        <div className="flex min-w-0 flex-1 items-start gap-2.5">
          <div className="mt-0.5 flex size-8 shrink-0 items-center justify-center rounded-lg bg-primary/15 text-primary">
            <Clapperboard className="size-4" />
          </div>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="text-sm font-semibold">Творческая раскадровка</h3>
              <span className={cn("rounded-full px-2 py-0.5 text-[11px] font-medium", statusTone(project.status))}>
                {STATUS_LABEL[project.status] || project.status}
              </span>
            </div>
            <p className="mt-0.5 line-clamp-2 text-xs text-muted-foreground">
              {project.title || "15-секундный ролик 16:9 · 3–5 планов"}
            </p>
          </div>
        </div>
        <div className="flex items-center gap-1 rounded-lg border border-border bg-background p-1">
          {project.revisions.map((r) => (
            <button
              key={r.revision}
              type="button"
              onClick={() => { setSelectedRevision(r.revision); setExpandedShot(null); setActiveFrame(null); setVideoError(false) }}
              className={cn(
                "relative rounded-md px-2.5 py-1 text-xs font-medium transition-colors",
                selectedRevision === r.revision
                  ? "bg-primary text-primary-foreground"
                  : "text-muted-foreground hover:bg-muted hover:text-foreground",
              )}
              data-testid={`version-tab-${r.revision}`}
            >
              Версия {r.revision}
              {r.is_current && (
                <span className={cn(
                  "ml-1 rounded px-1 text-[9px]",
                  selectedRevision === r.revision ? "bg-white/20" : "bg-emerald-500/15 text-emerald-600",
                )}>
                  текущая
                </span>
              )}
            </button>
          ))}
        </div>
      </header>

      <div className="space-y-4 p-4">
        {project.variant_set ? (
          <div className="rounded-xl border border-primary/25 bg-primary/5 p-3" data-testid="storyboard-variants">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div>
                <div className="flex items-center gap-1.5 text-xs font-semibold">
                  <Layers className="size-3.5 text-primary" /> Три варианта раскадровки
                </div>
                <p className="mt-1 text-[11px] text-muted-foreground">
                  Критик выбирает по контрольным кадрам (начало / середина / конец каждого плана).
                  {project.variant_set.critic_recommended_index ? (
                    <> Рекомендация: вариант {project.variant_set.critic_recommended_index}.</>
                  ) : null}
                  {project.variant_set.critic_weak_spot ? (
                    <span className="block text-amber-700 dark:text-amber-300">
                      Слабое место рекомендации: {project.variant_set.critic_weak_spot}
                    </span>
                  ) : null}
                </p>
              </div>
              <span className="rounded-full bg-background/70 px-2 py-0.5 text-[11px] text-muted-foreground">
                {project.variant_set.status}
              </span>
            </div>
            <div className="mt-3 grid gap-3 md:grid-cols-3">
              {(project.variant_set.variants || []).map((variant) => (
                <div
                  key={variant.id}
                  className={cn(
                    "overflow-hidden rounded-xl border bg-background/70",
                    variant.is_selected ? "border-emerald-500/60 ring-2 ring-emerald-500/20" : "border-border",
                  )}
                  data-testid={`variant-card-${variant.variant_index}`}
                >
                  <div className="flex items-start justify-between gap-2 px-2.5 pt-2.5">
                    <div className="min-w-0">
                      <div className="text-xs font-semibold">
                        Вариант {variant.variant_index} · {variant.title}
                      </div>
                      <div className="mt-0.5 line-clamp-3 text-[10px] leading-relaxed text-muted-foreground">
                        {variant.dramaturgy}
                      </div>
                    </div>
                    {variant.is_critic_recommended && (
                      <span className="shrink-0 rounded-full bg-emerald-500/15 px-1.5 py-0.5 text-[9px] font-medium text-emerald-600">
                        критик
                      </span>
                    )}
                  </div>
                  {variant.contact_sheet?.url ? (
                    <a
                      href={variant.contact_sheet.url}
                      target="_blank"
                      rel="noreferrer"
                      className="mt-2 block overflow-hidden border-y border-border/70 bg-black"
                      data-testid={`variant-contact-sheet-${variant.variant_index}`}
                    >
                      {/* eslint-disable-next-line @next/next/no-img-element */}
                      <img
                        src={variant.contact_sheet.url}
                        alt={`Вариант ${variant.variant_index}: начало/середина/конец`}
                        className="aspect-[16/10] w-full object-cover"
                      />
                    </a>
                  ) : (
                    <div className="mt-2 flex aspect-[16/10] items-center justify-center border-y border-border/70 bg-muted/30 text-[11px] text-muted-foreground">
                      {variant.status === "control_rendering" || variant.status === "draft"
                        ? "Control-кадры готовятся…"
                        : variant.error || "Нет контрольных кадров"}
                    </div>
                  )}
                  <div className="flex flex-wrap items-center gap-2 p-2.5">
                    <Button
                      size="sm"
                      variant={variant.is_selected ? "default" : "outline"}
                      onClick={() => onSelectVariant(project, variant.id)}
                      disabled={busyId !== null || project.variant_set?.status !== "ready"}
                      data-testid={`button-select-variant-${variant.variant_index}`}
                    >
                      {variant.is_selected ? "Выбран" : "Выбрать другой"}
                    </Button>
                    {variant.metrics ? (
                      <span className="text-[10px] text-muted-foreground">
                        motion {Number(variant.metrics.mean_motion_strength || 0).toFixed(2)} · key {Number(variant.metrics.min_key_intensity || 0).toFixed(2)}
                      </span>
                    ) : null}
                  </div>
                </div>
              ))}
            </div>
            {project.variant_set.comparison ? (
              <div className="mt-2 text-[11px] text-muted-foreground">
                Время: 3 варианта {project.variant_set.comparison.three_variants?.time_s ?? "—"} c ·
                в среднем на вариант {project.variant_set.comparison.one_variant_average?.time_s ?? "—"} c ·
                стоимость: {project.variant_set.comparison.three_variants?.cost_usd ?? "—"} USD
              </div>
            ) : null}
          </div>
        ) : (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-dashed border-border/70 px-3 py-2 text-[11px] text-muted-foreground">
            <span>Нужны три варианта с разной драматургией и критик по кадрам?</span>
            <Button
              size="sm"
              variant="outline"
              onClick={() => onStartVariants(project)}
              disabled={busyId !== null || project.status === "cancelled"}
              data-testid="button-start-variants"
            >
              {busyId === `variants:${project.project_id}` ? (
                <Loader2 className="mr-1 size-3.5 animate-spin" />
              ) : (
                <Sparkles className="mr-1 size-3.5" />
              )}
              Сделать 3 варианта
            </Button>
          </div>
        )}

        {archived && (
          <div className="flex flex-wrap items-center gap-2 rounded-lg border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-xs text-amber-700 dark:text-amber-300">
            <Layers className="size-3.5" />
            Открыта архивная версия {revisionNo}. Текущая версия — {currentRevision}.
            <button type="button" className="underline" onClick={() => setSelectedRevision(currentRevision)}>
              Вернуться к текущей
            </button>
          </div>
        )}

        {revision?.changes && (revision.changes.changes?.length ?? 0) > 0 && (
          <div className="rounded-xl border border-amber-500/30 bg-amber-500/5 px-3 py-2.5" data-testid="revision-changes">
            <div className="flex items-center gap-1.5 text-xs font-semibold text-amber-800 dark:text-amber-300">
              <Sparkles className="size-3.5" /> Что изменилось в версии {revisionNo}
            </div>
            <ul className="mt-1.5 space-y-1 text-[11px] leading-relaxed">
              {(revision.changes.changes || []).map((group, gi) => (
                <li key={gi} className="flex flex-wrap gap-1">
                  {group.shot_id && <b>План {group.shot_index}:</b>}
                  {group.items.map((item, ii) => (
                    <span key={ii} className="text-muted-foreground">
                      {item.label}: <span className="line-through opacity-60">{item.from}</span>{" → "}
                      <span className="font-medium text-foreground">{item.to}</span>
                      {ii < group.items.length - 1 ? ";" : ""}
                    </span>
                  ))}
                </li>
              ))}
            </ul>
          </div>
        )}

        {revision?.script?.steps?.length ? (
          <div className="rounded-xl border border-border bg-background/40 p-3" data-testid="storyboard-script">
            <div className="flex flex-wrap items-baseline justify-between gap-2">
              <div className="flex items-center gap-1.5 text-xs font-semibold">
                <BookOpen className="size-3.5 text-primary" /> Сценарий с таймингом
              </div>
              <span className="text-[11px] text-muted-foreground">
                {revision.shots.length} {plansWord(revision.shots.length)} · {sec(revision.script.duration_ms || revision.duration_ms || 15000)}
              </span>
            </div>
            {revision.script.logline && (
              <p className="mt-1.5 text-xs italic leading-relaxed text-foreground/80">{revision.script.logline}</p>
            )}
            <ol className="mt-2 space-y-1.5">
              {revision.script.steps.map((step) => (
                <li key={step.shot_id}>
                  <button
                    type="button"
                    onClick={() => setExpandedShot(expandedShot === step.shot_id ? null : step.shot_id)}
                    className={cn(
                      "flex w-full items-start gap-2 rounded-lg border px-2.5 py-2 text-left transition-colors",
                      expandedShot === step.shot_id ? "border-primary/50 bg-primary/5" : "border-border/70 bg-background/50 hover:bg-muted/40",
                    )}
                    data-testid={`script-step-${step.shot_id}`}
                  >
                    <span className="shrink-0 rounded bg-muted px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground">
                      {step.time_label}
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="text-[11px] font-semibold">
                        План {step.index}{step.title ? ` · ${step.title}` : ""}
                      </span>
                      <span className="block text-[11px] leading-relaxed text-muted-foreground">
                        {step.action}
                      </span>
                      <span className="mt-0.5 block text-[10px] text-muted-foreground">
                        {step.camera_summary || step.camera_motion}{step.shot_size_label ? ` · ${step.shot_size_label}` : ""}
                      </span>
                      {step.motion_note && (
                        <span className="mt-0.5 block text-[10px] text-amber-700 dark:text-amber-300">
                          {step.motion_note}
                        </span>
                      )}
                    </span>
                  </button>
                </li>
              ))}
            </ol>
            {revision.script.visual_intent && (
              <details className="mt-2 text-[11px] text-muted-foreground">
                <summary className="cursor-pointer select-none font-medium text-foreground/80">
                  Замысел и визуальный тон
                </summary>
                <p className="mt-1 leading-relaxed">{revision.script.visual_intent}</p>
              </details>
            )}
          </div>
        ) : null}

        <div>
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <div className="text-xs font-medium uppercase tracking-wider text-muted-foreground">
              План · {revision?.shots.length || 0} {plansWord(revision?.shots.length || 0)} · {sec(revision?.duration_ms || 15000)}
            </div>
            <span className="text-[11px] text-muted-foreground">Нажмите на карточку, чтобы раскрыть детали</span>
          </div>
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {(revision?.shots || []).map((shot) => {
              const isDark = darkShots.has(shot.shot_id)
              const isChanged = changedShotIds.has(shot.shot_id)
              const expanded = expandedShot === shot.shot_id
              return (
                <div
                  key={shot.shot_id}
                  className={cn(
                    "rounded-xl border bg-background/60 p-2.5 transition-colors",
                    expanded ? "border-primary/60 ring-1 ring-primary/30" : "border-border",
                    isChanged && "border-amber-500/50",
                    isDark && "border-amber-500/50",
                  )}
                  data-testid={`shot-card-${shot.shot_id}`}
                >
                  <button
                    type="button"
                    className="block w-full text-left"
                    onClick={() => setExpandedShot(expanded ? null : shot.shot_id)}
                  >
                    <ShotSchematic shot={shot} dark={isDark} />
                    <div className="mt-2 flex flex-wrap items-center gap-1.5">
                      <span className="whitespace-nowrap text-xs font-semibold">План {shot.index}</span>
                      <span className="rounded bg-muted px-1.5 py-0.5 text-[10px] text-muted-foreground">{shot.shot_size_label}</span>
                      {isChanged && <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300">Изменён</span>}
                    </div>
                    <p className="mt-1 line-clamp-2 text-xs text-muted-foreground">{shot.purpose}</p>
                    <div className="mt-1.5 flex items-center justify-between gap-2 text-[11px]">
                      <span className="inline-flex shrink-0 items-center gap-1 font-mono text-[10px] text-muted-foreground">
                        <Clock className="size-3" /> {clock(shot.start_ms)}–{clock(shot.end_ms)}
                      </span>
                      <span className="truncate text-right font-medium text-foreground/80">{shot.camera_motion}</span>
                    </div>
                  </button>

                  {isDark && (
                    <div className="mt-2 flex flex-wrap items-center gap-2 rounded-lg border border-amber-500/35 bg-amber-500/10 px-2 py-1.5 text-[11px] text-amber-800 dark:text-amber-200">
                      <AlertTriangle className="size-3.5 shrink-0" />
                      <span className="min-w-0 flex-1">Проверка отмечает тёмный кадр</span>
                      <button
                        type="button"
                        onClick={() => fixLightPrompt(shot)}
                        className="inline-flex items-center gap-1 rounded-md border border-amber-500/40 bg-background px-2 py-0.5 font-medium hover:bg-amber-500/10"
                        data-testid={`fix-light-${shot.shot_id}`}
                      >
                        <Wrench className="size-3" /> Исправить свет
                      </button>
                    </div>
                  )}

                  {expanded && (
                    <div className="mt-2 space-y-1.5 border-t border-border/70 pt-2 text-[11px] text-muted-foreground">
                      <div className="grid grid-cols-2 gap-x-2 gap-y-1">
                        <span>Время</span><span className="text-foreground">{(shot.start_ms / 1000).toFixed(1)}–{(shot.end_ms / 1000).toFixed(1)} с</span>
                        <span>Цель камеры</span><span className="text-foreground">{String(shot.camera?.target || "—")}</span>
                        <span>Движение</span><span className="text-foreground">{shot.camera_summary}</span>
                        <span>Свет</span><span className="text-foreground">{shot.lighting?.key_intensity ?? "—"} / {shot.lighting?.key_direction_deg ?? "—"}°</span>
                        <span>Переход</span><span className="text-foreground">{shot.transition || "cut"}</span>
                      </div>
                      {isDark && qa?.dark_frames?.length ? (
                        <p className="text-amber-700 dark:text-amber-300">QA-кадры: {qa.dark_frames.join(", ")}</p>
                      ) : null}
                      <button
                        type="button"
                        onClick={() => editShotPrompt(shot)}
                        className="mt-1 inline-flex items-center gap-1 rounded-md border border-border bg-background px-2 py-1 font-medium text-foreground hover:bg-muted"
                        data-testid={`edit-shot-${shot.shot_id}`}
                      >
                        <Pencil className="size-3" /> Изменить этот план
                      </button>
                    </div>
                  )}
                </div>
              )
            })}
          </div>
        </div>

        {/* Общая шкала 15 секунд */}
        <div>
          <div className="mb-1 flex items-center justify-between text-[11px] text-muted-foreground">
            <span>Общая шкала · {sec(revision?.duration_ms || 15000)}</span>
            <span>{revision?.aspect_ratio || "16:9"}</span>
          </div>
          <div className="flex h-7 overflow-hidden rounded-lg border border-border bg-muted/40" data-testid="storyboard-timeline">
            {(revision?.shots || []).map((shot, i) => (
              <button
                key={shot.shot_id}
                type="button"
                title={`План ${shot.index}: ${shot.purpose}`}
                onClick={() => setExpandedShot(shot.shot_id)}
                className="flex min-w-0 items-center justify-center border-r border-background/70 px-1 text-[10px] font-semibold text-slate-950 last:border-r-0"
                style={{ width: `${(shot.duration_ms / (revision?.duration_ms || 15000)) * 100}%`, background: SHOT_COLORS[i % SHOT_COLORS.length] }}
              >
                {shot.index}
              </button>
            ))}
          </div>
          <div className="mt-1 flex justify-between text-[10px] text-muted-foreground">
            <span>0.0 с</span>
            <span>{(revision?.duration_ms || 15000) / 2000} с</span>
            <span>{sec(revision?.duration_ms || 15000)}</span>
          </div>
        </div>

        {/* Прогресс активного задания */}
        {previewJobs.length > 0 && (
          <div className="space-y-2" data-testid="storyboard-progress">
            {previewJobs.map((job) => (
              <ProgressBlock key={job.job_id || Math.random()} job={job} isFinal={job.profile === "final"} />
            ))}
          </div>
        )}
        {previewJobs.length === 0 && failedJob && (
          <div className="rounded-xl border border-red-500/40 bg-red-500/5 p-3 text-xs text-red-600" data-testid="storyboard-job-error">
            <div className="flex items-start gap-2">
              <AlertTriangle className="mt-0.5 size-4 shrink-0" />
              <div className="min-w-0 flex-1">
                Не удалось подготовить {failedJob.profile === "final" ? "финальное видео" : "черновик"}.
                {typeof failedJob.error === "string" ? ` ${failedJob.error}` : ""}
              </div>
              <Button size="sm" variant="outline" onClick={onRefresh} className="h-7 gap-1 text-xs">
                <RefreshCw className="size-3" /> Обновить
              </Button>
            </div>
          </div>
        )}
        {previewJobs.length === 0 && finalJobs.length > 0 && !previewJobs.some((j) => j.profile === "final") && (
          <div className="space-y-2">
            {finalJobs.map((job) => <ProgressBlock key={job.job_id || "final"} job={job} isFinal />)}
          </div>
        )}

        {/* Предложение сделать черновик по плану */}
        {draftProposal && draftProposal.status === "active" && revision?.is_current && project.status === "awaiting_approval" && (
          <div className="rounded-xl border border-primary/30 bg-primary/5 p-3" data-testid="proposal-draft">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="min-w-0">
                <div className="text-sm font-medium">{draftProposal.prompt || "Сделать черновик по этому плану?"}</div>
                <div className="mt-1 text-[11px] text-muted-foreground">
                  Достаточно одного выбора. Можно также просто написать «ОК» в чат.
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <Button
                  size="sm"
                  onClick={() => onDecide(project, draftProposal)}
                  disabled={busyId === draftProposal.id}
                  data-testid="button-make-draft"
                >
                  {busyId === draftProposal.id ? <Loader2 className="mr-1 size-3.5 animate-spin" /> : <Film className="mr-1 size-3.5" />}
                  Сделать черновик
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => onPrefillInput("Изменить план: ")}
                  data-testid="button-edit-plan"
                >
                  Изменить план
                </Button>
              </div>
            </div>
            {actionError && <div className="mt-2 text-xs text-red-600">{actionError}</div>}
          </div>
        )}
        {draftProposal?.status === "accepted" && revision?.is_current && !preview && previewJobs.length === 0 && (
          <div className="flex items-center gap-2 rounded-lg border border-emerald-500/25 bg-emerald-500/5 px-3 py-2 text-xs text-emerald-700 dark:text-emerald-300">
            <Check className="size-3.5" /> Черновик согласован. Результат появится здесь автоматически.
          </div>
        )}

        {/* Готовый draft: плеер, кадры, QA */}
        {preview && (
          <div className="space-y-3 rounded-xl border border-border bg-background/40 p-3" data-testid="storyboard-preview">
            <div className="flex flex-wrap items-center gap-2">
              <div className="flex items-center gap-1.5 text-sm font-semibold">
                <Video className="size-4 text-primary" /> Черновик версии {revisionNo}
              </div>
              {gateBlocked ? (
                <span className="rounded-full bg-red-500/15 px-2 py-0.5 text-[11px] font-medium text-red-600">
                  гейт качества: не принят
                </span>
              ) : preview.qa?.verdict && (
                <span className={cn(
                  "rounded-full px-2 py-0.5 text-[11px] font-medium",
                  preview.qa.verdict === "pass" ? "bg-emerald-500/15 text-emerald-600" : "bg-amber-500/15 text-amber-700 dark:text-amber-300",
                )}>
                  проверка: {preview.qa.verdict}
                </span>
              )}
            </div>
            {gateBlocked ? (
              <div
                className="space-y-2 rounded-lg border border-red-500/35 bg-red-500/5 p-3 text-xs text-red-800 dark:text-red-200"
                data-testid="storyboard-quality-blocked"
              >
                <div className="flex items-start gap-2">
                  <AlertTriangle className="mt-0.5 size-4 shrink-0" />
                  <div className="min-w-0 flex-1">
                    <div className="font-semibold">Черновик не принят гейтом качества</div>
                    <p className="mt-1 leading-snug">
                      {previewGate?.note || preview.qa?.note || "Техническая проверка нашла брак — черновик не отдаётся как готовый результат."}
                    </p>
                    {preview.qa?.dark_frames?.length ? (
                      <p className="mt-1">Тёмные кадры: {preview.qa.dark_frames.join(", ")}.</p>
                    ) : null}
                    {gateErrors.length > 0 && (
                      <ul className="mt-1.5 list-disc space-y-0.5 pl-4">
                        {gateErrors.slice(0, 6).map((err, idx) => (
                          <li key={`${err.code || "gate"}-${idx}`}>{err.message || err.code}</li>
                        ))}
                      </ul>
                    )}
                  </div>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={() => onPrefillInput(`Исправь черновик версии ${revisionNo}: `)}
                    data-testid="button-fix-blocked-draft"
                  >
                    <Wrench className="mr-1 size-3.5" /> Исправить черновик
                  </Button>
                  <span className="text-[11px] opacity-80">Видео скрыто как брак; нужна новая версия и повторный черновик.</span>
                </div>
              </div>
            ) : (
              <>
            {preview.video ? (
              videoError ? (
                <div className="flex aspect-video flex-col items-center justify-center gap-2 rounded-lg border border-dashed border-red-500/40 bg-red-500/5 p-4 text-center text-xs text-red-600">
                  <AlertTriangle className="size-5" /> Не удалось загрузить видео
                  <button
                    type="button"
                    className="underline"
                    onClick={() => { setVideoError(false); setVideoAttempt((v) => v + 1); onRefresh() }}
                  >
                    Повторить загрузку
                  </button>
                </div>
              ) : (
                <video
                  key={`${preview.job_id}-${videoAttempt}`}
                  ref={videoRef}
                  src={`${preview.video.url}${preview.video.url.includes("?") ? "&" : "?"}retry=${videoAttempt}`}
                  controls
                  playsInline
                  preload="metadata"
                  poster={preview.contact_sheet?.url}
                  className="aspect-video w-full rounded-lg border border-border bg-black"
                  onError={() => setVideoError(true)}
                  data-testid="storyboard-video"
                >
                  Ваш браузер не поддерживает видео.
                </video>
              )
            ) : (
              <div className="flex flex-wrap items-center gap-2 rounded-lg border border-amber-500/35 bg-amber-500/5 p-3 text-xs text-amber-700 dark:text-amber-300" data-testid="storyboard-video-error">
                <AlertTriangle className="size-4" />
                <span className="min-w-0 flex-1">
                  Видео пока недоступно{preview.error || preview.qa?.publish_error ? `: ${preview.error || preview.qa?.publish_error}` : ""}.
                </span>
                <Button size="sm" variant="outline" onClick={onRefresh} className="h-7 gap-1 text-xs">
                  <RefreshCw className="size-3" /> Повторить загрузку
                </Button>
              </div>
            )}

            {(preview.frames || []).length > 0 && (
              <div>
                <div className="mb-1.5 flex items-center justify-between text-[11px] text-muted-foreground">
                  <span>Контрольные кадры</span>
                  <span>Нажмите на кадр — плеер перейдёт к нему</span>
                </div>
                <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
                  {preview.frames.map((frame) => {
                    const shot = revision?.shots.find((s) => s.shot_id === frame.shot_id)
                    return (
                      <button
                        key={frame.frame}
                        type="button"
                        onClick={() => jumpToFrame(frame)}
                        className={cn(
                          "group relative overflow-hidden rounded-lg border text-left transition-all",
                          activeFrame === frame.frame ? "border-primary ring-2 ring-primary/30" : "border-border hover:border-primary/50",
                        )}
                        data-testid={`control-frame-${frame.frame}`}
                      >
                        <ShotImage frame={frame} alt={`Кадр ${frame.frame}`} />
                        <div className="bg-background/90 px-1.5 py-1.5">
                          <div className="flex items-center justify-between gap-1 text-[10px]">
                            <span className="truncate font-medium">
                              {shot ? `План ${shot.index}` : frame.shot_id || "Кадр"} · {frame.time_label}
                            </span>
                            <span className="shrink-0 text-muted-foreground">#{frame.frame}</span>
                          </div>
                          {frame.action && (
                            <p
                              className="mt-0.5 text-[10px] leading-snug text-muted-foreground"
                              data-testid={`control-frame-action-${frame.frame}`}
                            >
                              {frame.action}
                            </p>
                          )}
                        </div>
                      </button>
                    )
                  })}
                </div>
              </div>
            )}

            {preview.qa?.note && (
              <div className={cn(
                "flex flex-wrap items-center gap-2 rounded-lg border px-3 py-2 text-xs",
                preview.qa.dark_frames?.length
                  ? "border-amber-500/35 bg-amber-500/5 text-amber-800 dark:text-amber-200"
                  : "border-emerald-500/25 bg-emerald-500/5 text-emerald-700 dark:text-emerald-300",
              )}>
                {preview.qa.dark_frames?.length ? <AlertTriangle className="size-3.5 shrink-0" /> : <Check className="size-3.5 shrink-0" />}
                <span className="min-w-0 flex-1">
                  {preview.qa.note}
                  {preview.qa.dark_frames?.length ? ` (кадры: ${preview.qa.dark_frames.join(", ")}).` : ""}
                </span>
              </div>
            )}

            {/* Под показанным черновиком: Исправить / Сделать финальное видео */}
            {revision?.is_current && project.status === "review" && (
              <div className="space-y-2 border-t border-border/70 pt-3">
                {finalProposal && finalProposal.status === "active" ? (
                  <div className="rounded-xl border border-primary/30 bg-primary/5 p-3" data-testid="proposal-final">
                    <div className="flex flex-wrap items-start justify-between gap-3">
                      <div className="min-w-0 flex-1">
                        <div className="text-sm font-medium">{finalProposal.prompt || "Сделать финальное видео?"}</div>
                        <div className="mt-1 text-[11px] text-muted-foreground">
                          Кнопка сама является отдельным разрешением на эту версию — второй диалог не потребуется.
                        </div>
                        <div className="mt-1.5 flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-muted-foreground">
                          <span>Качество: {finalProposal.quality_note || preview.qa?.note || "техническая проверка не выявила блокеров для запуска"}</span>
                          <span>Оценка времени: {finalProposal.estimate_text || project.final_estimate || "время пока неизвестно"}</span>
                        </div>
                      </div>
                      <div className="flex flex-wrap items-center gap-2">
                        <Button
                          size="sm"
                          onClick={() => onDecide(project, finalProposal)}
                          disabled={busyId === finalProposal.id}
                          data-testid="button-make-final"
                        >
                          {busyId === finalProposal.id ? <Loader2 className="mr-1 size-3.5 animate-spin" /> : <Sparkles className="mr-1 size-3.5" />}
                          Сделать финальное видео
                        </Button>
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={() => onPrefillInput(`Исправь черновик версии ${revisionNo}: `)}
                          data-testid="button-fix-draft"
                        >
                          <Wrench className="mr-1 size-3.5" /> Исправить
                        </Button>
                      </div>
                    </div>
                    {actionError && <div className="mt-2 text-xs text-red-600">{actionError}</div>}
                  </div>
                ) : (
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-[11px] text-muted-foreground">
                      {finalProposal?.status === "accepted" ? "Финальное видео запускается…" : "Хотите изменить черновик перед финалом?"}
                    </span>
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={() => onPrefillInput(`Исправь черновик версии ${revisionNo}: `)}
                      data-testid="button-fix-draft"
                    >
                      <Wrench className="mr-1 size-3.5" /> Исправить
                    </Button>
                  </div>
                )}
              </div>
            )}
              </>
            )}
          </div>
        )}

        {/* Технические подробности: обычному пользователю не нужны */}
        <details className="group rounded-lg border border-border/60 bg-background/30 px-3 py-2 text-[11px] text-muted-foreground">
          <summary className="flex cursor-pointer list-none items-center gap-1.5 text-xs font-medium text-muted-foreground">
            <ChevronDown className="size-3.5 group-open:hidden" />
            <ChevronUp className="hidden size-3.5 group-open:block" />
            Технические подробности и ID
          </summary>
          <div className="mt-2 grid gap-1 sm:grid-cols-2">
            <span>project_id</span><code className="break-all">{project.project_id}</code>
            <span>revision</span><span>{revisionNo} / текущая {project.current_revision ?? "—"}</span>
            <span>storyboard_hash</span><code className="break-all">{revision?.storyboard_hash}</code>
            <span>proposal</span><code className="break-all">{finalProposal?.id || draftProposal?.id || "—"}</code>
            <span>Черновик</span><code className="break-all">{preview?.job_id || "ещё не готов"}</code>
            <span>QA</span><span>{preview?.qa?.verdict || "—"}</span>
          </div>
          {project.original_request && <p className="mt-2">Запрос: {project.original_request}</p>}
        </details>
      </div>
    </section>
  )
}

export function StoryboardWorkspace({
  conversationId,
  refreshKey,
  onPrefillInput,
  onRefreshMessages,
}: {
  conversationId: string | null
  refreshKey?: number
  onPrefillInput: (text: string) => void
  onRefreshMessages?: () => void | Promise<void>
}) {
  const [data, setData] = useState<ConversationStoryboard | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busyId, setBusyId] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  const inflightRef = useRef(false)

  const load = useCallback(async () => {
    if (!conversationId || inflightRef.current) return
    inflightRef.current = true
    try {
      const res = await fetch(`/api/storyboard/conversations/${conversationId}`, { cache: "no-store" })
      if (res.status === 401 || res.status === 404) {
        setData(null)
        setError(null)
        return
      }
      const payload = await res.json()
      if (!res.ok) throw new Error(proposalError(payload))
      setError(null)
      setData(payload)
    } catch (e: any) {
      setError(e?.message || "Не удалось обновить раскадровку")
    } finally {
      inflightRef.current = false
    }
  }, [conversationId])

  useEffect(() => {
    setData(null)
    setError(null)
    if (conversationId) void load()
  }, [conversationId, refreshKey, load])

  const hasActiveRender = !!data?.projects?.some((p) =>
    p.status === "rendering" || p.revisions.some((r) =>
      (r.render_jobs || []).some((j) => j.state === "queued" || j.state === "running"),
    ),
  )
  useEffect(() => {
    if (!conversationId) return
    // Пока идёт операция — обновляем часто, чтобы плеер появился сам; статичные
    // карточки не дёргаем каждые 2.5 с.
    const interval = hasActiveRender ? 1800 : 8000
    const iv = setInterval(() => {
      if (typeof document === "undefined" || document.visibilityState === "visible") void load()
    }, interval)
    return () => clearInterval(iv)
  }, [conversationId, load, hasActiveRender])

  async function decide(project: Project, proposal: Proposal) {
    if (!conversationId || busyId) return
    setBusyId(proposal.id)
    setActionError(null)
    try {
      const eventId = typeof crypto !== "undefined" && "randomUUID" in crypto
        ? `button:${proposal.id}:${crypto.randomUUID()}`
        : `button:${proposal.id}:${Date.now()}`
      const res = await fetch(`/api/storyboard/proposals/${proposal.id}/decide`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ event_id: eventId, conversation_id: conversationId }),
      })
      const payload = await res.json()
      if (!res.ok) throw new Error(proposalError(payload))
      await load()
      await onRefreshMessages?.()
    } catch (e: any) {
      setActionError(e?.message || "Не удалось выполнить действие")
    } finally {
      setBusyId(null)
    }
  }

  async function startVariants(project: Project) {
    if (!conversationId || busyId) return
    setBusyId(`variants:${project.project_id}`)
    setActionError(null)
    try {
      const res = await fetch(`/api/storyboard/projects/${project.project_id}/variants`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          task_id: project.created_by_task_id,
          conversation_id: conversationId,
        }),
      })
      const payload = await res.json()
      if (!res.ok) throw new Error(payload?.detail?.error?.message || payload?.error || "Не удалось сделать 3 варианта")
      await load()
    } catch (e: any) {
      setActionError(e?.message || "Не удалось сделать 3 варианта")
    } finally {
      setBusyId(null)
    }
  }

  async function selectVariant(project: Project, variantId: string) {
    if (!conversationId || busyId || !project.variant_set) return
    setBusyId(`variant:${variantId}`)
    setActionError(null)
    try {
      const eventId = typeof crypto !== "undefined" && "randomUUID" in crypto
        ? `variant:${variantId}:${crypto.randomUUID()}`
        : `variant:${variantId}:${Date.now()}`
      const res = await fetch(`/api/storyboard/variants/${project.variant_set.id}/select`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ variant_id: variantId, event_id: eventId }),
      })
      const payload = await res.json()
      if (!res.ok) throw new Error(payload?.detail?.error?.message || payload?.error || "Не удалось выбрать вариант")
      await load()
    } catch (e: any) {
      setActionError(e?.message || "Не удалось выбрать вариант")
    } finally {
      setBusyId(null)
    }
  }

  if (!data || !Array.isArray(data.projects) || data.projects.length === 0) return null

  return (
    <div className="space-y-4" data-testid="storyboard-workspace">
      {data.projects.map((project) => (
        <ProjectStoryboard
          key={project.project_id}
          project={project}
          onDecide={decide}
          busyId={busyId}
          actionError={actionError}
          onPrefillInput={onPrefillInput}
          onRefresh={() => void load()}
          onSelectVariant={(p, variantId) => void selectVariant(p, variantId)}
          onStartVariants={(p) => void startVariants(p)}
        />
      ))}
      {error && (
        <div className="rounded-lg border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-xs text-amber-700 dark:text-amber-300">
          {error}
        </div>
      )}
    </div>
  )
}
