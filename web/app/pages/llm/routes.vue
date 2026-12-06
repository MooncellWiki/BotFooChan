<script setup lang="ts">
import type { BadgeProps, TableColumn } from '@nuxt/ui'
import { useQuery } from '@pinia/colada'
import type { Route } from '~/client'
import { putRoute } from '~/client'
import { getLlmQuery, listRoutesQuery } from '~/client/@pinia/colada.gen'

const { data, error, isLoading, asyncStatus, refetch } = useQuery(listRoutesQuery())
const llm = useQuery(getLlmQuery())
const { run } = useAction()

const search = ref('')
const aliases = computed(() => (llm.data.value?.models ?? []).map(m => m.alias))
const saving = ref<string | null>(null)

const filtered = computed(() => {
  const q = search.value.trim().toLowerCase()
  const list = data.value ?? []
  if (!q) return list
  return list.filter(r =>
    [r.section_title, r.id, r.description, r.value ?? '', r.detail].some(s => s.toLowerCase().includes(q)),
  )
})

async function change(route: Route, model: string) {
  const next = model.trim()
  if ((next || null) === (route.value || null)) return
  saving.value = route.id
  const result = await run(() => putRoute({
    path: { section: route.section, field: route.field },
    body: { model: next || null },
    throwOnError: true,
  }), `${route.section_title} 已更新`)
  saving.value = null
  if (result) await refetch()
}

const STATUS: Record<Route['status'], { label: string, color: BadgeProps['color'], icon: string }> = {
  ok: { label: '正常', color: 'success', icon: 'i-lucide-circle-check' },
  unset: { label: '未配置', color: 'neutral', icon: 'i-lucide-circle-dashed' },
  missing: { label: '别名不存在', color: 'error', icon: 'i-lucide-circle-alert' },
  no_provider: { label: '服务商不存在', color: 'error', icon: 'i-lucide-circle-alert' },
  no_key: { label: '缺 API Key', color: 'error', icon: 'i-lucide-key-round' },
}

const columns: TableColumn<Route>[] = [
  { accessorKey: 'section_title', header: '功能' },
  { accessorKey: 'value', header: '模型' },
  { accessorKey: 'status', header: '状态' },
]
</script>

<template>
  <AppPage title="模型路由">
    <template #actions>
      <UInput v-model="search" placeholder="搜索…" icon="i-lucide-search" class="w-full sm:w-52">
        <template v-if="search" #trailing>
          <UButton icon="i-lucide-x" color="neutral" variant="link" size="xs" aria-label="清空" @click="search = ''" />
        </template>
      </UInput>
      <UButton label="模型" icon="i-lucide-brain-circuit" color="neutral" variant="ghost" size="sm" to="/llm/models" />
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
      <UTable :data="filtered" :columns="columns" :empty="search ? '没有匹配的路由' : '暂无路由'">
        <template #section_title-cell="{ row }">
          <div class="flex items-center gap-1.5">
            <span class="font-medium text-highlighted">{{ row.original.section_title }}</span>
            <ULink
              :to="`/settings/${row.original.section}`"
              class="text-dimmed transition-colors hover:text-primary"
              aria-label="插件设置"
            >
              <UIcon name="i-lucide-settings-2" class="size-3.5" />
            </ULink>
          </div>
          <p class="font-mono text-xs text-muted">
            {{ row.original.id }}
          </p>
          <p v-if="row.original.description" class="mt-0.5 max-w-md whitespace-pre-line text-xs text-dimmed">
            {{ row.original.description }}
          </p>
        </template>
        <template #value-cell="{ row }">
          <div class="flex items-center gap-1.5">
            <USelectMenu
              :model-value="row.original.value ?? ''"
              :items="aliases"
              create-item
              :loading="saving === row.original.id"
              placeholder="选择别名或输入 服务商:模型名"
              class="w-64"
              @update:model-value="(v: string) => change(row.original, v)"
              @create="(v: string) => change(row.original, v)"
            />
            <UButton
              v-if="row.original.value"
              icon="i-lucide-x"
              color="neutral"
              variant="ghost"
              size="xs"
              aria-label="清空"
              :disabled="saving === row.original.id"
              @click="change(row.original, '')"
            />
          </div>
        </template>
        <template #status-cell="{ row }">
          <UBadge
            :label="STATUS[row.original.status].label"
            :icon="STATUS[row.original.status].icon"
            :color="STATUS[row.original.status].color"
            variant="subtle"
          />
          <p v-if="row.original.status !== 'unset'" class="mt-1 font-mono text-xs text-muted">
            {{ row.original.detail }}
          </p>
        </template>
      </UTable>
    </UCard>
  </AppPage>
</template>
