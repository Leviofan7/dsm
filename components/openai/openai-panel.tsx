"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import { Bot, Code2, ImageIcon, Loader2, RefreshCw, Send, Square, Video } from "lucide-react"
import ReactMarkdown from "react-markdown"
import remarkGfm from "remark-gfm"
import { Button } from "@/components/ui/button"
import { Textarea } from "@/components/ui/textarea"
import { cn } from "@/lib/utils"

type Mode = "chat" | "code" | "image"
type Message = { role: "user" | "assistant"; text: string; image?: string; commentary?: boolean }
type Status = {
  ready: boolean
  detail: string
  plan?: string
  models: { id: string; name: string; default: boolean }[]
}
type RunHistory = {
  task_id: string
  query: string
  status: string
  created_at: string | null
  summary?: string | null
  journal_status?: string | null
  artifacts: { id: string; kind: string; title: string; content_url: string; url?: string | null }[]
}

const modes = [
  { id: "chat" as const, label: "Чат", icon: Bot, hint: "Обсудить идею, задать вопрос или разобраться в проекте" },
  { id: "code" as const, label: "Codex", icon: Code2, hint: "Проверить код, предложить или внести изменения" },
  { id: "image" as const, label: "Изображения", icon: ImageIcon, hint: "Создать изображение через встроенный инструмент Codex" },
]

export function OpenAIPanel() {
  const [status, setStatus] = useState<Status | null>(null)
  const [checking, setChecking] = useState(false)
  const [mode, setMode] = useState<Mode>("chat")
  const [model, setModel] = useState("")
  const [allowWrite, setAllowWrite] = useState(false)
  const [prompt, setPrompt] = useState("")
  const [messages, setMessages] = useState<Message[]>([])
  const [running, setRunning] = useState(false)
  const [progress, setProgress] = useState("")
  const [error, setError] = useState("")
  const [runs, setRuns] = useState<RunHistory[]>([])
  const abort = useRef<AbortController | null>(null)
  const bottom = useRef<HTMLDivElement | null>(null)

  const check = useCallback(async () => {
    setChecking(true)
    setError("")
    try {
      const response = await fetch("/api/integrations/codex/status", { cache: "no-store" })
      const body = await response.json()
      if (!response.ok) throw new Error(body.error || "Не удалось проверить подключение")
      setStatus(body)
    } catch (e) {
      setStatus(null)
      setError(e instanceof Error ? e.message : "Ошибка подключения")
    } finally {
      setChecking(false)
    }
  }, [])

  const loadRuns = useCallback(async () => {
    try {
      const response = await fetch("/api/integrations/codex/runs", { cache: "no-store" })
      if (!response.ok) return
      const body = await response.json()
      setRuns(Array.isArray(body.runs) ? body.runs : [])
    } catch { /* история не критична для самого чата */ }
  }, [])

  useEffect(() => { void check(); void loadRuns(); return () => abort.current?.abort() }, [check, loadRuns])
  useEffect(() => { bottom.current?.scrollIntoView({ behavior: "smooth" }) }, [messages, progress])

  async function submit() {
    if (!prompt.trim() || running || !status?.ready) return
    const controller = new AbortController()
    abort.current = controller
    const text = prompt.trim()
    let budget = 64000
    const history = messages.filter(m => !m.commentary && !m.image && m.text).slice(-24).reverse()
      .flatMap(m => {
        const content = m.text.slice(0, 16000)
        if (content.length > budget) return []
        budget -= content.length
        return [{ role: m.role, content }]
      }).reverse()
    setMessages(previous => [...previous, { role: "user", text }])
    setPrompt("")
    setRunning(true)
    setError("")
    setProgress("Подключение к Codex…")
    let finished = false
    try {
      const response = await fetch("/api/integrations/codex/run", {
        method: "POST", headers: { "Content-Type": "application/json" }, signal: controller.signal,
        body: JSON.stringify({ prompt: text, history, mode, model: model || null, allow_write: mode === "code" && allowWrite }),
      })
      if (!response.ok) {
        const body = await response.json()
        throw new Error(body.error || "Codex не принял запрос")
      }
      if (!response.body) throw new Error("Пустой ответ backend")
      const reader = response.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ""
      while (true) {
        const { value, done } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        let boundary: number
        while ((boundary = buffer.indexOf("\n\n")) >= 0) {
          const block = buffer.slice(0, boundary)
          buffer = buffer.slice(boundary + 2)
          const data = block.split("\n").filter(line => line.startsWith("data: ")).map(line => line.slice(6)).join("\n")
          if (!data) continue
          const event = JSON.parse(data)
          if (event.type === "started") setProgress("Codex выполняет запрос…")
          if (event.type === "message" && event.text) {
            setMessages(previous => [...previous, { role: "assistant", text: event.text, commentary: event.phase === "commentary" }])
          }
          if (event.type === "image") setMessages(previous => [...previous, { role: "assistant", text: "", image: event.url }])
          if (event.type === "error") { setError(event.message); finished = true }
          if (event.type === "done") finished = true
        }
      }
      if (!finished) throw new Error("Соединение прервано до завершения ответа. Повторите запрос.")
    } catch (e) {
      setError(controller.signal.aborted ? "Задача остановлена. Уже выполненные изменения сохранены." :
        e instanceof Error ? e.message : "Не удалось выполнить запрос")
    } finally {
      controller.abort()
      abort.current = null
      setRunning(false)
      setProgress("")
      void loadRuns()
    }
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <header className="border-b border-border px-5 py-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h1 className="text-xl font-semibold">OpenAI в Contextus</h1>
            <p className="mt-1 text-sm text-muted-foreground">Чат, код и изображения через вашу подписку ChatGPT / Codex</p>
          </div>
          <Button variant="outline" size="sm" onClick={() => void check()} disabled={checking || running}>
            {checking ? <Loader2 className="mr-2 size-4 animate-spin" /> : <RefreshCw className="mr-2 size-4" />}
            Проверить подключение
          </Button>
        </div>
        <p role="status" className={cn("mt-3 text-sm", status?.ready ? "text-emerald-600" : "text-muted-foreground")}>
          {checking ? "Проверяю вход в ChatGPT…" : status?.detail}
          {status?.ready && status.plan ? ` Тариф: ${status.plan}.` : ""}
        </p>
        {status && !status.ready && (
          <p className="mt-2 text-sm text-muted-foreground">
            В терминале, где работает backend, выполните <code>codex login</code>.
            Для Docker: <code>docker compose exec fastapi_backend codex login --device-auth</code>.
          </p>
        )}
      </header>

      <div className="flex flex-wrap gap-2 border-b border-border px-5 py-3" aria-label="Режим работы">
        {modes.map(item => (
          <Button key={item.id} variant={mode === item.id ? "default" : "outline"} disabled={running}
            aria-pressed={mode === item.id} onClick={() => { setMode(item.id); setAllowWrite(false); setError("") }}>
            <item.icon className="mr-2 size-4" />{item.label}
          </Button>
        ))}
        <Button variant="outline" disabled title="Sora Videos API закрыт; интеграция видео недоступна">
          <Video className="mr-2 size-4" />Видео — недоступно
        </Button>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto px-5 py-5">
        <div className="mx-auto max-w-4xl space-y-4">
          {messages.length === 0 && (
            <div className="rounded-xl border border-border bg-muted/20 p-6">
              <h2 className="font-medium">{modes.find(item => item.id === mode)?.hint}</h2>
              <p className="mt-2 text-sm leading-6 text-muted-foreground">
                {mode === "image" ? "Опишите сюжет, стиль и формат. Доступность генерации зависит от вашего тарифа и возможностей установленного Codex." :
                  mode === "code" ? "Codex работает с папкой этого проекта. По умолчанию он читает файлы и предлагает изменения; разрешение на правки можно включить ниже." :
                  "На вопросы отвечает модель вашего аккаунта Codex. Можно обсуждать проект и анализировать его файлы в режиме чтения."}
              </p>
              <p className="mt-3 text-xs text-muted-foreground">Используются лимиты Codex и доступные кредиты по условиям аккаунта. Отдельный API-ключ не нужен.</p>
            </div>
          )}
          {messages.map((message, index) => (
            <article key={index} className={cn("rounded-lg border border-border p-4", message.role === "user" ? "ml-8 bg-muted/50" : "mr-4", message.commentary && "text-sm text-muted-foreground")}>
              <p className="mb-2 text-xs font-medium text-muted-foreground">{message.role === "user" ? "Вы" : message.commentary ? "Codex · ход работы" : "Codex"}</p>
              {message.image ? (
                <a href={message.image} target="_blank" rel="noreferrer">
                  {/* Authenticated local media; credentials never leave this origin. */}
                  <img src={message.image} alt="Сгенерированное изображение" className="max-h-[640px] rounded-md object-contain" />
                </a>
              ) : (
                <div className="break-words leading-7 [&_pre]:overflow-x-auto [&_pre]:rounded-md [&_pre]:bg-muted [&_pre]:p-3 [&_p]:mb-2 [&_ul]:list-disc [&_ul]:pl-5">
                  <ReactMarkdown remarkPlugins={[remarkGfm]}>{message.text}</ReactMarkdown>
                </div>
              )}
            </article>
          ))}
          {progress && <p className="flex items-center gap-2 text-sm text-muted-foreground" role="status"><Loader2 className="size-4 animate-spin" />{progress}</p>}
          {error && <p role="alert" className="rounded-md border border-destructive/30 bg-destructive/5 p-3 text-sm text-destructive">{error}</p>}
          {runs.length > 0 && (
            <details className="rounded-xl border border-border bg-muted/10 p-4">
              <summary className="cursor-pointer text-sm font-medium">История запусков Codex ({runs.length})</summary>
              <ul className="mt-3 space-y-3">
                {runs.map(run => (
                  <li key={run.task_id} className="border-t border-border/60 pt-2 first:border-t-0 first:pt-0">
                    <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                      {run.created_at && <span>{new Date(run.created_at).toLocaleString()}</span>}
                      <span>{run.journal_status || run.status}</span>
                    </div>
                    <p className="mt-0.5 break-words text-sm">{run.query}</p>
                    {run.summary && <p className="mt-1 line-clamp-2 text-xs text-muted-foreground">{run.summary}</p>}
                    {run.artifacts.length > 0 && (
                      <div className="mt-1 flex flex-wrap gap-2">
                        {run.artifacts.map(a => (
                          <a key={a.id} className="text-xs underline" href={`/api/artifacts/${a.id}/content`} target="_blank" rel="noreferrer">
                            {a.kind === "image" ? "Изображение" : (a.title || "Артефакт")}
                          </a>
                        ))}
                      </div>
                    )}
                  </li>
                ))}
              </ul>
            </details>
          )}
          <div ref={bottom} />
        </div>
      </div>

      <div className="border-t border-border px-5 py-4">
        <form className="mx-auto max-w-4xl space-y-3" onSubmit={event => { event.preventDefault(); void submit() }}>
          <div className="flex flex-wrap items-center gap-3 text-sm">
            <label className="flex items-center gap-2">Модель
              <select aria-label="Модель Codex" className="max-w-64 rounded-md border border-border bg-background px-2 py-1.5" value={model} onChange={event => setModel(event.target.value)} disabled={running}>
                <option value="">По умолчанию в Codex</option>
                {status?.models.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
              </select>
            </label>
            {mode === "code" && (
              <label className="flex items-center gap-2"><input type="checkbox" checked={allowWrite} disabled={running} onChange={event => setAllowWrite(event.target.checked)} />Разрешить правки файлов проекта</label>
            )}
            <Button type="button" variant="ghost" size="sm" className="ml-auto" disabled={running || !messages.length} onClick={() => { setMessages([]); setError("") }}>Новый диалог</Button>
          </div>
          <div className="flex items-end gap-2">
            <Textarea aria-label="Запрос для Codex" placeholder={mode === "image" ? "Опишите изображение…" : "Напишите запрос…"} value={prompt} maxLength={16000} onChange={event => setPrompt(event.target.value)} disabled={running} className="min-h-24 flex-1" />
            {running ? (
              <Button type="button" variant="outline" onClick={() => abort.current?.abort()}><Square className="mr-2 size-4" />Стоп</Button>
            ) : (
              <Button type="submit" disabled={!prompt.trim() || !status?.ready || checking}><Send className="mr-2 size-4" />Отправить</Button>
            )}
          </div>
          <p className="text-xs text-muted-foreground">Диалог на странице живёт до обновления; итог каждого запуска сохраняется как задача с артефактами (история ниже, аналитика и журнал работают). Доступ к панели — у администраторов.</p>
        </form>
      </div>
    </div>
  )
}
