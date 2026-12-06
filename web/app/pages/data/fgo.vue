<script setup lang="ts">
import type { TableColumn } from '@nuxt/ui'
import { useQuery } from '@pinia/colada'
import type { FgoPushGroup } from '~/client'
import { addFgoGroup, removeFgoGroup } from '~/client'
import { listFgoGroupsQuery } from '~/client/@pinia/colada.gen'

const { data, error, isLoading, asyncStatus, refetch } = useQuery(listFgoGroupsQuery())
const { run, pending } = useAction()
const { copy } = useCopy()
const groupId = ref('')

const valid = computed(() => /^\d+$/.test(groupId.value.trim()) && Number(groupId.value.trim()) > 0)

async function add() {
  if (!valid.value) return
  const id = Number(groupId.value.trim())
  if (await run(() => addFgoGroup({ body: { group_id: id }, throwOnError: true }), `已开启群 ${id} 的维护推送`)) {
    groupId.value = ''
    await refetch()
  }
}
async function remove(id: number) {
  if (await run(() => removeFgoGroup({ path: { group_id: id }, throwOnError: true }), `已关闭群 ${id} 的维护推送`)) await refetch()
}

const columns: TableColumn<FgoPushGroup>[] = [
  { accessorKey: 'group_id', header: '群号' },
  { accessorKey: 'bound', header: '绑定状态' },
  { id: 'actions', header: '' },
]
</script>

<template>
  <AppPage title="FGO 维护推送">
    <template #actions>
      <UButton label="群号绑定" icon="i-lucide-link" color="neutral" variant="ghost" size="sm" to="/data/bindings" />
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

    <UCard>
      <form class="flex flex-wrap items-end gap-3" @submit.prevent="add">
        <UFormField label="群号" class="min-w-0 flex-1 sm:max-w-xs">
          <UInput v-model="groupId" inputmode="numeric" placeholder="123456789" class="w-full" />
        </UFormField>
        <UButton type="submit" label="开启推送" icon="i-lucide-bell-plus" :loading="pending" :disabled="!valid" />
      </form>
    </UCard>

    <UAlert v-if="error" color="error" variant="subtle" icon="i-lucide-circle-alert" title="加载失败" :description="errorMessage(error)" />
    <USkeleton v-if="isLoading && !data" class="h-36 rounded-lg" />

    <UCard v-if="data" :ui="{ body: 'p-0 sm:p-0' }">
      <UTable :data="data" :columns="columns" empty="还没有群开启推送">
        <template #group_id-cell="{ row }">
          <button
            type="button"
            class="group inline-flex items-center gap-1 font-mono text-sm font-medium text-highlighted hover:text-primary"
            title="点击复制群号"
            @click="copy(String(row.original.group_id), `已复制群号 ${row.original.group_id}`)"
          >
            <span>{{ row.original.group_id }}</span>
            <UIcon name="i-lucide-copy" class="size-3 text-dimmed opacity-0 transition-opacity group-hover:opacity-100" />
          </button>
        </template>
        <template #bound-cell="{ row }">
          <UBadge v-if="row.original.bound" label="已绑定" icon="i-lucide-circle-check" color="success" variant="subtle" size="sm" />
          <div v-else class="flex flex-wrap items-center gap-2">
            <UBadge label="未绑定，推不出去" color="warning" variant="subtle" icon="i-lucide-triangle-alert" size="sm" />
            <ULink to="/data/bindings" class="text-xs text-primary hover:underline">
              去检查绑定
            </ULink>
          </div>
        </template>
        <template #actions-cell="{ row }">
          <div class="flex justify-end">
            <ConfirmButton
              tooltip="关闭推送"
              :message="`关闭群 ${row.original.group_id} 的维护推送？`"
              @confirm="remove(row.original.group_id)"
            />
          </div>
        </template>
      </UTable>
    </UCard>
  </AppPage>
</template>
