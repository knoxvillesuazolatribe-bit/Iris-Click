import { Bell, BellOff, Hourglass, Zap } from 'lucide-react'
import { useEffect, useState } from 'react'
import { apiClient } from '@/api/api-client'
import { GazeButton } from '@/components/gaze-button'

type Comfort = { chimes: boolean; pacing: 'normal' | 'patient' }

/**
 * Settings: voice comfort on this computer (IrisClick Desktop, 127.0.0.1). Soft chimes for voice
 * events, and how long a pause ends dictated speech. Saved at once; voice uses them within seconds
 * (pacing: the next time the Mic is turned on). Hidden when IrisClick Desktop cannot be reached.
 */
export function VoiceComfortCard() {
  const [comfort, setComfort] = useState<Comfort | null>(null)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)

  useEffect(() => {
    let current = true
    apiClient
      .get<Comfort>('/desktop/voice-comfort')
      .then(({ data }) => current && setComfort(data))
      .catch(() => undefined)
    return () => {
      current = false
    }
  }, [])

  if (!comfort) return null

  const save = async (change: Partial<Comfort>, done: string) => {
    setBusy(true)
    setNotice(null)
    try {
      const { data } = await apiClient.put<Comfort>('/desktop/voice-comfort', change)
      setComfort(data)
      setNotice(done)
    } catch {
      setNotice('Could not save. Is IrisClick Desktop running?')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section aria-labelledby="voice-comfort" className="bg-card space-y-6 rounded-2xl border-2 p-6">
      <h2 id="voice-comfort" className="text-2xl font-bold">Voice comfort</h2>

      <div className="space-y-3">
        <p className="text-xl font-semibold">Sounds for voice commands</p>
        <p className="text-muted-foreground text-lg">
          A soft chime when voice turns on or off, when typing starts, when a command works, and when it was not understood.
        </p>
        <div className="flex flex-wrap gap-4" role="group" aria-label="Sounds for voice commands">
          <GazeButton variant={comfort.chimes ? 'default' : 'outline'} aria-pressed={comfort.chimes} disabled={busy}
            onClick={() => void save({ chimes: true }, 'Chimes are on')}>
            <Bell aria-hidden />
            Chimes on
          </GazeButton>
          <GazeButton variant={comfort.chimes ? 'outline' : 'default'} aria-pressed={!comfort.chimes} disabled={busy}
            onClick={() => void save({ chimes: false }, 'Chimes are off')}>
            <BellOff aria-hidden />
            Chimes off
          </GazeButton>
        </div>
      </div>

      <div className="space-y-3">
        <p className="text-xl font-semibold">Speaking pace</p>
        <p className="text-muted-foreground text-lg">
          Patient waits longer before a sentence is finished, for people who speak slowly or pause to breathe.
          Takes effect the next time you turn the Mic on.
        </p>
        <div className="flex flex-wrap gap-4" role="group" aria-label="Speaking pace">
          <GazeButton variant={comfort.pacing === 'normal' ? 'default' : 'outline'} aria-pressed={comfort.pacing === 'normal'}
            disabled={busy} onClick={() => void save({ pacing: 'normal' }, 'Speaking pace: Normal')}>
            <Zap aria-hidden />
            Normal
          </GazeButton>
          <GazeButton variant={comfort.pacing === 'patient' ? 'default' : 'outline'} aria-pressed={comfort.pacing === 'patient'}
            disabled={busy} onClick={() => void save({ pacing: 'patient' }, 'Speaking pace: Patient')}>
            <Hourglass aria-hidden />
            Patient
          </GazeButton>
        </div>
      </div>

      {notice && <p role="status" className="text-lg font-semibold">{notice}</p>}
    </section>
  )
}
