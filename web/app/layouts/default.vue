<script setup lang="ts">
import type { CommandPaletteGroup, CommandPaletteItem, DropdownMenuItem, NavigationMenuItem } from '@nuxt/ui'
import { logout } from '~/client'

const me = useMe()
const toast = useToast()

interface NavEntry {
  label: string
  icon: string
  to: string
  suffix?: string
}

const navSections: { title?: string, items: NavEntry[] }[] = [
  {
    items: [
      { label: '概览', icon: 'i-lucide-gauge', to: '/', suffix: 'overview' },
      { label: '日志', icon: 'i-lucide-scroll', to: '/logs', suffix: 'logs' },
    ],
  },
  {
    title: 'Wiki 协作',
    items: [
      { label: '工单与审阅', icon: 'i-lucide-clipboard-check', to: '/wiki/tickets', suffix: 'wiki tickets diff approval' },
      { label: '工作区与审批人', icon: 'i-lucide-shield-check', to: '/wiki/workspaces', suffix: 'wiki workspace approvers' },
      { label: '编辑规范库', icon: 'i-lucide-book-open-check', to: '/wiki/rules', suffix: 'wiki rules' },
    ],
  },
  {
    title: 'LLM',
    items: [
      { label: '模型', icon: 'i-lucide-brain-circuit', to: '/llm/models', suffix: 'models providers' },
      { label: '模型路由', icon: 'i-lucide-route', to: '/llm/routes', suffix: 'routes' },
      { label: '提示词', icon: 'i-lucide-message-square-text', to: '/llm/prompts', suffix: 'prompts' },
      { label: '调用记录', icon: 'i-lucide-history', to: '/llm/invocations', suffix: 'invocations' },
    ],
  },
  {
    title: '数据',
    items: [
      { label: '订阅推送', icon: 'i-lucide-rss', to: '/data/bison', suffix: 'bison' },
      { label: 'GitHub', icon: 'i-lucide-github', to: '/data/github', suffix: 'github' },
      { label: '群号绑定', icon: 'i-lucide-link', to: '/data/bindings', suffix: 'bindings' },
      { label: 'FGO 维护推送', icon: 'i-lucide-bell-ring', to: '/data/fgo', suffix: 'fgo' },
      { label: '群友记忆', icon: 'i-lucide-notebook-text', to: '/data/memory', suffix: 'memory' },
    ],
  },
  {
    title: '运维',
    items: [
      { label: '插件', icon: 'i-lucide-puzzle', to: '/ops/plugins', suffix: 'plugins' },
      { label: '定时任务', icon: 'i-lucide-calendar-clock', to: '/ops/scheduler', suffix: 'scheduler jobs' },
      { label: 'Torappu 重跑', icon: 'i-lucide-rotate-cw', to: '/ops/torappu', suffix: 'torappu' },
    ],
  },
  {
    title: '配置',
    items: [
      { label: '插件设置', icon: 'i-lucide-settings-2', to: '/settings', suffix: 'settings' },
      { label: '管理员', icon: 'i-lucide-shield-user', to: '/admins', suffix: 'admins' },
      { label: '审计日志', icon: 'i-lucide-scroll-text', to: '/audit', suffix: 'audit' },
    ],
  },
]

const nav: NavigationMenuItem[][] = navSections.map(section => [
  ...(section.title ? [{ label: section.title, type: 'label' as const }] : []),
  ...section.items.map(item => ({ label: item.label, icon: item.icon, to: item.to })),
])

const searchGroups = computed<CommandPaletteGroup<CommandPaletteItem>[]>(() =>
  navSections.map(section => ({
    id: section.title ?? 'main',
    label: section.title ?? '常用',
    items: section.items.map(item => ({
      label: item.label,
      suffix: item.suffix,
      icon: item.icon,
      to: item.to,
    })),
  })),
)

const isNonProd = computed(() => Boolean(me.value?.environment && me.value.environment !== 'prod'))

async function signOut() {
  const { error } = await logout()
  if (error) {
    toast.add({ title: '退出登录失败', description: errorMessage(error), color: 'error' })
    return
  }
  me.value = null
  await navigateTo('/login')
}

const userMenu = computed<DropdownMenuItem[][]>(() => {
  const current = me.value
  if (!current) return []
  return [
    [{
      type: 'label',
      label: current.name || current.login,
      avatar: { src: current.avatar_url || undefined, alt: current.login },
    }],
    [{
      label: `@${current.login}`,
      icon: 'i-lucide-external-link',
      to: `https://github.com/${current.login}`,
      target: '_blank',
    }],
    [{
      label: '退出登录',
      icon: 'i-lucide-log-out',
      color: 'error',
      onSelect: signOut,
    }],
  ]
})
</script>

<template>
  <UDashboardGroup unit="rem">
    <UDashboardSidebar
      id="main"
      collapsible
      resizable
      :min-size="13"
      :default-size="15.5"
      :max-size="20"
      class="bg-elevated/35"
      :ui="{
        header: 'border-b border-default/60',
        footer: 'border-t border-default/60',
      }"
    >
      <template #header="{ collapsed }">
        <ULink to="/" class="flex w-full items-center gap-2.5 px-0.5 py-0.5 transition-opacity hover:opacity-90" :class="collapsed ? 'justify-center' : ''">
          <span class="flex size-8 shrink-0 items-center justify-center rounded-lg bg-primary/12 text-primary ring-1 ring-inset ring-primary/25">
            <UIcon name="i-lucide-bot" class="size-4.5" />
          </span>
          <div v-if="!collapsed" class="flex min-w-0 flex-1 items-center gap-1.5">
            <span class="truncate text-sm font-semibold tracking-tight text-highlighted">BotFooChan</span>
            <UBadge
              v-if="isNonProd"
              :label="me?.environment"
              color="warning"
              variant="subtle"
              size="xs"
            />
          </div>
        </ULink>
      </template>

      <template #default="{ collapsed }">
        <UDashboardSearchButton :collapsed="collapsed" label="跳转…" class="mb-1" />

        <UNavigationMenu
          :collapsed="collapsed"
          :items="nav"
          orientation="vertical"
          tooltip
          popover
          :ui="{
            list: 'space-y-0.5',
            label: 'pt-2 pb-1 text-[11px] font-semibold tracking-wider text-dimmed',
            link: 'py-1.5',
          }"
        />
      </template>

      <template #footer="{ collapsed }">
        <div class="flex w-full items-center gap-1" :class="collapsed ? 'flex-col' : ''">
          <UDropdownMenu
            v-if="me"
            :items="userMenu"
            :content="{ align: 'center', collisionPadding: 12 }"
            class="min-w-0 flex-1"
            :class="collapsed ? 'w-full' : ''"
          >
            <UButton
              :avatar="{ src: me.avatar_url || undefined, alt: me.login }"
              :label="collapsed ? undefined : (me.name || me.login)"
              :trailing-icon="collapsed ? undefined : 'i-lucide-chevrons-up-down'"
              :square="collapsed"
              color="neutral"
              variant="ghost"
              block
              class="data-[state=open]:bg-elevated"
              :ui="{ trailingIcon: 'ms-auto text-dimmed' }"
            />
          </UDropdownMenu>
          <UColorModeButton size="sm" />
        </div>
      </template>
    </UDashboardSidebar>

    <UDashboardSearch
      :groups="searchGroups"
      placeholder="跳转页面或切换主题…"
      shortcut="meta_k"
    />

    <slot />
  </UDashboardGroup>
</template>
