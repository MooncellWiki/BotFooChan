<script setup lang="ts">
import type { TableColumn } from '@nuxt/ui'
import { useQuery } from '@pinia/colada'
import type { GroupBindingOut } from '~/client'
import { deleteBinding } from '~/client'
import { listBindingsQuery } from '~/client/@pinia/colada.gen'

const { data, error, isLoading, asyncStatus, refetch } = useQuery(listBindingsQuery())
const { run } = useAction()
const { copy } = useCopy()
const search = ref('')

const filtered = computed(() => {
  const q = search.value.trim().toLowerCase()
  const list = data.value ?? []
  if (!q) return list
  return list.filter(b =>
    [b.group_id, b.group_openid, b.bot_id ?? ''].some(s => s.toLowerCase().includes(q)),
  )
})

async function remove(binding: GroupBindingOut) {
  if (await run(() => deleteBinding({ path: { group_id: binding.group_id }, throwOnError: true }), `已删除群 ${binding.group_id} 的绑定`)) await refetch()
}

const columns: TableColumn<GroupBindingOut>[] = [
  { accessorKey: 'group_id', header: '群号' },
  { accessorKey: 'group_openid', header: 'group_openid' },
  { accessorKey: 'online', header: '官方机器人' },
  { accessorKey: 'fgo_push', header: 'FGO 维护推送' },
  { id: 'actions', header: '' },
]
</script>

<template>
  <AppPage title="群号绑定">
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
      <UTable :data="filtered" :columns="columns" :empty="search ? '没有匹配的绑定' : '在群里 @ 官方机器人发送 /官q 绑定 <群号>'">
        <template #group_id-cell="{ row }">
          <button
            type="button"
            class="group inline-flex items-center gap-1 font-mono text-sm font-medium text-highlighted hover:text-primary"
            title="点击复制"
            @click="copy(row.original.group_id, `已复制 ${row.original.group_id}`)"
          >
            <span>{{ row.original.group_id }}</span>
            <UIcon name="i-lucide-copy" class="size-3 text-dimmed opacity-0 transition-opacity group-hover:opacity-100" />
          </button>
        </template>
        <template #group_openid-cell="{ row }">
          <button
            type="button"
            class="group inline-flex items-center gap-1 font-mono text-xs text-muted hover:text-primary"
            title="点击复制"
            @click="copy(row.original.group_openid, '已复制')"
          >
            <span>{{ row.original.group_openid }}</span>
            <UIcon name="i-lucide-copy" class="size-3 text-dimmed opacity-0 transition-opacity group-hover:opacity-100" />
          </button>
        </template>
        <template #online-cell="{ row }">
          <div class="flex flex-wrap items-center gap-1.5">
            <UBadge v-if="row.original.online" label="在线" color="success" variant="subtle" icon="i-lucide-circle-check" size="sm" />
            <UBadge v-else label="不在线" color="warning" variant="subtle" icon="i-lucide-triangle-alert" size="sm" />
            <span v-if="row.original.bot_id" class="font-mono text-xs text-dimmed">{{ row.original.bot_id }}</span>
          </div>
        </template>
        <template #fgo_push-cell="{ row }">
          <UBadge v-if="row.original.fgo_push" label="已开启" icon="i-lucide-check" color="primary" variant="subtle" size="xs" />
          <span v-else class="text-dimmed">—</span>
        </template>
        <template #actions-cell="{ row }">
          <div class="flex justify-end">
            <ConfirmButton
              tooltip="删除绑定"
              :message="`删除群 ${row.original.group_id} 的绑定？`"
              @confirm="remove(row.original)"
            />
          </div>
        </template>
      </UTable>
    </UCard>
  </AppPage>
</template>
