/**
 * Date and value formatting utilities
 */

export function formatDate(dateString: string | null | undefined): string {
  if (!dateString) return '—'

  const date = new Date(dateString)

  return date.toLocaleDateString('en-US', {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit'
  })
}
