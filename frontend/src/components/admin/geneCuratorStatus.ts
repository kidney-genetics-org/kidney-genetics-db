/** What a Gene Curator provisioning status means for the admin. */
export interface ProvisionOutcome {
  /** done: nothing left to do; action: someone still has to act; failed: try again */
  kind: 'done' | 'action' | 'failed'
  message: string
}

export function provisionOutcome(status: string, detail?: string | null): ProvisionOutcome {
  switch (status) {
    case 'provisioned':
      return { kind: 'done', message: 'Gene Curator account created & linked' }
    case 'linked_existing':
      return { kind: 'done', message: 'Linked to existing Gene Curator account' }
    case 'already_member':
      return { kind: 'done', message: 'Already a member in Gene Curator' }
    case 'link_required':
      return {
        kind: 'action',
        message:
          detail ||
          'Gene Curator has an account for this person that is not linked to KGDB. They link it from their KGDB profile.'
      }
    case 'not_configured':
      return {
        kind: 'failed',
        message: detail || 'Gene Curator provisioning is not configured on this server.'
      }
    case 'error':
      return { kind: 'failed', message: detail || 'Could not provision Gene Curator account.' }
    default:
      return { kind: 'done', message: detail || status }
  }
}
