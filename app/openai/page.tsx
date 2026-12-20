import { AppShell, MobileNav } from "@/components/app-shell"
import { OpenAIPanel } from "@/components/openai/openai-panel"

export default function OpenAIPage() {
  return (
    <AppShell>
      <MobileNav />
      <OpenAIPanel />
    </AppShell>
  )
}
