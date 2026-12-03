import { computed, provide, ref, type InjectionKey } from 'vue'
import { isAxiosError } from 'axios'
import type { PendingApprovalSegment } from '@/types'
import type { PendingApprovalSnapshot } from '@/types/pendingApprovalForecast'
import { getPendingApprovalSnapshot, refreshPendingApprovalSnapshot } from '@/services/pendingApprovalForecast'

export type ForecastController = ReturnType<typeof usePendingApprovalForecast>
export const forecastKey: InjectionKey<ForecastController> = Symbol('pendingApprovalForecast')

export function usePendingApprovalForecast() {
  const snapshot = ref<PendingApprovalSnapshot | null>(null)
  const pendingSegments = ref<PendingApprovalSegment[]>([])
  const isLoading = ref(false)
  const requestError = ref<string | null>(null)
  let activeRequest: Promise<void> | null = null

  const status = computed(() => requestError.value ? 'error' : snapshot.value?.status ?? 'pending')
  const error = computed(() => requestError.value || snapshot.value?.error)
  const generatedAt = computed(() => snapshot.value?.generated_at ?? null)

  function load(isRefresh = false): Promise<void> {
    if (activeRequest) return activeRequest
    isLoading.value = true
    activeRequest = (isRefresh ? refreshPendingApprovalSnapshot() : getPendingApprovalSnapshot())
      .then(result => {
        requestError.value = null
        // 同一结果版本也可能删除了已正式排入的任务，始终采用后端返回的有效范围。
        pendingSegments.value = result.segments
        snapshot.value = result
      })
      .catch((cause: unknown) => {
        console.error('待签批预测读取失败', cause)
        const detail: unknown = isAxiosError<{ detail?: unknown }>(cause) ? cause.response?.data?.detail : null
        requestError.value = typeof detail === 'string' ? detail : '待签批预测读取失败，请稍后重试'
      })
      .finally(() => {
        isLoading.value = false
        activeRequest = null
      })
    return activeRequest
  }

  const controller = { pendingSegments, status, error, generatedAt, isLoading, load }
  provide(forecastKey, controller)
  return controller
}
