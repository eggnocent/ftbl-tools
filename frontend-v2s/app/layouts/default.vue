<script setup lang="ts">
const route = useRoute()
const sidebarCollapsed = ref(false)
const mobileNavOpen = ref(false)

function onKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape') mobileNavOpen.value = false
}

onMounted(() => {
  sidebarCollapsed.value = localStorage.getItem('ftbl-sidebar-collapsed') === 'true'
  window.addEventListener('keydown', onKeydown)
})

onUnmounted(() => window.removeEventListener('keydown', onKeydown))

watch(sidebarCollapsed, value => {
  if (import.meta.client) localStorage.setItem('ftbl-sidebar-collapsed', String(value))
})

watch(() => route.path, () => {
  mobileNavOpen.value = false
})
</script>

<template>
  <div class="flex h-dvh min-w-0 overflow-hidden bg-background font-sans">
    <div class="hidden h-full shrink-0 lg:block">
      <AppSidebar :collapsed="sidebarCollapsed" />
    </div>

    <div class="flex min-w-0 flex-1 flex-col">
      <AppTopbar
        :sidebar-collapsed="sidebarCollapsed"
        @toggle-sidebar="sidebarCollapsed = !sidebarCollapsed"
        @open-mobile-nav="mobileNavOpen = true"
      />
      <main id="main-content" class="min-w-0 max-w-full flex-1 overflow-x-hidden overflow-y-auto overscroll-contain">
        <Transition name="page" mode="out-in">
          <slot />
        </Transition>
      </main>
    </div>

    <Transition name="mobile-nav">
      <div v-if="mobileNavOpen" class="fixed inset-0 z-50 flex lg:hidden">
        <button
          class="absolute inset-0 bg-brand-ink/55 backdrop-blur-sm"
          aria-label="Tutup navigasi"
          @click="mobileNavOpen = false"
        />
        <div class="relative h-full shadow-nav">
          <AppSidebar mobile @navigate="mobileNavOpen = false" />
        </div>
      </div>
    </Transition>

    <TourOverlay />
  </div>
</template>

<style scoped>
.page-enter-active,
.page-leave-active {
  transition: opacity 160ms ease, transform 160ms ease;
}

.page-enter-from {
  opacity: 0;
  transform: translateY(4px);
}

.page-leave-to {
  opacity: 0;
}

.mobile-nav-enter-active,
.mobile-nav-leave-active {
  transition: opacity 180ms ease;
}

.mobile-nav-enter-active > div,
.mobile-nav-leave-active > div {
  transition: transform 180ms ease;
}

.mobile-nav-enter-from,
.mobile-nav-leave-to {
  opacity: 0;
}

.mobile-nav-enter-from > div,
.mobile-nav-leave-to > div {
  transform: translateX(-100%);
}
</style>
