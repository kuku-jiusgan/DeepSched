<template>
  <span class="forecast-status" role="status" aria-live="polite">
    <span v-if="forecast.status.value === 'error'" class="forecast-error">{{ forecast.error.value }}</span>
    <span v-else-if="forecast.status.value !== 'ready'">
      {{ forecast.generatedAt.value ? '预测更新中' : '预测生成中' }}
    </span>
    <span v-if="forecast.generatedAt.value" class="forecast-time">
      预测 {{ dayjs(forecast.generatedAt.value).format('MM-DD HH:mm') }}
    </span>
    <a-button v-if="forecast.status.value === 'error'" size="small" :loading="forecast.isLoading.value"
      @click="forecast.load(true)">重试</a-button>
  </span>
</template>

<script setup lang="ts">
import { inject } from 'vue'
import dayjs from 'dayjs'
import { forecastKey } from '@/pages/usePendingApprovalForecast'

const forecast = inject(forecastKey)
if (!forecast) throw new Error('缺少待签批预测状态')
</script>

<style scoped>
.forecast-status { display: inline-flex; align-items: center; flex-wrap: wrap; gap: 8px; font-size: 12px; color: #475569; }
.forecast-error { color: #b91c1c; }
</style>
