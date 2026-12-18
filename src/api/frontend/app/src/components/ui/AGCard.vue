<template>
  <div :class="['a-card', padded && 'a-card--padded']">
    <slot />
  </div>
</template>

<script setup>
defineProps({ padded: { type: Boolean, default: true } })
</script>

<style scoped>
.a-card {
  background: var(--glass-bg);
  border: 1px solid var(--c-border);
  border-radius: var(--r-card);
  box-shadow: var(--shadow-1);
  color: var(--c-text);
}
.a-card--padded {
  padding: var(--s-4);
}
</style>
