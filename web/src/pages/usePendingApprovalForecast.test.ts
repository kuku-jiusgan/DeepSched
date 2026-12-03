import { beforeEach, describe, expect, it, vi } from 'vitest'
import { getPendingApprovalSnapshot, refreshPendingApprovalSnapshot } from '@/services/pendingApprovalForecast'
import type { PendingApprovalSnapshot } from '@/types/pendingApprovalForecast'
import { usePendingApprovalForecast } from './usePendingApprovalForecast'

vi.mock('vue', async importOriginal => ({ ...await importOriginal<typeof import('vue')>(), provide: vi.fn() }))
vi.mock('@/services/pendingApprovalForecast', () => ({
  getPendingApprovalSnapshot: vi.fn(), refreshPendingApprovalSnapshot: vi.fn(),
}))

const result: PendingApprovalSnapshot = {
  status: 'ready', input_version: 3, result_version: 3, generated_at: '2026-10-22T12:00:00', error: null,
  segments: [{ instrument_id: 1, project_id: 1, project_code: 'TEST', project_name: '测试项目',
    task_id: 1, task_name: '方法验证', top_level_task_name: 'GCMS', hours: 1, segment_index: 0,
    plan_start: '2026-10-23T08:30:00', plan_end: '2026-10-23T09:30:00' }],
}

describe('待签批预测状态', () => {
  beforeEach(() => vi.clearAllMocks())

  it('预测版本不变时，也删除后端已排除的任务', async () => {
    vi.mocked(getPendingApprovalSnapshot).mockResolvedValueOnce(result)
      .mockResolvedValueOnce({ ...result, status: 'pending', segments: [] })
    const forecast = usePendingApprovalForecast()
    await forecast.load()
    expect(forecast.pendingSegments.value).toHaveLength(1)
    await forecast.load()
    expect(forecast.pendingSegments.value).toEqual([])
    expect(forecast.status.value).toBe('pending')
  })

  it('读取失败时保留已有预测，显示错误，并可提交后台重试', async () => {
    const log = vi.spyOn(console, 'error').mockImplementation(() => {})
    vi.mocked(getPendingApprovalSnapshot).mockResolvedValueOnce(result).mockRejectedValueOnce(new Error('network'))
    vi.mocked(refreshPendingApprovalSnapshot).mockResolvedValueOnce({ ...result, status: 'pending' })
    const forecast = usePendingApprovalForecast()
    await forecast.load()
    await forecast.load()
    expect(forecast.status.value).toBe('error')
    expect(forecast.pendingSegments.value).toHaveLength(1)
    expect(forecast.isLoading.value).toBe(false)
    await forecast.load(true)
    expect(refreshPendingApprovalSnapshot).toHaveBeenCalledTimes(1)
    expect(forecast.status.value).toBe('pending')
    expect(forecast.error.value).toBeNull()
    log.mockRestore()
  })

  it('部分分组失败时采用成功分组的新预测，并保留错误状态', async () => {
    const error = '异常项目 / 标准计划 / 方案撰写：已完成但缺少有效实际结束时间'
    const nextSegment = { ...result.segments[0]!, task_id: 2 }
    vi.mocked(getPendingApprovalSnapshot).mockResolvedValueOnce(result)
      .mockResolvedValueOnce({ ...result, status: 'error', error, segments: [nextSegment] })
    const forecast = usePendingApprovalForecast()
    await forecast.load()
    await forecast.load()
    expect(forecast.pendingSegments.value.map(segment => segment.task_id)).toEqual([2])
    expect(forecast.status.value).toBe('error')
    expect(forecast.error.value).toBe(error)
    expect(forecast.isLoading.value).toBe(false)
  })
})
