<script setup lang="ts">
import type { TableColumn } from '@nuxt/ui'
import { useQuery } from '@pinia/colada'
import type { JobInfo } from '~/client'
import { controlJob } from '~/client'
import { listJobsQuery } from '~/client/@pinia/colada.gen'

const { data, error, isLoading, asyncStatus, refetch } = useQuery(listJobsQuery())
const { run } = useAction()
const busyKey = ref<string | null>(null)
const search = ref('')

const filtered = computed(() => {
  const q = search.value.trim().toLowerCase()
  const list = data.value ?? []
  if (!q) return list
  return list.filter(j => [j.name, j.id, j.func, j.trigger].some(s => s.toLowerCase().includes(q)))
})

async function act(job: JobInfo, action: 'run' | 'pause' | 'resume') {
  busyKey.value = `${job.id}:${action}`
  const label = { run: '已安排执行', pause: '已暂停', resume: '已恢复' }[action]
  const result = await run(() => controlJob({ path: { job_id: job.id, action }, throwOnError: true }), `${job.name} ${label}`)
  busyKey.value = null
  if (result) await refetch()
}

const isJobBusy = (jobId: string) => Boolean(busyKey.value?.startsWith(`${jobId}:`))

const columns: TableColumn<JobInfo>[] = [
  { accessorKey: 'name', header: '任务' },
  { accessorKey: 'trigger', header: '触发' },
  { accessorKey: 'next_run_time', header: '下次执行' },
  { id: 'actions', header: '' },
]
</script>

<template>
  <AppPage title="定时任务">
    <template #actions>
      <UInput v-model="search" placeholder="搜索…" icon="i-lucide-search" class="w-full sm:w-52">
        <template v-if="search" #trailing>
          <UButton icon="i-lucide-x" color="neutral" variant="link" size="xs" aria-label="清空" @click="search = ''" />
        </template>
      </UInput>
      <UButton
        icon="i-lucide-refresh-cw"
        color="neutral"
        variant="ghost"
        size="sm"
        aria-label="刷新"
        :loading="asyncStatus === 'loading'"
        @click="refetch()"
      />
    </template>

    <UAlert v-if="error" color="error" variant="subtle" icon="i-lucide-circle-alert" title="加载失败" :description="errorMessage(error)" />
    <USkeleton v-if="isLoading && !data" class="h-48 rounded-lg" />

    <UCard v-if="data" :ui="{ body: 'p-0 sm:p-0' }">
      <UTable :data="filtered" :columns="columns" :empty="search ? '没有匹配的任务' : '没有定时任务'">
        <template #name-cell="{ row }">
          <p class="font-medium text-highlighted">
            {{ row.original.name }}
          </p>
          <p class="max-w-md truncate font-mono text-xs text-dimmed" :title="row.original.func">
            {{ row.original.func }}
          </p>
        </template>
        <template #trigger-cell="{ row }">
          <code class="rounded bg-elevated px-1.5 py-0.5 text-xs text-muted">{{ row.original.trigger }}</code>
        </template>
        <template #next_run_time-cell="{ row }">
          <div v-if="row.original.next_run_time" class="flex flex-col">
            <span class="font-mono text-xs tabular-nums text-highlighted">{{ formatDateTime(row.original.next_run_time) }}</span>
            <span class="text-[11px] text-dimmed">{{ formatRelativeTime(row.original.next_run_time) }}</span>
          </div>
          <UBadge v-else-if="row.original.pending" label="未启动" color="neutral" variant="subtle" size="sm" />
          <UBadge v-else label="已暂停" color="warning" variant="subtle" icon="i-lucide-pause" size="sm" />
        </template>
        <template #actions-cell="{ row }">
          <div class="flex justify-end gap-1">
            <UButton
              label="立即执行"
              icon="i-lucide-play"
              size="xs"
              color="primary"
              variant="ghost"
              :loading="busyKey === `${row.original.id}:run`"
              :disabled="isJobBusy(row.original.id) && busyKey !== `${row.original.id}:run`"
              @click="act(row.original, 'run')"
            />
            <UButton
              v-if="row.original.next_run_time"
              label="暂停"
              icon="i-lucide-pause"
              size="xs"
              color="neutral"
              variant="ghost"
              :loading="busyKey === `${row.original.id}:pause`"
              :disabled="isJobBusy(row.original.id) && busyKey !== `${row.original.id}:pause`"
              @click="act(row.original, 'pause')"
            />
            <UButton
              v-else
              label="恢复"
              icon="i-lucide-play-circle"
              size="xs"
              color="success"
              variant="ghost"
              :loading="busyKey === `${row.original.id}:resume`"
              :disabled="isJobBusy(row.original.id) && busyKey !== `${row.original.id}:resume`"
              @click="act(row.original, 'resume')"
            />
          </div>
        </template>
      </UTable>
    </UCard>
  </AppPage>
</template>
