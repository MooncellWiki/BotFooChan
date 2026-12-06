<script setup lang="ts">
import type { TableColumn } from '@nuxt/ui'
import { useQuery } from '@pinia/colada'
import type { MemorySummary } from '~/client'
import { deleteMemory, getMemoryDetail, putMemory } from '~/client'
import { listMemoriesQuery } from '~/client/@pinia/colada.gen'

const PAGE_SIZE = 30
const page = ref(1)
const search = ref('')
const query = ref('')
let debounce: ReturnType<typeof setTimeout> | undefined
watch(search, (value) => {
  clearTimeout(debounce)
  debounce = setTimeout(() => {
    query.value = value
    page.value = 1
  }, 350)
})
onBeforeUnmount(() => clearTimeout(debounce))

const { data, error, isLoading, asyncStatus, refetch } = useQuery(() => listMemoriesQuery({
  query: { q: query.value.trim() || undefined, limit: PAGE_SIZE, offset: (page.value - 1) * PAGE_SIZE },
}))
const { run, pending } = useAction()

const open = ref(false)
const openingUser = ref<string | null>(null)
const userId = ref('')
const content = ref('')
const original = ref('')

const dirty = computed(() => content.value !== original.value)

async function view(row: MemorySummary) {
  openingUser.value = row.user_id
  const result = await run(() => getMemoryDetail({ path: { user_id: row.user_id }, throwOnError: true }))
  openingUser.value = null
  if (!result) return
  userId.value = row.user_id
  content.value = original.value = result.data.content
  open.value = true
}
async function save() {
  if (!dirty.value || pending.value) return
  const result = await run(() => putMemory({ path: { user_id: userId.value }, body: { content: content.value }, throwOnError: true }), '档案已保存')
  if (result) {
    content.value = original.value = result.data.content
    await refetch()
  }
}
async function clear() {
  if (await run(() => deleteMemory({ path: { user_id: userId.value }, throwOnError: true }), '档案已清空')) {
    open.value = false
    await refetch()
  }
}

const columns: TableColumn<MemorySummary>[] = [
  { accessorKey: 'user_id', header: '用户 id' },
  { accessorKey: 'preview', header: '档案预览' },
  { accessorKey: 'length', header: '字数' },
  { accessorKey: 'updated_at', header: '最后更新' },
  { id: 'arrow', header: '' },
]
</script>

<template>
  <AppPage title="群友记忆">
    <template #actions>
      <UInput v-model="search" placeholder="搜索…" icon="i-lucide-search" class="w-full sm:w-56">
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
    <USkeleton v-if="isLoading && !data" class="h-64 rounded-lg" />

    <UCard v-if="data" :ui="{ body: 'p-0 sm:p-0' }">
      <UTable
        :data="data.items"
        :columns="columns"
        :loading="asyncStatus === 'loading'"
        :empty="query ? '没有匹配的档案' : '还没有群友档案'"
        :ui="{ tr: 'cursor-pointer transition-colors hover:bg-elevated/50' }"
        @select="(_e: Event, row: { original: MemorySummary }) => view(row.original)"
      >
        <template #user_id-cell="{ row }">
          <span class="font-mono text-xs font-medium text-highlighted">{{ row.original.user_id }}</span>
        </template>
        <template #preview-cell="{ row }">
          <p class="line-clamp-2 max-w-xl whitespace-normal text-xs text-default">
            {{ row.original.preview }}
          </p>
        </template>
        <template #length-cell="{ row }">
          <span class="font-mono text-xs tabular-nums text-muted">{{ row.original.length }} 字</span>
        </template>
        <template #updated_at-cell="{ row }">
          <UTooltip :text="formatRelativeTime(row.original.updated_at)">
            <span class="whitespace-nowrap font-mono text-xs tabular-nums text-muted">{{ formatDateTime(row.original.updated_at) }}</span>
          </UTooltip>
        </template>
        <template #arrow-cell="{ row }">
          <UIcon
            :name="openingUser === row.original.user_id ? 'i-lucide-loader-circle' : 'i-lucide-chevron-right'"
            class="size-4 text-dimmed"
            :class="openingUser === row.original.user_id ? 'animate-spin' : ''"
          />
        </template>
      </UTable>
      <template #footer>
        <div class="flex flex-wrap items-center justify-between gap-3">
          <span class="text-xs tabular-nums text-muted">共 {{ data.total.toLocaleString() }} 份</span>
          <UPagination v-model:page="page" :total="data.total" :items-per-page="PAGE_SIZE" :sibling-count="1" :show-edges="false" size="sm" />
        </div>
      </template>
    </UCard>

    <UModal v-model:open="open" :title="userId" :ui="{ content: 'sm:max-w-2xl' }">
      <template #body>
        <UTextarea
          v-model="content"
          autoresize
          :rows="12"
          :maxrows="30"
          class="w-full"
          @keydown.meta.s.prevent="save"
          @keydown.ctrl.s.prevent="save"
        />
        <p class="mt-2 font-mono text-xs tabular-nums text-dimmed">
          {{ content.length }} 字<template v-if="dirty">（原 {{ original.length }} 字）</template>
        </p>
      </template>
      <template #footer>
        <div class="flex w-full items-center justify-between gap-2">
          <ConfirmButton label="清空档案" :message="`清空 ${userId} 的整份档案？`" @confirm="clear" />
          <div class="flex items-center gap-2">
            <UBadge v-if="dirty" label="未保存" color="warning" variant="subtle" size="xs" />
            <UButton label="关闭" color="neutral" variant="ghost" @click="open = false" />
            <UButton label="保存" icon="i-lucide-save" :loading="pending" :disabled="!dirty" @click="save" />
          </div>
        </div>
      </template>
    </UModal>
  </AppPage>
</template>
