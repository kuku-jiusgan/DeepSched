<template>
  <div class="daily-hours" tabindex="0" :aria-label="`${operatorName}每日工时明细`">
    <table class="daily-hours-table">
      <thead>
        <tr>
          <th scope="col">日期</th>
          <th scope="col">人员</th>
          <th scope="col">任务</th>
          <th scope="col">实际开始时间</th>
          <th scope="col">实际结束时间</th>
          <th scope="col">实际工时(h)</th>
          <th scope="col">当日合计(h)</th>
        </tr>
      </thead>
      <tbody v-for="day in days" :key="day.date">
        <tr v-for="(entry, index) in day.entries" :key="index">
          <th v-if="index === 0" scope="rowgroup" :rowspan="day.entries.length">{{ day.date }}</th>
          <td v-if="index === 0" :rowspan="day.entries.length">{{ operatorName }}</td>
          <td class="task-name">{{ entry.task_name }}</td>
          <td>{{ formatTime(entry.actual_start, day.date) }}</td>
          <td>{{ entry.actual_end === null ? '—' : formatTime(entry.actual_end, day.date) }}</td>
          <td>{{ entry.actual_hours.toFixed(2) }}</td>
          <td v-if="index === 0" :rowspan="day.entries.length" class="day-total">{{ day.actual_hours.toFixed(2) }}</td>
        </tr>
      </tbody>
    </table>
  </div>
</template>

<script setup lang="ts">
import dayjs from 'dayjs'
import type { MonthlyDailyHours } from '@/types/monthlyPersonHoursReport'

interface MonthlyPersonHoursDetailsProps {
  days: MonthlyDailyHours[]
  operatorName: string
}

defineProps<MonthlyPersonHoursDetailsProps>()

function formatTime(value: string, date: string) {
  const moment = dayjs(value)
  return moment.format(moment.format('YYYY-MM-DD') === date ? 'HH:mm' : 'MM-DD HH:mm')
}
</script>

<style scoped>
.daily-hours { max-width: 100%; overflow-x: auto; }
.daily-hours:focus-visible { outline: 2px solid var(--color-accent); outline-offset: -2px; }
.daily-hours-table { width: 100%; min-width: 900px; border-collapse: collapse; background: var(--color-surface); font-size: 13px; font-variant-numeric: tabular-nums; }
.daily-hours-table th,
.daily-hours-table td { padding: 10px 12px; border: 1px solid var(--report-border); text-align: center; vertical-align: middle; }
.daily-hours-table thead th { background: var(--color-border-light); color: var(--color-text-primary); font-weight: 600; white-space: nowrap; }
.daily-hours-table tbody th { font-weight: 500; white-space: nowrap; }
.daily-hours-table .task-name { min-width: 160px; max-width: 320px; overflow-wrap: anywhere; text-align: left; }
.daily-hours-table .day-total { font-weight: 600; }
</style>
