<script setup lang="ts">
import type { BadgeProps, TableColumn } from '@nuxt/ui'
import { useQuery } from '@pinia/colada'
import type { InvocationSummary } from '~/client'
import { getInvocationFiltersQuery, listInvocationsQuery } from '~/client/@pinia/colada.gen'

const PAGE_SIZE = 30
const ALL = '__all__'
const route = useRoute()
const router = useRouter()

const qStr = (v: unknown) => (typeof v === 'string' && v ? v : ALL)

const task = ref(qStr(route.query.task))
const status = ref(qStr(route.query.status))
const model = ref(qStr(route.query.model))
const sessionInput = ref(typeof route.query.session === 'string' ? route.query.session : '')
const session = ref(sessionInput.value)
const page = ref(1)

let sessionTimer: ReturnType<typeof setTimeout> | undefined
watch(sessionInput, (value) => {
  clearTimeout(sessionTimer)
  sessionTimer = setTimeout(() => {
    session.value = value
  }, 350)
})
onBeforeUnmount(() => clearTimeout(sessionTimer))

const hasActiveFilter = computed(() =>
  task.value !== ALL || status.value !== ALL || model.value !== ALL || Boolean(sessionInput.value.trim()),
)

function resetFilters() {
  task.value = ALL
  status.value = ALL
  model.value = ALL
  sessionInput.value = ''
  session.value = ''
}

watch([task, status, model, session], () => {
  page.value = 1
  const query: Record<string, string> = {}
  if (task.value !== ALL) query.task = task.value
  if (model.value !== ALL) query.model = model.value
  if (status.value !== ALL) query.status = status.value
  if (session.value.trim()) query.session = session.value.trim()
  router.replace({ query })
})

const filters = useQuery(getInvocationFiltersQuery())
const { data, error, isLoading, asyncStatus, refetch } = useQuery(() => listInvocationsQuery({
  query: {
    task: task.value === ALL ? undefined : task.value,
    status: status.value === ALL ? undefined : status.value,
    model: model.value === ALL ? undefined : model.value,
    session: session.value.trim() || undefined,
    limit: PAGE_SIZE,
    offset: (page.value - 1) * PAGE_SIZE,
  },
}))

const options = (values: string[] | undefined, allLabel: string, current: string) => {
  const list = [...(values ?? [])]
  if (current !== ALL && !list.includes(current)) list.unshift(current)
  return [
    { label: allLabel, value: ALL },
    ...list.map(v => ({ label: v, value: v })),
  ]
}
const statusItems = [
  { label: '全部状态', value: ALL },
  { label: '成功', value: 'ok' },
  { label: '失败', value: 'error' },
  { label: '取消', value: 'cancelled' },
]

const STATUS: Record<string, { label: string, color: BadgeProps['color'], icon: string }> = {
  ok: { label: '成功', color: 'success', icon: 'i-lucide-circle-check' },
  error: { label: '失败', color: 'error', icon: 'i-lucide-circle-alert' },
  cancelled: { label: '取消', color: 'neutral', icon: 'i-lucide-circle-slash' },
}

const columns: TableColumn<InvocationSummary>[] = [
  { accessorKey: 'created_at', header: '时间' },
  { accessorKey: 'task', header: '功能 / 会话' },
  { accessorKey: 'model_alias', header: '模型' },
  { accessorKey: 'status', header: '状态' },
  { accessorKey: 'latency_ms', header: '耗时' },
  { accessorKey: 'input_tokens', header: 'Token（入 / 出）' },
  { accessorKey: 'output_preview', header: '回答 / 错误' },
  { id: 'arrow', header: '' },
]
</script>

<template>
  <AppPage title="调用记录">
    <template #actions>
      <UButton
        v-if="hasActiveFilter"
        label="重置筛选"
        icon="i-lucide-rotate-ccw"
        color="neutral"
        variant="ghost"
        size="sm"
        @click="resetFilters"
      />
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

    <div class="flex flex-wrap items-center gap-2">
      <USelect v-model="task" :items="options(filters.data.value?.tasks, '全部功能', task)" class="w-40" />
      <USelect v-model="model" :items="options(filters.data.value?.models, '全部模型', model)" class="w-52" />
      <USelect v-model="status" :items="statusItems" class="w-32" />
      <UInput v-model="sessionInput" placeholder="会话 id" icon="i-lucide-search" class="w-full sm:w-56">
        <template v-if="sessionInput" #trailing>
          <UButton icon="i-lucide-x" color="neutral" variant="link" size="xs" aria-label="清空" @click="sessionInput = ''" />
        </template>
      </UInput>
    </div>

    <UAlert v-if="error" color="error" variant="subtle" icon="i-lucide-circle-alert" title="加载失败" :description="errorMessage(error)" />
    <USkeleton v-if="isLoading && !data" class="h-64 rounded-lg" />

    <UCard v-if="data" :ui="{ body: 'p-0 sm:p-0' }">
      <UTable
        :data="data.items"
        :columns="columns"
        :loading="asyncStatus === 'loading'"
        empty="没有匹配的调用记录"
        :ui="{ tr: 'cursor-pointer transition-colors hover:bg-elevated/50' }"
        @select="(_e: Event, row: { original: InvocationSummary }) => navigateTo(`/llm/invocations/${row.original.id}`)"
      >
        <template #created_at-cell="{ row }">
          <UTooltip :text="formatRelativeTime(row.original.created_at)">
            <span class="whitespace-nowrap font-mono text-xs tabular-nums text-muted">{{ formatDateTime(row.original.created_at) }}</span>
          </UTooltip>
        </template>
        <template #task-cell="{ row }">
          <span class="font-mono text-xs font-medium text-highlighted">{{ row.original.task }}</span>
          <p v-if="row.original.session_id" class="max-w-48 truncate font-mono text-[11px] text-dimmed" :title="row.original.session_id">
            {{ row.original.session_id }}
          </p>
        </template>
        <template #model_alias-cell="{ row }">
          <div class="flex flex-wrap items-center gap-1">
            <span class="text-xs text-highlighted">{{ row.original.model_alias ?? row.original.model_name }}</span>
            <UBadge v-if="row.original.web_search" label="联网" icon="i-lucide-globe" color="info" variant="subtle" size="xs" />
          </div>
        </template>
        <template #status-cell="{ row }">
          <UBadge
            :label="STATUS[row.original.status]?.label ?? row.original.status"
            :icon="STATUS[row.original.status]?.icon"
            :color="STATUS[row.original.status]?.color ?? 'neutral'"
            variant="subtle"
            size="sm"
          />
        </template>
        <template #latency_ms-cell="{ row }">
          <span class="whitespace-nowrap font-mono text-xs tabular-nums">{{ formatLatency(row.original.latency_ms) }}</span>
        </template>
        <template #input_tokens-cell="{ row }">
          <div class="flex flex-wrap items-center gap-1.5">
            <UTooltip
              v-if="row.original.cache_read_tokens"
              :text="`含缓存命中 ${row.original.cache_read_tokens.toLocaleString()} tokens`"
            >
              <span class="font-mono text-xs tabular-nums underline decoration-dotted underline-offset-2">
                {{ row.original.input_tokens.toLocaleString() }} / {{ row.original.output_tokens.toLocaleString() }}
              </span>
            </UTooltip>
            <span v-else class="font-mono text-xs tabular-nums">
              {{ row.original.input_tokens.toLocaleString() }} / {{ row.original.output_tokens.toLocaleString() }}
            </span>
            <UBadge v-if="row.original.tool_calls" :label="`工具 ${row.original.tool_calls}`" color="neutral" variant="subtle" size="xs" />
          </div>
        </template>
        <template #output_preview-cell="{ row }">
          <p class="line-clamp-2 max-w-md whitespace-normal text-xs" :class="row.original.status === 'ok' ? 'text-default' : 'text-error'">
            {{ row.original.status === 'ok' ? (row.original.output_preview || '—') : row.original.error }}
          </p>
        </template>
        <template #arrow-cell>
          <UIcon name="i-lucide-chevron-right" class="size-4 text-dimmed" />
        </template>
      </UTable>
      <template #footer>
        <div class="flex flex-wrap items-center justify-between gap-3">
          <span class="text-xs tabular-nums text-muted">共 {{ data.total.toLocaleString() }} 条</span>
          <UPagination v-model:page="page" :total="data.total" :items-per-page="PAGE_SIZE" :sibling-count="1" :show-edges="false" size="sm" />
        </div>
      </template>
    </UCard>
  </AppPage>
</template>
