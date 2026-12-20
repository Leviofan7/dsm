import { NextRequest, NextResponse } from "next/server"
import { backendUrl, relayBackendResponse, sessionHeaders } from "@/lib/backend-proxy"

export const runtime = "nodejs"
export const dynamic = "force-dynamic"

type Context = { params: Promise<{ path: string[] }> }

async function proxy(req: NextRequest, context: Context) {
  const { path } = await context.params
  const route = path.join("/")
  const allowed = req.method === "POST" ? route === "run" :
    route === "status" || route === "runs" || /^media\/[a-f0-9]{32}\/[a-f0-9]{32}\.(png|jpg|webp)$/.test(route)
  if (!allowed) return NextResponse.json({ error: "Not found" }, { status: 404 })

  const controller = new AbortController()
  try {
    const res = await fetch(`${backendUrl()}/integrations/codex/${route}`, {
      method: req.method,
      headers: sessionHeaders(req, { json: req.method === "POST" }),
      body: req.method === "POST" ? await req.text() : undefined,
      signal: AbortSignal.any([req.signal, controller.signal]),
      cache: "no-store",
    })
    if (!res.ok || route === "status") return relayBackendResponse(res)
    if (!res.body) throw new Error("Empty response")
    const reader = res.body.getReader()
    const stream = new ReadableStream({
      async pull(target) {
        try {
          const { value, done } = await reader.read()
          if (done) target.close()
          else target.enqueue(value)
        } catch (error) {
          controller.abort()
          target.error(error)
        }
      },
      async cancel() {
        controller.abort()
        await reader.cancel().catch(() => {})
      },
    })
    return new NextResponse(stream, {
      headers: {
        "Content-Type": res.headers.get("content-type") || "application/octet-stream",
        "Cache-Control": "private, no-store, no-transform",
        "X-Accel-Buffering": "no",
        "X-Content-Type-Options": "nosniff",
      },
    })
  } catch {
    controller.abort()
    return NextResponse.json({ error: "Не удалось подключиться к backend" }, { status: 502 })
  }
}

export const GET = proxy
export const POST = proxy
