/**
 * Debounce Utility
 *
 * Delays function execution until after a specified wait time has elapsed
 * since the last time it was invoked. Critical for preventing excessive
 * URL updates and browser history pollution.
 *
 * @module utils/debounce
 */

export interface DebouncedFunction<T extends (..._args: any[]) => any> {
  (..._args: Parameters<T>): void
  cancel(): void
  flush(..._args: Parameters<T> | []): void
}

/**
 * Create a debounced function that delays invoking the provided function
 * until after the specified delay has elapsed since the last invocation.
 *
 * @param fn - The function to debounce
 * @param delay - The delay in milliseconds
 * @returns Debounced function with cancel and flush methods
 *
 * @example
 * const debouncedUpdate = debounce((value) => {
 *   console.log('Updated:', value)
 * }, 800)
 *
 * // These will be collapsed into a single call
 * debouncedUpdate('foo')
 * debouncedUpdate('bar')
 * debouncedUpdate('baz')  // Only this one will execute after 800ms
 *
 * // Cancel pending execution
 * debouncedUpdate.cancel()
 */
export function debounce<T extends (..._args: any[]) => any>(
  fn: T,
  delay: number
): DebouncedFunction<T> {
  let timeoutId: ReturnType<typeof setTimeout> | null = null
  let lastArgs: Parameters<T> | null = null
  let lastThis: any = null

  const debounced = function (this: unknown, ...args: Parameters<T>): void {
    // Store the latest args and context
    lastArgs = args
    lastThis = this

    // Clear previous timeout
    if (timeoutId !== null) {
      clearTimeout(timeoutId)
    }

    // Schedule new execution
    timeoutId = setTimeout(() => {
      const argsToCall = lastArgs
      const thisToCall = lastThis
      timeoutId = null
      lastArgs = null
      lastThis = null
      if (argsToCall !== null) {
        fn.apply(thisToCall, argsToCall)
      }
    }, delay)
  }

  // Add cancel method to debounced function
  debounced.cancel = function (): void {
    if (timeoutId !== null) {
      clearTimeout(timeoutId)
      timeoutId = null
    }
    lastArgs = null
    lastThis = null
  }

  // Add flush method to immediately execute with passed args or last stored args
  debounced.flush = function (this: unknown, ...args: Parameters<T> | []): void {
    if (timeoutId !== null) {
      clearTimeout(timeoutId)
      timeoutId = null
    }
    const callArgs = args.length ? (args as Parameters<T>) : lastArgs
    const callThis = args.length ? this : lastThis
    lastArgs = null
    lastThis = null
    if (callArgs !== null) {
      fn.apply(callThis, callArgs)
    }
  }

  return debounced as DebouncedFunction<T>
}
