import { computed, onBeforeUnmount, ref, watch } from "vue";

// The typewriter is a rendering effect, not a protocol claim: the
// event stream is the real increment; the final text arrives whole in
// the result frame. Revealing the source text keeps the effect honest
// — what animates is exactly what arrived, then the finished render
// swaps in markdown.
export function charsPerTick(length: number): number {
  // Long answers must not type for a minute: any length completes in
  // roughly three seconds (≈180 ticks at 60fps).
  return Math.max(2, Math.ceil(length / 180));
}

export function useTypewriter(full: string, active: boolean) {
  const shown = ref(active ? 0 : full.length);
  const done = computed(() => shown.value >= full.length);
  let raf = 0;
  let last = 0;
  let acc = 0;

  function step(now: number): void {
    if (!last) last = now;
    acc += ((now - last) / 16.7) * charsPerTick(full.length);
    last = now;
    if (acc >= 1) {
      const advance = Math.floor(acc);
      acc -= advance;
      shown.value = Math.min(full.length, shown.value + advance);
    }
    if (shown.value < full.length) raf = requestAnimationFrame(step);
  }

  watch(
    () => active,
    (on) => {
      cancelAnimationFrame(raf);
      last = 0;
      acc = 0;
      if (on && full.length > 0) {
        shown.value = 0;
        raf = requestAnimationFrame(step);
      } else {
        shown.value = full.length;
      }
    },
    { immediate: true },
  );

  function skip(): void {
    cancelAnimationFrame(raf);
    shown.value = full.length;
  }

  onBeforeUnmount(() => cancelAnimationFrame(raf));

  return { text: computed(() => full.slice(0, shown.value)), done, skip };
}
