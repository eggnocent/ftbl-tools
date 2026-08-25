<script setup lang="ts">
import { ref, watch, computed, nextTick, onMounted, onUnmounted } from 'vue'
import { ChevronLeft, ChevronRight, X, MapPin } from 'lucide-vue-next'
import { useTour } from '~/composables/useTour'

const { isActive, currentStep, currentIndex, totalSteps, isFirst, isLast, progress, matchId, next, prev, endTour, setMatchId, setRequestedTab } = useTour()

const router = useRouter()
const config = useRuntimeConfig()

// ─── Spotlight rect ────────────────────────────────────────────────────────────
interface Rect { top: number; left: number; width: number; height: number }
const targetRect   = ref<Rect | null>(null)
const tooltipPos   = ref({ top: 0, left: 0, arrowSide: '' as string })
const isTransition = ref(false)
const isReady      = ref(false)
const PADDING      = 10  // px around highlighted element

// ─── Navigate + find element ───────────────────────────────────────────────────
let prevStep: typeof currentStep.value | null = null

async function resolveStep() {
  isReady.value    = false
  isTransition.value = true
  const step = currentStep.value
  if (!step) return

  // 0. Dispatch closeEvent dari step sebelumnya
  if (prevStep?.closeEvent) {
    window.dispatchEvent(new Event(prevStep.closeEvent))
    await delay(150)
  }
  prevStep = step

  // 1. Navigate to route if needed
  const route = useRoute()

  if (step.isMatchDetail) {
    // Perlu matchId — coba fetch jika belum ada
    if (!matchId.value) {
      try {
        const res = await $fetch<{ id: number }[]>('/matches', {
          baseURL: config.public.apiBase,
          query: { status: 'scheduled', limit: 1 },
        })
        const id = Array.isArray(res) ? res[0]?.id : undefined
        if (id) setMatchId(id)
      } catch { /* skip */ }
    }
    // Fallback: ambil match apapun
    if (!matchId.value) {
      try {
        const res = await $fetch<{ id: number }[]>('/matches', {
          baseURL: config.public.apiBase,
          query: { limit: 1 },
        })
        const id = Array.isArray(res) ? res[0]?.id : undefined
        if (id) setMatchId(id)
      } catch { /* skip */ }
    }
    const targetRoute = matchId.value ? `/matches/${matchId.value}` : null
    if (targetRoute && route.path !== targetRoute) {
      await router.push(targetRoute)
      await nextTick()
      await delay(1200)  // match detail butuh lebih lama — banyak API calls
    }
  } else if (step.route && route.path !== step.route) {
    await router.push(step.route)
    await nextTick()
    await delay(400)
  }

  // 2. Handle openEvent — tab switch pakai reactive state, dropdown pakai custom event
  if (step.openEvent) {
    if (step.openEvent.startsWith('tour:tab-')) {
      // Set reactive state → match detail page watch ini langsung (tidak perlu listener timing)
      const tab = step.openEvent.replace('tour:tab-', '')
      setRequestedTab(tab)
      await nextTick()
      await delay(150)
    } else {
      // Dropdown / menu — dispatch custom event ke halaman yang sudah mounted
      window.dispatchEvent(new Event(step.openEvent))
      await delay(200)
    }
  }

  // 3. Find target element
  if (!step.target) {
    targetRect.value = null
    isTransition.value = false
    isReady.value    = true
    return
  }

  const el = await waitForElement(step.target, 2000)
  if (el) {
    updateRect(el)
    el.scrollIntoView({ behavior: 'smooth', block: 'center', inline: 'nearest' })
    await delay(300)
    updateRect(el)
  } else {
    targetRect.value = null
  }

  isTransition.value = false
  isReady.value = true
}

function updateRect(el: Element) {
  const r = el.getBoundingClientRect()
  targetRect.value = { top: r.top, left: r.left, width: r.width, height: r.height }
  computeTooltipPos(r)
}

function computeTooltipPos(r: DOMRect) {
  const TOOLTIP_W = 360
  const TOOLTIP_H = 280
  const vw = window.innerWidth
  const vh = window.innerHeight
  const step = currentStep.value

  const spaceBottom = vh - r.bottom - PADDING
  const spaceTop    = r.top - PADDING
  const spaceRight  = vw - r.right - PADDING
  const spaceLeft   = r.left - PADDING

  let top = 0, left = 0, arrowSide = ''

  const pos = step?.position

  if (pos === 'center') {
    targetRect.value = null
    return
  }

  if (pos === 'right' || (pos !== 'left' && pos !== 'top' && pos !== 'bottom' && pos !== 'bottom-left' && spaceRight >= TOOLTIP_W + 20)) {
    // Right side
    top  = Math.max(10, Math.min(r.top + r.height / 2 - TOOLTIP_H / 2, vh - TOOLTIP_H - 10))
    left = r.right + PADDING + 12
    arrowSide = 'left'
  } else if (pos === 'left' || spaceLeft >= TOOLTIP_W + 20) {
    top  = Math.max(10, Math.min(r.top + r.height / 2 - TOOLTIP_H / 2, vh - TOOLTIP_H - 10))
    left = r.left - TOOLTIP_W - PADDING - 12
    arrowSide = 'right'
  } else if (pos === 'top' || (pos !== 'bottom' && pos !== 'bottom-left' && spaceTop >= TOOLTIP_H + 20)) {
    top  = r.top - TOOLTIP_H - PADDING - 12
    left = Math.max(10, Math.min(r.left + r.width / 2 - TOOLTIP_W / 2, vw - TOOLTIP_W - 10))
    arrowSide = 'bottom'
  } else {
    // bottom or bottom-left
    top  = r.bottom + PADDING + 12
    if (pos === 'bottom-left') {
      left = Math.max(10, r.right - TOOLTIP_W)
    } else {
      left = Math.max(10, Math.min(r.left + r.width / 2 - TOOLTIP_W / 2, vw - TOOLTIP_W - 10))
    }
    arrowSide = 'top'
  }

  tooltipPos.value = { top, left, arrowSide }
}

// ─── Overlay rects (4 divs creating the hole) ─────────────────────────────────
const topRect    = computed(() => {
  if (!targetRect.value) return null
  const { top, left, width } = targetRect.value
  return { top: 0, left: 0, width: '100%', height: `${Math.max(0, top - PADDING)}px` }
})
const bottomRect = computed(() => {
  if (!targetRect.value) return null
  const { top, height } = targetRect.value
  const b = top + height + PADDING
  return { top: `${b}px`, left: 0, width: '100%', height: `calc(100vh - ${b}px)` }
})
const leftRect   = computed(() => {
  if (!targetRect.value) return null
  const { top, left, height } = targetRect.value
  const t = top - PADDING
  const h = height + PADDING * 2
  return { top: `${t}px`, left: 0, width: `${Math.max(0, left - PADDING)}px`, height: `${h}px` }
})
const rightRect  = computed(() => {
  if (!targetRect.value) return null
  const { top, left, width, height } = targetRect.value
  const l = left + width + PADDING
  const t = top - PADDING
  const h = height + PADDING * 2
  return { top: `${t}px`, left: `${l}px`, width: `calc(100vw - ${l}px)`, height: `${h}px` }
})

// ─── Helpers ───────────────────────────────────────────────────────────────────
function delay(ms: number) {
  return new Promise(resolve => setTimeout(resolve, ms))
}

function waitForElement(selector: string, timeout = 2000): Promise<Element | null> {
  return new Promise(resolve => {
    const el = document.querySelector(selector)
    if (el) return resolve(el)
    const start = Date.now()
    const interval = setInterval(() => {
      const found = document.querySelector(selector)
      if (found) { clearInterval(interval); resolve(found) }
      else if (Date.now() - start > timeout) { clearInterval(interval); resolve(null) }
    }, 100)
  })
}

// ─── Keyboard ─────────────────────────────────────────────────────────────────
function onKeydown(e: KeyboardEvent) {
  if (!isActive.value) return
  if (e.key === 'Escape')    endTour()
  if (e.key === 'ArrowRight') next()
  if (e.key === 'ArrowLeft')  prev()
}

// ─── Resize ───────────────────────────────────────────────────────────────────
let resizeTimer: ReturnType<typeof setTimeout>
function onResize() {
  clearTimeout(resizeTimer)
  resizeTimer = setTimeout(() => {
    if (!currentStep.value?.target || !targetRect.value) return
    const el = document.querySelector(currentStep.value.target)
    if (el) updateRect(el)
  }, 100)
}

// ─── Watchers ─────────────────────────────────────────────────────────────────
watch([isActive, currentIndex], async ([active]) => {
  if (!active) return
  await resolveStep()
})

watch(isActive, (v) => {
  if (v) {
    document.body.style.overflow = 'hidden'
    prevStep = null
  } else {
    // Pastikan dropdown tertutup jika tour ditutup di tengah jalan
    if (prevStep?.openEvent) {
      window.dispatchEvent(new Event('tour:close-tools'))
    }
    document.body.style.overflow = ''
    targetRect.value = null
    isReady.value = false
    prevStep = null
    setRequestedTab(null)
  }
})

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
  window.addEventListener('resize', onResize)
})
onUnmounted(() => {
  window.removeEventListener('keydown', onKeydown)
  window.removeEventListener('resize', onResize)
  document.body.style.overflow = ''
})

// Step label helper
const stepLabel = computed(() => `${currentIndex.value + 1} / ${totalSteps}`)

// Centered mode: either target is null OR position is 'center'
const isCentered = computed(() => !targetRect.value && isReady.value)
</script>

<template>
  <Teleport to="body">
    <Transition
      enter-active-class="transition-opacity duration-200"
      enter-from-class="opacity-0"
      enter-to-class="opacity-100"
      leave-active-class="transition-opacity duration-150"
      leave-from-class="opacity-100"
      leave-to-class="opacity-0"
    >
      <div v-if="isActive" class="fixed inset-0 z-[9999]">

        <!-- ── Spotlight Overlay (4 rects) or full dim for centered ──────────── -->
        <template v-if="targetRect">
          <div v-if="topRect"    class="fixed bg-black/60 pointer-events-auto" :style="topRect" @click="endTour" />
          <div v-if="bottomRect" class="fixed bg-black/60 pointer-events-auto" :style="bottomRect" @click="endTour" />
          <div v-if="leftRect"   class="fixed bg-black/60 pointer-events-auto" :style="leftRect" @click="endTour" />
          <div v-if="rightRect"  class="fixed bg-black/60 pointer-events-auto" :style="rightRect" @click="endTour" />
          <!-- Highlight ring around target -->
          <div
            class="fixed pointer-events-none rounded-xl ring-2 ring-brand-cyan ring-offset-0 transition-all duration-300"
            :style="{
              top:    `${targetRect.top    - PADDING}px`,
              left:   `${targetRect.left   - PADDING}px`,
              width:  `${targetRect.width  + PADDING * 2}px`,
              height: `${targetRect.height + PADDING * 2}px`,
            }"
          />
        </template>

        <!-- Full dim overlay for centered steps -->
        <div
          v-else-if="isReady"
          class="fixed inset-0 bg-black/65 pointer-events-auto"
          @click="endTour"
        />

        <!-- Loading dim while transitioning -->
        <div
          v-if="isTransition"
          class="fixed inset-0 bg-black/50 pointer-events-auto flex items-center justify-center"
        >
          <div class="w-6 h-6 rounded-full border-2 border-white/20 border-t-white animate-spin" />
        </div>

        <!-- ── Tooltip Card ──────────────────────────────────────────────────── -->
        <Transition
          enter-active-class="transition-all duration-250 ease-out"
          enter-from-class="opacity-0 scale-95 translate-y-1"
          enter-to-class="opacity-100 scale-100 translate-y-0"
          leave-active-class="transition-all duration-150 ease-in"
          leave-from-class="opacity-100 scale-100"
          leave-to-class="opacity-0 scale-95"
        >
          <!-- CENTERED modal -->
          <div
            v-if="isCentered"
            class="fixed inset-0 flex items-center justify-center pointer-events-none p-4"
          >
            <div
              class="relative w-full max-w-md bg-card border border-border rounded-2xl shadow-2xl pointer-events-auto"
              @click.stop
            >
              <!-- Progress bar -->
              <div class="h-1 bg-muted rounded-t-2xl overflow-hidden">
                <div
                  class="h-full bg-brand-blue transition-all duration-500"
                  :style="{ width: `${progress}%` }"
                />
              </div>

              <!-- Header -->
              <div class="flex items-center justify-between px-6 pt-5 pb-1">
                <span class="text-xs font-semibold text-muted-foreground/60 uppercase tracking-wider">
                  {{ stepLabel }}
                </span>
                <button
                  class="p-1.5 rounded-lg text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
                  title="Tutup walkthrough (Esc)"
                  @click="endTour"
                >
                  <X class="w-4 h-4" />
                </button>
              </div>

              <!-- Content -->
              <div class="px-6 py-4 space-y-3">
                <h3 class="text-base font-bold text-foreground">{{ currentStep?.title }}</h3>
                <p class="text-sm text-muted-foreground leading-relaxed whitespace-pre-line">
                  {{ currentStep?.body }}
                </p>
              </div>

              <!-- Footer nav -->
              <div class="flex items-center justify-between px-6 pb-5 pt-2 gap-3">
                <button
                  class="flex items-center gap-1.5 px-4 py-2 rounded-xl text-sm font-medium text-muted-foreground hover:bg-muted hover:text-foreground transition-colors disabled:opacity-30"
                  :disabled="isFirst"
                  @click="prev"
                >
                  <ChevronLeft class="w-4 h-4" />
                  Kembali
                </button>

                <!-- Step dots -->
                <div class="flex items-center gap-1">
                  <button
                    v-for="(_, i) in Array(totalSteps)"
                    :key="i"
                    class="rounded-full transition-all duration-200"
                    :class="i === currentIndex
                      ? 'w-4 h-2 bg-brand-blue'
                      : 'w-2 h-2 bg-muted hover:bg-muted-foreground/40'"
                    @click="() => { /* goTo(i) */ }"
                  />
                </div>

                <button
                  v-if="!isLast"
                  class="flex items-center gap-1.5 px-4 py-2 rounded-xl text-sm font-semibold bg-primary text-white hover:bg-brand-ink transition-colors"
                  @click="next"
                >
                  Lanjut
                  <ChevronRight class="w-4 h-4" />
                </button>
                <button
                  v-else
                  class="flex items-center gap-1.5 px-4 py-2 rounded-xl text-sm font-semibold bg-emerald-600 text-white hover:bg-emerald-700 transition-colors"
                  @click="endTour"
                >
                  Selesai
                  <ChevronRight class="w-4 h-4" />
                </button>
              </div>
            </div>
          </div>

          <!-- POSITIONED tooltip (anchored to element) -->
          <div
            v-else-if="isReady && targetRect"
            class="fixed w-[360px] bg-card border border-border rounded-2xl shadow-2xl pointer-events-auto transition-all duration-300"
            :style="{ top: `${tooltipPos.top}px`, left: `${tooltipPos.left}px` }"
            @click.stop
          >
            <!-- Progress bar -->
            <div class="h-1 bg-muted rounded-t-2xl overflow-hidden">
              <div
                class="h-full bg-brand-blue transition-all duration-500"
                :style="{ width: `${progress}%` }"
              />
            </div>

            <!-- Arrow indicator -->
            <div
              v-if="tooltipPos.arrowSide === 'left'"
              class="absolute -left-2 top-1/2 -translate-y-1/2 w-0 h-0 border-t-8 border-b-8 border-r-8 border-transparent border-r-border"
            />
            <div
              v-if="tooltipPos.arrowSide === 'right'"
              class="absolute -right-2 top-1/2 -translate-y-1/2 w-0 h-0 border-t-8 border-b-8 border-l-8 border-transparent border-l-border"
            />
            <div
              v-if="tooltipPos.arrowSide === 'top'"
              class="absolute -top-2 left-1/2 -translate-x-1/2 w-0 h-0 border-l-8 border-r-8 border-b-8 border-transparent border-b-border"
            />
            <div
              v-if="tooltipPos.arrowSide === 'bottom'"
              class="absolute -bottom-2 left-1/2 -translate-x-1/2 w-0 h-0 border-l-8 border-r-8 border-t-8 border-transparent border-t-border"
            />

            <!-- Header -->
            <div class="flex items-center justify-between px-5 pt-4 pb-1">
              <div class="flex items-center gap-2">
                <MapPin class="w-3.5 h-3.5 text-brand-blue shrink-0" />
                <span class="text-xs font-semibold text-muted-foreground/60 uppercase tracking-wider">
                  {{ stepLabel }}
                </span>
              </div>
              <button
                class="p-1.5 rounded-lg text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
                title="Tutup (Esc)"
                @click="endTour"
              >
                <X class="w-3.5 h-3.5" />
              </button>
            </div>

            <!-- Content -->
            <div class="px-5 py-3 space-y-2.5">
              <h3 class="text-sm font-bold text-foreground">{{ currentStep?.title }}</h3>
              <p class="text-xs text-muted-foreground leading-relaxed whitespace-pre-line max-h-48 overflow-y-auto">
                {{ currentStep?.body }}
              </p>
            </div>

            <!-- Footer -->
            <div class="flex items-center justify-between px-5 pb-4 pt-2 gap-2">
              <button
                class="flex items-center gap-1 px-3 py-2 rounded-xl text-xs font-medium text-muted-foreground hover:bg-muted hover:text-foreground transition-colors disabled:opacity-30"
                :disabled="isFirst"
                @click="prev"
              >
                <ChevronLeft class="w-3.5 h-3.5" />
                Kembali
              </button>

              <div class="flex items-center gap-1">
                <div
                  v-for="(_, i) in Array(totalSteps)"
                  :key="i"
                  class="rounded-full transition-all duration-200"
                  :class="i === currentIndex
                    ? 'w-4 h-1.5 bg-brand-blue'
                    : 'w-1.5 h-1.5 bg-muted'"
                />
              </div>

              <button
                v-if="!isLast"
                class="flex items-center gap-1 px-3 py-2 rounded-xl text-xs font-semibold bg-primary text-white hover:bg-brand-ink transition-colors"
                @click="next"
              >
                Lanjut
                <ChevronRight class="w-3.5 h-3.5" />
              </button>
              <button
                v-else
                class="flex items-center gap-1 px-3 py-2 rounded-xl text-xs font-semibold bg-emerald-600 text-white hover:bg-emerald-700 transition-colors"
                @click="endTour"
              >
                Selesai
                <ChevronRight class="w-3.5 h-3.5" />
              </button>
            </div>
          </div>
        </Transition>

      </div>
    </Transition>
  </Teleport>
</template>
