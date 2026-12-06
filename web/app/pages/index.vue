<script setup lang="ts">
import type { BadgeProps, TableColumn } from '@nuxt/ui'
import { useQuery } from '@pinia/colada'
import type { BotInfo, Component } from '~/client'
import { getInvocationStatsQuery, getOverviewQuery } from '~/client/@pinia/colada.gen'

const REFRESH_INTERVAL = 30_000

const daysRange = ref(14)
const rankBy = ref<'task' | 'model'>('task')
const { copy } = useCopy()

const { data, error, isLoading, asyncStatus, refetch } = useQuery(getOverviewQuery())
const stats = useQuery(() => getInvocationStatsQuery({ query: { days: daysRange.value } }))

// 运行时长按当前时间算；数据刷新时顺便更新
const now = ref(Date.now())
const updatedAt = ref<number | null>(null)
watch(data, (value) => {
  if (value) {
    now.value = Date.now()
    updatedAt.value = now.value
  }
}, { immediate: true })

function refreshAll() {
  refetch()
  stats.refetch()
}

let timer: ReturnType<typeof setInterval> | undefined
onMounted(() => {
  timer = setInterval(refreshAll, REFRESH_INTERVAL)
})
onBeforeUnmount(() => clearInterval(timer))

const refreshing = computed(() => asyncStatus.value === 'loading' || stats.asyncStatus.value === 'loading')

const uptime = computed(() => {
  const startedAt = data.value?.started_at
  return startedAt ? formatDuration(now.value - Date.parse(startedAt)) : '—'
})

function usageColor(percent: number): BadgeProps['color'] {
  if (percent >= 90) return 'error'
  if (percent >= 70) return 'warning'
  return 'primary'
}

const STATUS: Record<Component['status'], { label: string, color: BadgeProps['color'], dot: string }> = {
  ok: { label: '正常', color: 'success', dot: 'bg-success' },
  error: { label: '异常', color: 'error', dot: 'bg-error' },
  off: { label: '未启用', color: 'neutral', dot: 'bg-neutral-400' },
}

const botColumns: TableColumn<BotInfo>[] = [
  { accessorKey: 'adapter', header: '适配器' },
  { accessorKey: 'self_id', header: 'ID' },
  { accessorKey: 'connected_at', header: '已连接' },
]

const successRate24h = computed(() => {
  const s = stats.data.value?.last_24h
  if (!s || !s.count) return null
  return (((s.count - s.errors) / s.count) * 100).toFixed(1)
})

const rankedList = computed(() => {
  const s = stats.data.value
  if (!s) return []
  return rankBy.value === 'task' ? s.by_task : s.by_model
})

const maxRankCount = computed(() => Math.max(...rankedList.value.map(g => g.count), 1))

const DAY_OPTIONS = [7, 14, 30] as const
</script>

<template>
  <AppPage title="概览">
    <template #actions>
      <span v-if="updatedAt" class="inline-flex items-center gap-1.5 font-mono text-xs tabular-nums text-muted">
        <span class="relative flex size-2">
          <span class="absolute inline-flex h-full w-full animate-ping rounded-full bg-success opacity-60" />
          <span class="relative inline-flex size-2 rounded-full bg-success" />
        </span>
        <span>{{ formatTime(updatedAt) }}</span>
      </span>
      <UButton
        icon="i-lucide-refresh-cw"
        color="neutral"
        variant="ghost"
        size="sm"
        aria-label="刷新"
        :loading="refreshing"
        @click="refreshAll"
      />
    </template>

    <UAlert
      v-if="error"
      color="error"
      variant="subtle"
      icon="i-lucide-circle-alert"
      title="获取状态失败"
      :description="errorMessage(error)"
    />

    <div v-if="!data && isLoading" class="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
      <USkeleton v-for="i in 4" :key="i" class="h-30 rounded-lg" />
    </div>

    <template v-if="data">
      <div class="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <UCard>
          <div class="flex items-start justify-between gap-2">
            <p class="text-xs font-medium text-muted">
              版本
            </p>
            <span class="flex size-8 shrink-0 items-center justify-center rounded-lg bg-primary/10 text-primary">
              <UIcon name="i-lucide-tag" class="size-4" />
            </span>
          </div>
          <p class="mt-1.5 flex items-center gap-2 text-2xl font-semibold tracking-tight tabular-nums text-highlighted">
            <span class="truncate">{{ data.version }}</span>
            <UBadge
              v-if="data.environment !== 'prod'"
              :label="data.environment"
              color="warning"
              variant="subtle"
              size="sm"
            />
          </p>
          <div class="mt-2 flex flex-wrap gap-x-3 gap-y-0.5 text-xs text-muted">
            <span>Python {{ data.python_version }}</span>
            <span>NoneBot {{ data.nonebot_version }}</span>
          </div>
        </UCard>

        <UCard>
          <div class="flex items-start justify-between gap-2">
            <p class="text-xs font-medium text-muted">
              运行时长
            </p>
            <span class="flex size-8 shrink-0 items-center justify-center rounded-lg bg-success/10 text-success">
              <UIcon name="i-lucide-clock-3" class="size-4" />
            </span>
          </div>
          <p class="mt-1.5 text-2xl font-semibold tracking-tight tabular-nums text-highlighted">
            {{ uptime }}
          </p>
          <p v-if="data.started_at" class="mt-2 truncate font-mono text-xs tabular-nums text-muted">
            {{ formatDateTime(data.started_at) }}
          </p>
        </UCard>

        <UCard>
          <div class="flex items-start justify-between gap-2">
            <p class="text-xs font-medium text-muted">
              CPU
            </p>
            <span class="flex size-8 shrink-0 items-center justify-center rounded-lg bg-info/10 text-info">
              <UIcon name="i-lucide-cpu" class="size-4" />
            </span>
          </div>
          <p class="mt-1.5 text-2xl font-semibold tracking-tight tabular-nums text-highlighted">
            {{ data.cpu_percent.toFixed(1) }}%
          </p>
          <UProgress
            class="mt-3"
            size="sm"
            :model-value="Math.min(data.cpu_percent, 100)"
            :color="usageColor(data.cpu_percent)"
          />
        </UCard>

        <UCard>
          <div class="flex items-start justify-between gap-2">
            <p class="text-xs font-medium text-muted">
              内存
            </p>
            <span class="flex size-8 shrink-0 items-center justify-center rounded-lg bg-warning/10 text-warning">
              <UIcon name="i-lucide-memory-stick" class="size-4" />
            </span>
          </div>
          <div class="mt-1.5 flex items-baseline justify-between gap-2">
            <p class="text-2xl font-semibold tracking-tight tabular-nums text-highlighted">
              {{ formatBytes(data.process_memory) }}
            </p>
            <span class="text-xs tabular-nums text-muted">整机 {{ data.memory_percent.toFixed(1) }}%</span>
          </div>
          <UProgress
            class="mt-3"
            size="sm"
            :model-value="Math.min(data.memory_percent, 100)"
            :color="usageColor(data.memory_percent)"
          />
        </UCard>
      </div>

      <div class="grid gap-4 lg:grid-cols-3">
        <UCard class="lg:col-span-2" :ui="{ body: 'p-0 sm:p-0' }">
          <template #header>
            <div class="flex flex-wrap items-center justify-between gap-2">
              <h2 class="font-semibold text-highlighted">
                在线的 bot
              </h2>
              <div class="flex flex-wrap items-center gap-3 text-xs text-muted">
                <span>{{ data.adapters.join(' / ') || '无适配器' }}</span>
                <ULink to="/ops/plugins" class="text-primary hover:underline">
                  {{ data.plugin_count }} 个插件
                </ULink>
              </div>
            </div>
          </template>
          <UTable :data="data.bots" :columns="botColumns" empty="没有在线的 bot">
            <template #adapter-cell="{ row }">
              <UBadge :label="row.original.adapter" color="neutral" variant="subtle" />
            </template>
            <template #self_id-cell="{ row }">
              <button
                type="button"
                class="group inline-flex items-center gap-1 font-mono text-xs text-highlighted transition-colors hover:text-primary"
                title="点击复制"
                @click="copy(row.original.self_id, `已复制 ${row.original.self_id}`)"
              >
                <span>{{ row.original.self_id }}</span>
                <UIcon name="i-lucide-copy" class="size-3 text-dimmed opacity-0 transition-opacity group-hover:opacity-100" />
              </button>
            </template>
            <template #connected_at-cell="{ row }">
              <UTooltip v-if="row.original.connected_at" :text="formatDateTime(row.original.connected_at)">
                <span class="tabular-nums text-sm">
                  {{ formatDuration(now - Date.parse(row.original.connected_at)) }}
                </span>
              </UTooltip>
              <span v-else class="text-muted">—</span>
            </template>
          </UTable>
        </UCard>

        <UCard>
          <template #header>
            <h2 class="font-semibold text-highlighted">
              依赖组件
            </h2>
          </template>
          <ul class="divide-y divide-default/70">
            <li
              v-for="component in data.components"
              :key="component.name"
              class="flex items-start justify-between gap-3 py-2.5 first:pt-0 last:pb-0"
            >
              <div class="flex min-w-0 items-start gap-2.5">
                <span class="mt-1.5 size-2 shrink-0 rounded-full" :class="STATUS[component.status].dot" />
                <div class="min-w-0">
                  <p class="text-sm font-medium text-highlighted">
                    {{ component.name }}
                  </p>
                  <p v-if="component.detail" class="mt-0.5 break-all text-xs text-muted">
                    {{ component.detail }}
                  </p>
                </div>
              </div>
              <UBadge
                :label="STATUS[component.status].label"
                :color="STATUS[component.status].color"
                variant="subtle"
                size="sm"
                class="shrink-0"
              />
            </li>
          </ul>
        </UCard>
      </div>
    </template>

    <template v-if="stats.data.value">
      <div class="mt-1 flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2">
          <UIcon name="i-lucide-sparkles" class="size-4 text-primary" />
          <h2 class="text-sm font-semibold text-highlighted">
            LLM 调用
          </h2>
        </div>
        <ULink to="/llm/invocations" class="inline-flex items-center gap-1 text-xs font-medium text-primary hover:underline">
          调用记录
          <UIcon name="i-lucide-arrow-right" class="size-3.5" />
        </ULink>
      </div>

      <div class="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <UCard>
          <div class="flex items-start justify-between gap-2">
            <p class="text-xs font-medium text-muted">
              24h 调用
            </p>
            <span class="flex size-8 shrink-0 items-center justify-center rounded-lg bg-primary/10 text-primary">
              <UIcon name="i-lucide-activity" class="size-4" />
            </span>
          </div>
          <p class="mt-1.5 text-2xl font-semibold tracking-tight tabular-nums text-highlighted">
            {{ stats.data.value.last_24h.count.toLocaleString() }}
          </p>
          <p v-if="successRate24h !== null" class="mt-1.5 text-xs text-muted">
            成功率 <span class="font-mono tabular-nums text-highlighted">{{ successRate24h }}%</span>
          </p>
        </UCard>

        <UCard>
          <div class="flex items-start justify-between gap-2">
            <p class="text-xs font-medium text-muted">
              24h 失败
            </p>
            <span
              class="flex size-8 shrink-0 items-center justify-center rounded-lg"
              :class="stats.data.value.last_24h.errors ? 'bg-error/10 text-error' : 'bg-success/10 text-success'"
            >
              <UIcon :name="stats.data.value.last_24h.errors ? 'i-lucide-circle-alert' : 'i-lucide-shield-check'" class="size-4" />
            </span>
          </div>
          <p class="mt-1.5 text-2xl font-semibold tracking-tight tabular-nums" :class="stats.data.value.last_24h.errors ? 'text-error' : 'text-highlighted'">
            {{ stats.data.value.last_24h.errors.toLocaleString() }}
          </p>
          <ULink
            v-if="stats.data.value.last_24h.errors"
            :to="{ path: '/llm/invocations', query: { status: 'error' } }"
            class="mt-1.5 inline-block text-xs text-error hover:underline"
          >
            查看失败记录 →
          </ULink>
        </UCard>

        <UCard>
          <div class="flex items-start justify-between gap-2">
            <p class="text-xs font-medium text-muted">
              24h Token
            </p>
            <span class="flex size-8 shrink-0 items-center justify-center rounded-lg bg-info/10 text-info">
              <UIcon name="i-lucide-coins" class="size-4" />
            </span>
          </div>
          <p
            class="mt-1.5 text-2xl font-semibold tracking-tight tabular-nums text-highlighted"
            :title="stats.data.value.last_24h.tokens.toLocaleString()"
          >
            {{ formatCompactNumber(stats.data.value.last_24h.tokens) }}
          </p>
        </UCard>

        <UCard>
          <div class="flex items-start justify-between gap-2">
            <p class="text-xs font-medium text-muted">
              24h 平均耗时
            </p>
            <span class="flex size-8 shrink-0 items-center justify-center rounded-lg bg-elevated text-muted">
              <UIcon name="i-lucide-timer" class="size-4" />
            </span>
          </div>
          <p class="mt-1.5 text-2xl font-semibold tracking-tight tabular-nums text-highlighted">
            {{ stats.data.value.last_24h.count ? formatLatency(stats.data.value.last_24h.avg_latency_ms) : '—' }}
          </p>
        </UCard>
      </div>

      <div class="grid gap-4 lg:grid-cols-3">
        <UCard class="lg:col-span-2">
          <template #header>
            <div class="flex flex-wrap items-center justify-between gap-2">
              <h2 class="font-semibold text-highlighted">
                每日趋势
              </h2>
              <div class="inline-flex items-center rounded-md border border-default bg-elevated/50 p-0.5">
                <UButton
                  v-for="d in DAY_OPTIONS"
                  :key="d"
                  :label="`${d} 天`"
                  size="xs"
                  :color="daysRange === d ? 'primary' : 'neutral'"
                  :variant="daysRange === d ? 'soft' : 'ghost'"
                  @click="daysRange = d"
                />
              </div>
            </div>
          </template>
          <InvocationChart :days="stats.data.value.days" />
        </UCard>

        <UCard>
          <template #header>
            <div class="flex flex-wrap items-center justify-between gap-2">
              <h2 class="font-semibold text-highlighted">
                分布（{{ daysRange }} 天）
              </h2>
              <div class="inline-flex items-center rounded-md border border-default bg-elevated/50 p-0.5">
                <UButton
                  label="功能"
                  size="xs"
                  :color="rankBy === 'task' ? 'primary' : 'neutral'"
                  :variant="rankBy === 'task' ? 'soft' : 'ghost'"
                  @click="rankBy = 'task'"
                />
                <UButton
                  label="模型"
                  size="xs"
                  :color="rankBy === 'model' ? 'primary' : 'neutral'"
                  :variant="rankBy === 'model' ? 'soft' : 'ghost'"
                  @click="rankBy = 'model'"
                />
              </div>
            </div>
          </template>
          <p v-if="!rankedList.length" class="py-6 text-center text-sm text-muted">
            暂无记录
          </p>
          <ul v-else class="grid gap-2.5 text-sm">
            <li v-for="g in rankedList" :key="g.key" class="group">
              <ULink
                :to="{ path: '/llm/invocations', query: rankBy === 'task' ? { task: g.key } : { model: g.key } }"
                class="block rounded-md px-2 py-1.5 transition-colors hover:bg-elevated/60"
              >
                <div class="flex items-baseline justify-between gap-2">
                  <span class="truncate font-mono text-xs font-medium text-highlighted group-hover:text-primary">
                    {{ g.key }}
                  </span>
                  <div class="flex shrink-0 items-center gap-2 font-mono text-xs tabular-nums text-muted">
                    <span>{{ g.count.toLocaleString() }} 次</span>
                    <span v-if="g.errors" class="text-error">{{ g.errors }} 失败</span>
                  </div>
                </div>
                <div class="mt-1.5 flex items-center gap-2.5">
                  <div class="h-1.5 flex-1 overflow-hidden rounded-full bg-elevated">
                    <div
                      class="h-full rounded-full bg-primary/70 transition-all"
                      :style="{ width: `${Math.max(4, (g.count / maxRankCount) * 100)}%` }"
                    />
                  </div>
                  <div class="flex shrink-0 items-center gap-2 text-[11px] tabular-nums text-dimmed">
                    <span>{{ formatCompactNumber(g.tokens) }}</span>
                    <span>{{ formatLatency(g.avg_latency_ms) }}</span>
                  </div>
                </div>
              </ULink>
            </li>
          </ul>
        </UCard>
      </div>
    </template>
  </AppPage>
</template>
