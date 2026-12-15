import { Check, Delete } from 'lucide-react'
import { useEffect, useLayoutEffect, useRef } from 'react'
import { GazeButton } from '@/components/gaze-button'

export const USERNAME_MAX = 20

interface UsernameKeysProps {
  value: string
  onChange: (value: string) => void
  onOk: () => void
  okDisabled?: boolean
  disabled?: boolean
}

const ROWS = ['1234567890', 'qwertyuiop', 'asdfghjkl', 'zxcvbnm']
// The characters a username may hold, the same as the on-screen keys.
const ALLOWED = /^[a-z0-9_.]$/

/**
 * The username keyboard (screen B3): letters, 0-9, "_" and "." only, so a username
 * can never hold a character the server refuses. Keys are large enough to pick by gaze.
 * A helper can also type on a real keyboard: letters (capitals become small letters), digits,
 * "_" and ".", Backspace to delete and Enter for OK; any other key is ignored.
 */
export function UsernameKeys({ value, onChange, onOk, okDisabled, disabled }: UsernameKeysProps) {
  const add = (c: string) => value.length < USERNAME_MAX && onChange(value + c)

  // The newest text, also between fast key presses that arrive before the screen re-renders,
  // so quick typing or a held-down key never loses a letter.
  const latest = useRef(value)
  useLayoutEffect(() => { latest.current = value }, [value])

  useEffect(() => {
    const set = (next: string) => { latest.current = next; onChange(next) }
    const onKey = (e: KeyboardEvent) => {
      if (disabled || e.ctrlKey || e.metaKey || e.altKey) return
      const target = e.target as HTMLElement | null
      if (target?.closest('input, textarea, [contenteditable="true"]')) return  // a real text box types itself
      const c = e.key.length === 1 ? e.key.toLowerCase() : ''
      const text = latest.current
      if (ALLOWED.test(c)) {
        if (text.length < USERNAME_MAX) set(text + c)
      } else if (e.key === 'Backspace') {
        if (text) set(text.slice(0, -1))
      } else if (e.key === 'Enter') {
        if (!okDisabled) onOk()
      } else if (e.key !== ' ') return  // a space is not typed, and must not press the focused key either
      e.preventDefault()  // Enter must not also press the focused button; Backspace must not go back
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onChange, onOk, okDisabled, disabled])

  const key = 'min-h-20 min-w-20 px-2 text-2xl font-bold'
  return (
    <div role="group" aria-label="Username keyboard" className="flex w-full flex-col items-center gap-2">
      {ROWS.map((row) => (
        <div key={row} className="flex flex-wrap justify-center gap-2">
          {[...row].map((c) => (
            <GazeButton key={c} variant="outline" className={key} disabled={disabled} onClick={() => add(c)}>
              {c}
            </GazeButton>
          ))}
        </div>
      ))}
      <div className="flex flex-wrap justify-center gap-2">
        <GazeButton variant="outline" className={key} disabled={disabled} onClick={() => add('_')}>_</GazeButton>
        <GazeButton variant="outline" className={key} disabled={disabled} onClick={() => add('.')}>.</GazeButton>
        <GazeButton variant="outline" className={key} disabled={disabled || !value} aria-label="Delete"
          onClick={() => onChange(value.slice(0, -1))}>
          <Delete aria-hidden className="size-7" />
        </GazeButton>
        <GazeButton className={`${key} min-w-32`} disabled={disabled || okDisabled} onClick={onOk}>
          <Check aria-hidden className="size-7" />
          OK
        </GazeButton>
      </div>
    </div>
  )
}
