import { CircleCheck, LoaderCircle, MapPin, Siren, UserRound } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router'
import { z } from 'zod'
import { appClient, errorMessage } from '@/api/app-client'
import { Button } from '@/components/ui/button'

const sosAlertSchema = z.object({
  activation_id: z.string(),
  user_id: z.number().int(),
  user_name: z.string(),
  location_text: z.string().nullable(),
  activated_at: z.string(),
})
type SosAlert = z.infer<typeof sosAlertSchema>

/** How often every admin page asks for new SOS alerts, and how often an open one beeps again. */
const CHECK_EVERY_MS = 5_000
const BEEP_AGAIN_MS = 30_000

/** A short two-tone alarm (no sound file). Browsers play it only after the admin has clicked the page once. */
function beep() {
  try {
    const ctx = new AudioContext()
    ;[880, 660, 880].forEach((hz, i) => {
      const tone = ctx.createOscillator()
      const gain = ctx.createGain()
      tone.frequency.value = hz
      gain.gain.value = 0.15
      tone.connect(gain).connect(ctx.destination)
      tone.start(ctx.currentTime + i * 0.25)
      tone.stop(ctx.currentTime + i * 0.25 + 0.2)
    })
    window.setTimeout(() => void ctx.close(), 1_000)
  } catch {
    // no sound available: the red alert still shows
  }
}

function timeText(iso: string): string {
  const when = new Date(iso)
  const minutes = Math.max(0, Math.round((Date.now() - when.getTime()) / 60_000))
  const clock = when.toLocaleTimeString('en-PH', { hour: 'numeric', minute: '2-digit', timeZone: 'Asia/Manila' })
  return minutes < 1 ? `${clock} (just now)` : `${clock} (${minutes} min ago)`
}

/**
 * Emergency SOS alerts inside the admin account (instead of an email to the admin's Gmail).
 * Shown at the top of every admin page until an administrator presses "I'm handling it",
 * which clears it for every admin and tells the person on their SOS screen.
 */
export function AdminSosAlerts() {
  const [alerts, setAlerts] = useState<SosAlert[]>([])
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const heard = useRef(new Set<string>())
  const lastBeep = useRef(0)

  const check = useCallback(async () => {
    try {
      const response = await appClient.get('/admin/sos/alerts')
      const open = sosAlertSchema.array().parse(response.data)
      const fresh = open.some((a) => !heard.current.has(a.activation_id))
      open.forEach((a) => heard.current.add(a.activation_id))
      if (open.length && (fresh || Date.now() - lastBeep.current > BEEP_AGAIN_MS)) {
        lastBeep.current = Date.now()
        beep()
      }
      setAlerts(open)
    } catch {
      // keep what is shown; the next check tries again
    }
  }, [])

  useEffect(() => {
    const first = window.setTimeout(() => void check(), 0)
    const timer = window.setInterval(() => void check(), CHECK_EVERY_MS)
    const onShow = () => document.visibilityState === 'visible' && void check()
    document.addEventListener('visibilitychange', onShow)
    return () => {
      window.clearTimeout(first)
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', onShow)
    }
  }, [check])

  useEffect(() => {
    if (!alerts.length) return
    const title = document.title
    document.title = `(${alerts.length}) SOS - ${title}`
    return () => { document.title = title }
  }, [alerts.length])

  const handle = async (activationId: string) => {
    setBusy(activationId)
    setError(null)
    try {
      await appClient.post(`/admin/sos/alerts/${encodeURIComponent(activationId)}/handled`)
      setAlerts((list) => list.filter((a) => a.activation_id !== activationId))
    } catch (err) {
      setError(errorMessage(err, 'Could not mark this SOS as handled. Please try again.'))
    } finally {
      setBusy(null)
    }
  }

  if (!alerts.length) return null
  return (
    <section role="alert" aria-label="Emergency SOS alerts" className="flex flex-col gap-3">
      {alerts.map((a) => (
        <div key={a.activation_id}
          className="border-destructive bg-destructive/10 flex flex-wrap items-center justify-between gap-4 rounded-xl border-2 p-4">
          <div className="flex min-w-0 flex-1 items-start gap-3">
            <Siren className="text-destructive mt-1 size-8 shrink-0 animate-pulse" aria-hidden />
            <div className="min-w-0">
              <p className="text-destructive text-xl font-bold">Emergency SOS: {a.user_name} needs help</p>
              <p className="flex items-start gap-1 break-words">
                <MapPin className="mt-0.5 size-4 shrink-0" aria-hidden />
                {a.location_text ?? 'No address on file. Please call them to find out where they are.'}
              </p>
              <p className="text-muted-foreground text-sm">Pressed at {timeText(a.activated_at)}</p>
            </div>
          </div>
          <div className="flex flex-wrap gap-2">
            <Button variant="outline" asChild>
              <Link to={`/admin/users/${a.user_id}`}><UserRound aria-hidden /> Contacts and details</Link>
            </Button>
            <Button className="bg-destructive hover:bg-destructive/90 text-white" disabled={busy === a.activation_id}
              onClick={() => void handle(a.activation_id)}>
              {busy === a.activation_id ? <LoaderCircle className="animate-spin" aria-hidden /> : <CircleCheck aria-hidden />}
              I&apos;m handling it
            </Button>
          </div>
        </div>
      ))}
      {error && <p className="text-destructive text-sm">{error}</p>}
    </section>
  )
}
