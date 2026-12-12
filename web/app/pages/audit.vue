<script setup lang="ts">
import type { TableColumn } from '@nuxt/ui'
import { useQuery } from '@pinia/colada'
import type { AuditEntry } from '~/client'
import { listAuditQuery } from '~/client/@pinia/colada.gen'

const PAGE_SIZE = 30
const page = ref(1)
const ALL = '__all__'
const entity = ref(ALL)
const actorInput = ref('')
const actorFilter = ref('')

let actorTimer: ReturnType<typeof setTimeout> | undefined
watch(actorInput, (value) => {
  clearTimeout(actorTimer)
  actorTimer = setTimeout(() => {
    actorFilter.value = value
    page.value = 1
  }, 350)
})
onBeforeUnmount(() => clearTimeout(actorTimer))

const entityItems = [
  { label: '全部对象', value: ALL },
  { label: '插件配置', value: 'settings:' },
  { label: '管理员', value: 'admin' },
  { label: 'Wiki 协作', value: 'wiki' },
  { label: '定时任务', value: 'scheduler' },
  { label: 'Torappu', value: 'torappu' },
  { label: '订阅推送', value: 'bison' },
  { label: 'GitHub', value: 'github' },
  { label: '群号绑定', value: 'group_binding' },
  { label: 'FGO 推送', value: 'fgo_push' },
  { label: '群友记忆', value: 'user_memory' },
]

watch(entity, () => (page.value = 1))

const hasFilter = computed(() => entity.value !== ALL || Boolean(actorInput.value.trim()))
function resetFilters() {
  entity.value = ALL
  actorInput.value = ''
  actorFilter.value = ''
}

const { data, error, isLoading, asyncStatus, refetch } = useQuery(() => listAuditQuery({
  query: {
    entity: entity.value === ALL ? undefined : entity.value,
    actor: actorFilter.value.trim() || undefined,
    limit: PAGE_SIZE,
    offset: (page.value - 1) * PAGE_SIZE,
  },
}))

function changes(entry: AuditEntry): [string, unknown[]][] {
  const value = entry.detail.changes
  return isPlainObject(value) ? Object.entries(value as Record<string, unknown[]>) : []
}

function brief(value: unknown): string {
  const text = typeof value === 'string' ? value : JSON.stringify(value)
  return text === undefined ? '—' : text.length > 96 ? `${text.slice(0, 96)}…` : text
}

const columns: TableColumn<AuditEntry>[] = [
  { accessorKey: 'at', header: '时间' },
  { accessorKey: 'actor', header: '操作人' },
  { accessorKey: 'entity', header: '对象 / 动作' },
  { accessorKey: 'detail', header: '变更内容' },
]
</script>

<template>
  <AppPage title="审计日志">
    <template #actions>
      <UButton
        v-if="hasFilter"
        label="重置"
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
      <USelect v-model="entity" :items="entityItems" class="w-40" />
      <UInput v-model="actorInput" placeholder="操作人" icon="i-lucide-user" class="w-full sm:w-52">
        <template v-if="actorInput" #trailing>
          <UButton icon="i-lucide-x" color="neutral" variant="link" size="xs" aria-label="清空" @click="actorInput = ''" />
        </template>
      </UInput>
    </div>

    <UAlert v-if="error" color="error" variant="subtle" icon="i-lucide-circle-alert" title="加载失败" :description="errorMessage(error)" />
    <USkeleton v-if="isLoading && !data" class="h-64 rounded-lg" />

    <UCard v-if="data" :ui="{ body: 'p-0 sm:p-0' }">
      <UTable :data="data.items" :columns="columns" :loading="asyncStatus === 'loading'" empty="没有审计记录">
        <template #at-cell="{ row }">
          <UTooltip :text="formatRelativeTime(row.original.at)">
            <span class="whitespace-nowrap font-mono text-xs tabular-nums text-muted">{{ formatDateTime(row.original.at) }}</span>
          </UTooltip>
        </template>
        <template #actor-cell="{ row }">
          <span class="font-mono text-xs font-medium text-highlighted">{{ row.original.actor }}</span>
        </template>
        <template #entity-cell="{ row }">
          <div class="flex flex-wrap items-center gap-1.5">
            <code class="text-xs text-highlighted">{{ row.original.entity }}</code>
            <UBadge :label="row.original.action" color="primary" variant="subtle" size="xs" />
          </div>
        </template>
        <template #detail-cell="{ row }">
          <ul v-if="changes(row.original).length" class="grid max-w-xl gap-1 whitespace-normal text-xs">
            <li
              v-for="[path, [before, after]] in changes(row.original)"
              :key="path"
              class="rounded bg-elevated/45 px-2 py-1 break-all"
            >
              <span class="font-mono font-medium text-highlighted">{{ path }}</span>：
              <span class="font-mono text-error line-through">{{ brief(before) }}</span>
              <span class="mx-1 text-dimmed">→</span>
              <span class="font-mono text-success">{{ brief(after) }}</span>
            </li>
          </ul>
          <code v-else class="block max-w-xl rounded bg-elevated/40 px-2 py-1 whitespace-normal break-all text-xs text-muted">{{ brief(row.original.detail) }}</code>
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
