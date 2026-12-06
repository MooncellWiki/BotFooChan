<script setup lang="ts">
import type { TableColumn } from '@nuxt/ui'
import { useQuery } from '@pinia/colada'
import type { GitHubGroup, GitHubSubscription, GitHubUser } from '~/client'
import { deleteGithubSubscription, unauthGithubUser, unbindGithubGroup } from '~/client'
import { getGithubQuery } from '~/client/@pinia/colada.gen'

const { data, error, isLoading, asyncStatus, refetch } = useQuery(getGithubQuery())
const { run } = useAction()
const search = ref('')

const q = computed(() => search.value.trim().toLowerCase())

const filteredGroups = computed(() =>
  (data.value?.groups ?? []).filter(g => !q.value || [g.label, g.bind_repo ?? ''].some(s => s.toLowerCase().includes(q.value))),
)
const filteredSubs = computed(() =>
  (data.value?.subscriptions ?? []).filter(s => !q.value || [s.label, s.repo, s.event, ...(s.action ?? [])].some(v => v.toLowerCase().includes(q.value))),
)
const filteredUsers = computed(() =>
  (data.value?.users ?? []).filter(u => !q.value || u.label.toLowerCase().includes(q.value)),
)

const tabs = computed(() => [
  { label: '群绑定', slot: 'groups' as const, icon: 'i-lucide-link', badge: filteredGroups.value.length },
  { label: '仓库订阅', slot: 'subs' as const, icon: 'i-lucide-bell', badge: filteredSubs.value.length },
  { label: '授权用户', slot: 'users' as const, icon: 'i-lucide-key-round', badge: filteredUsers.value.length },
])

async function unbind(group: GitHubGroup) {
  if (await run(() => unbindGithubGroup({ path: { group_id: group.id }, throwOnError: true }), '已解除绑定')) await refetch()
}
async function unsubscribe(sub: GitHubSubscription) {
  if (await run(() => deleteGithubSubscription({ path: { subscription_id: sub.id }, throwOnError: true }), '已删除订阅')) await refetch()
}
async function unauth(user: GitHubUser) {
  if (await run(() => unauthGithubUser({ path: { user_id: user.id }, throwOnError: true }), '已撤销授权')) await refetch()
}

const groupColumns: TableColumn<GitHubGroup>[] = [
  { accessorKey: 'label', header: '群' },
  { accessorKey: 'bind_repo', header: '绑定的仓库' },
  { id: 'actions', header: '' },
]
const subColumns: TableColumn<GitHubSubscription>[] = [
  { accessorKey: 'label', header: '推送到' },
  { accessorKey: 'repo', header: '仓库' },
  { accessorKey: 'event', header: '事件' },
  { id: 'actions', header: '' },
]
const userColumns: TableColumn<GitHubUser>[] = [
  { accessorKey: 'label', header: '用户' },
  { accessorKey: 'authorized', header: '授权状态' },
  { id: 'actions', header: '' },
]
</script>

<template>
  <AppPage title="GitHub">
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
    <USkeleton v-if="isLoading && !data" class="h-64 rounded-lg" />

    <UTabs v-if="data" :items="tabs" variant="link" class="w-full">
      <template #groups>
        <UCard class="mt-2" :ui="{ body: 'p-0 sm:p-0' }">
          <UTable :data="filteredGroups" :columns="groupColumns" :empty="search ? '没有匹配的群绑定' : '没有群绑定仓库'">
            <template #label-cell="{ row }">
              <span class="font-mono text-xs text-highlighted">{{ row.original.label }}</span>
            </template>
            <template #bind_repo-cell="{ row }">
              <a
                v-if="row.original.bind_repo"
                :href="`https://github.com/${row.original.bind_repo}`"
                target="_blank"
                rel="noopener noreferrer"
                class="inline-flex items-center gap-1 font-medium text-primary hover:underline"
              >
                <span>{{ row.original.bind_repo }}</span>
                <UIcon name="i-lucide-external-link" class="size-3 text-dimmed" />
              </a>
              <span v-else class="text-dimmed">—</span>
            </template>
            <template #actions-cell="{ row }">
              <div class="flex justify-end">
                <ConfirmButton
                  v-if="row.original.bind_repo"
                  icon="i-lucide-unlink"
                  tooltip="解除绑定"
                  :message="`解除 ${row.original.bind_repo} 的绑定？`"
                  @confirm="unbind(row.original)"
                />
              </div>
            </template>
          </UTable>
        </UCard>
      </template>

      <template #subs>
        <UCard class="mt-2" :ui="{ body: 'p-0 sm:p-0' }">
          <UTable :data="filteredSubs" :columns="subColumns" :empty="search ? '没有匹配的订阅' : '没有仓库订阅'">
            <template #label-cell="{ row }">
              <span class="font-mono text-xs text-highlighted">{{ row.original.label }}</span>
            </template>
            <template #repo-cell="{ row }">
              <a
                :href="`https://github.com/${row.original.repo}`"
                target="_blank"
                rel="noopener noreferrer"
                class="inline-flex items-center gap-1 font-medium text-primary hover:underline"
              >
                <span>{{ row.original.repo }}</span>
                <UIcon name="i-lucide-external-link" class="size-3 text-dimmed" />
              </a>
            </template>
            <template #event-cell="{ row }">
              <div class="flex flex-wrap items-center gap-1">
                <UBadge :label="row.original.event" color="neutral" variant="subtle" size="sm" />
                <UBadge v-for="act in row.original.action ?? []" :key="act" :label="act" color="neutral" variant="outline" size="xs" />
              </div>
            </template>
            <template #actions-cell="{ row }">
              <div class="flex justify-end">
                <ConfirmButton
                  tooltip="删除订阅"
                  :message="`删除对 ${row.original.repo} ${row.original.event} 的订阅？`"
                  @confirm="unsubscribe(row.original)"
                />
              </div>
            </template>
          </UTable>
        </UCard>
      </template>

      <template #users>
        <UCard class="mt-2" :ui="{ body: 'p-0 sm:p-0' }">
          <UTable :data="filteredUsers" :columns="userColumns" :empty="search ? '没有匹配的用户' : '没有用户'">
            <template #label-cell="{ row }">
              <span class="font-mono text-xs text-highlighted">{{ row.original.label }}</span>
            </template>
            <template #authorized-cell="{ row }">
              <UBadge
                :label="row.original.authorized ? '已授权' : '未授权'"
                :icon="row.original.authorized ? 'i-lucide-circle-check' : 'i-lucide-circle-dashed'"
                :color="row.original.authorized ? 'success' : 'neutral'"
                variant="subtle"
                size="sm"
              />
            </template>
            <template #actions-cell="{ row }">
              <div class="flex justify-end">
                <ConfirmButton
                  v-if="row.original.authorized"
                  icon="i-lucide-key-round"
                  tooltip="撤销授权"
                  :message="`撤销 ${row.original.label} 的 GitHub 授权？`"
                  @confirm="unauth(row.original)"
                />
              </div>
            </template>
          </UTable>
        </UCard>
      </template>
    </UTabs>
  </AppPage>
</template>
