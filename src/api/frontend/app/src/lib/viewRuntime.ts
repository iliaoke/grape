import { onScopeDispose } from 'vue'

// Resolve at call time because authentication can replace the client during sign-in.
export function getApi() {
  return (window as Window & { API?: any }).API
}

export function useViewTimers() {
  const timers = new Set<number>()
  let disposed = false

  function stop(id: number) {
    window.clearInterval(id)
    timers.delete(id)
  }

  function start(callback: () => unknown, delay: number) {
    if (disposed) return 0
    let running = false
    const id = window.setInterval(async () => {
      if (running || disposed) return
      running = true
      try {
        await callback()
      } finally {
        running = false
      }
    }, delay)
    timers.add(id)
    return id
  }

  onScopeDispose(() => {
    disposed = true
    timers.forEach(stop)
  })
  return { start, stop }
}
