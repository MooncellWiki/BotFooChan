<script setup lang="ts">
import type { TableColumn } from '@nuxt/ui'
import { useQuery } from '@pinia/colada'
import type { AdminOut } from '~/client'
import { addAdmin, removeAdmin } from '~/client'
import { listAdminsQuery } from '~/client/@pinia/colada.gen'

const { data, error, isLoading, asyncStatus, refetch } = useQuery(listAdminsQuery())
const { run, pending } = useAction()
const me = useMe()

const form = reactive({ login: '', note: '' })
async function add() {
  const login = form.login.trim()
  if (!login || pending.value) return
  const result = await run(() => addAdmin({ body: { login, note: form.note.trim() }, throwOnError: true }), `已添加 ${login}`)
  if (result) {
    form.login = ''
    form.note = ''
    await refetch()
  }
}

async function remove(login: string) {
  if (await run(() => removeAdmin({ path: { login }, throwOnError: true }), `已移除 ${login}`)) await refetch()
}

const columns: TableColumn<AdminOut>[] = [
  { accessorKey: 'login', header: 'GitHub 用户名' },
  { accessorKey: 'source', header: '来源' },
  { accessorKey: 'note', header: '备注' },
  { accessorKey: 'added_at', header: '添加' },
  { id: 'actions', header: '' },
]
</script>

<template>
  <AppPage title="管理员">
    <template #actions>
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

    <UCard>
      <form class="flex flex-wrap items-end gap-3" @submit.prevent="add">
        <UFormField label="GitHub 用户名" class="w-full sm:w-56">
          <UInput v-model="form.login" placeholder="octocat" icon="i-lucide-github" class="w-full" />
        </UFormField>
        <UFormField label="备注" class="min-w-0 flex-1 basis-56">
          <UInput v-model="form.note" placeholder="可选" class="w-full" />
        </UFormField>
        <UButton type="submit" label="添加" icon="i-lucide-user-plus" :loading="pending" :disabled="!form.login.trim()" />
      </form>
    </UCard>

    <USkeleton v-if="isLoading && !data" class="h-40 rounded-lg" />

    <UCard v-if="data" :ui="{ body: 'p-0 sm:p-0' }">
      <UTable :data="data" :columns="columns" empty="没有管理员">
        <template #login-cell="{ row }">
          <div class="flex items-center gap-2.5">
            <UAvatar
              :src="`https://github.com/${row.original.login}.png?size=64`"
              :alt="row.original.login"
              size="xs"
            />
            <a
              :href="`https://github.com/${row.original.login}`"
              target="_blank"
              rel="noopener noreferrer"
              class="font-medium text-highlighted hover:text-primary hover:underline"
            >
              {{ row.original.login }}
            </a>
            <UBadge v-if="me?.login.toLowerCase() === row.original.login" label="你" color="primary" variant="subtle" size="xs" />
          </div>
        </template>
        <template #source-cell="{ row }">
          <UBadge
            :label="row.original.source === 'env' ? '.env' : '数据库'"
            :icon="row.original.source === 'env' ? 'i-lucide-file-code' : 'i-lucide-database'"
            :color="row.original.source === 'env' ? 'warning' : 'neutral'"
            variant="subtle"
            size="sm"
          />
        </template>
        <template #note-cell="{ row }">
          <span v-if="row.original.note" class="text-sm text-default">{{ row.original.note }}</span>
          <span v-else class="text-dimmed">—</span>
        </template>
        <template #added_at-cell="{ row }">
          <div v-if="row.original.added_at" class="flex flex-col font-mono text-xs tabular-nums text-muted">
            <span>{{ row.original.added_by }}</span>
            <span class="text-[11px] text-dimmed">{{ formatDateTime(row.original.added_at) }}</span>
          </div>
          <span v-else class="text-dimmed">—</span>
        </template>
        <template #actions-cell="{ row }">
          <div class="flex justify-end">
            <ConfirmButton
              v-if="row.original.source === 'database'"
              tooltip="移除管理员"
              :message="`移除管理员 ${row.original.login}？`"
              @confirm="remove(row.original.login)"
            />
          </div>
        </template>
      </UTable>
    </UCard>
  </AppPage>
</template>
