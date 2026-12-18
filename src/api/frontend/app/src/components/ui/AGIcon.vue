<template>
  <span class="ui-icon" :class="'ui-icon--' + iconName(name, fallback)" :role="label ? 'img' : undefined" :aria-label="label || undefined" :aria-hidden="label ? undefined : 'true'" />
</template>

<script setup>
import { iconName } from '../../lib/uiIcons.js'

defineProps({
  name: { type: String, default: '' },
  fallback: { type: String, default: 'box' },
  label: { type: String, default: '' },
})
</script>
