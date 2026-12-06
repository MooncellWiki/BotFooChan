<script setup lang="ts">
definePageMeta({ layout: false })

useHead({ title: '登录 - BotFooChan' })

const route = useRoute()
const config = useRuntimeConfig()

const ERRORS: Record<string, string> = {
  denied: '已取消 GitHub 授权',
  expired: '登录超时，请重试',
  github: 'GitHub 授权出错，请稍后再试',
  unavailable: '后台未配置 GitHub OAuth',
}

const error = computed(() => {
  const code = route.query.error
  if (typeof code !== 'string') return null
  if (code === 'forbidden') {
    const login = typeof route.query.login === 'string' ? route.query.login : ''
    return `${login} 不在管理员名单内`
  }
  return ERRORS[code] ?? '登录失败'
})

// 登录是整页跳转：先到后端，后端再跳去 GitHub 授权，回来时种好 cookie 跳回 next
const loginHref = computed(() => {
  const base = config.app.baseURL.replace(/\/$/, '')
  const next = route.query.next
  const path = typeof next === 'string' && next.startsWith('/') && !next.startsWith('//')
    ? next
    : '/'
  return `${base}/api/auth/login?${new URLSearchParams({ next: base + path })}`
})
</script>

<template>
  <div class="login-backdrop relative flex min-h-svh flex-col items-center justify-center p-4">
    <div class="absolute top-4 right-4">
      <UColorModeButton color="neutral" variant="ghost" />
    </div>

    <div class="w-full max-w-sm">
      <UCard
        class="shadow-lg ring-1 ring-default/80 backdrop-blur-sm"
        :ui="{ body: 'p-6 sm:p-7' }"
      >
        <div class="flex flex-col items-center text-center">
          <div class="mb-4 flex size-13 items-center justify-center rounded-2xl bg-primary/12 text-primary shadow-xs ring-1 ring-inset ring-primary/25">
            <UIcon name="i-lucide-bot" class="size-7" />
          </div>
          <h1 class="text-xl font-semibold tracking-tight text-highlighted">
            BotFooChan
          </h1>
          <p class="mt-1 text-sm text-muted">
            管理员登录
          </p>
        </div>

        <UAlert
          v-if="error"
          class="mt-5"
          color="error"
          variant="subtle"
          icon="i-lucide-circle-alert"
          :title="error"
        />

        <div class="mt-6">
          <UButton
            :to="loginHref"
            external
            block
            size="lg"
            icon="i-lucide-github"
            label="使用 GitHub 登录"
          />
        </div>
      </UCard>
    </div>
  </div>
</template>
