<template>
  <div class="flex h-screen overflow-hidden bg-background font-sans">
    <AppSidebar />
    <main class="flex-1 overflow-y-auto">
      <Transition name="page" mode="out-in">
        <slot />
      </Transition>
    </main>
    <!-- Tour overlay — mounted once at layout level, Teleport to body -->
    <TourOverlay />
  </div>
</template>

<style scoped>
.page-enter-active,
.page-leave-active {
  transition: all 200ms ease-out;
}

.page-enter-from {
  opacity: 0;
  transform: translateY(8px);
}

.page-leave-to {
  opacity: 0;
}
</style>
