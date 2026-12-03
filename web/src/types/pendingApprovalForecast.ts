import type { PendingApprovalSegment } from '@/types'

export interface PendingApprovalSnapshot {
  status: 'ready' | 'pending' | 'running' | 'error'
  input_version: number
  result_version: number | null
  generated_at: string | null
  error: string | null
  segments: PendingApprovalSegment[]
}
