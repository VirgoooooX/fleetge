<template>
  <el-form
    class="settings-form params-settings-form auto-prune-settings"
    label-position="top"
    :model="form"
    v-loading="loading"
    @submit.prevent="save"
  >
    <div class="form-cluster">
      <div class="cluster-title">{{ t("autoPrune.title") }}</div>
      <div class="settings-field-list">
        <div class="settings-field-row auto-prune-switch-row">
          <div>
            <div class="settings-field-label">{{ t("autoPrune.enabled") }}</div>
            <div class="settings-field-help">{{ t("autoPrune.enabledHelp") }}</div>
          </div>
          <el-switch v-model="form.enabled" :disabled="saving" />
        </div>

        <el-form-item class="settings-field-row">
          <template #label>
            <span class="settings-field-label">{{ t("autoPrune.intervalDays") }}</span>
            <span class="settings-field-help">{{ t("autoPrune.intervalDaysHelp") }}</span>
          </template>
          <div class="input-with-unit">
            <el-input-number v-model="form.interval_days" :min="0" :max="365" :step="1" :disabled="!form.enabled" />
            <span class="unit-text">{{ t("autoPrune.unitDays") }}</span>
          </div>
        </el-form-item>

        <el-form-item class="settings-field-row">
          <template #label>
            <span class="settings-field-label">{{ t("autoPrune.diskThreshold") }}</span>
            <span class="settings-field-help">{{ t("autoPrune.diskThresholdHelp") }}</span>
          </template>
          <div class="input-with-unit">
            <el-input-number
              v-model="form.disk_threshold_percent"
              :min="0"
              :max="99"
              :step="5"
              :disabled="!form.enabled"
            />
            <span class="unit-text">%</span>
          </div>
        </el-form-item>

        <el-form-item class="settings-field-row">
          <template #label>
            <span class="settings-field-label">{{ t("autoPrune.cooldownHours") }}</span>
            <span class="settings-field-help">{{ t("autoPrune.cooldownHoursHelp") }}</span>
          </template>
          <div class="input-with-unit">
            <el-input-number v-model="form.cooldown_hours" :min="1" :max="168" :step="1" :disabled="!form.enabled" />
            <span class="unit-text">{{ t("settings.params.unit.hours") }}</span>
          </div>
        </el-form-item>
      </div>

      <div v-if="states.length > 0" class="auto-prune-states">
        <div class="auto-prune-states-title">{{ t("autoPrune.recentRuns") }}</div>
        <div v-for="item in states" :key="item.host_id" class="auto-prune-state-row">
          <span class="auto-prune-host">{{ item.host_id }}</span>
          <span :class="['auto-prune-badge', item.last_status === 'success' ? 'is-ok' : 'is-err']">
            {{ item.last_status === "success" ? t("autoPrune.statusSuccess") : t("autoPrune.statusError") }}
          </span>
          <span class="auto-prune-detail" :title="item.last_detail">{{ item.last_detail }}</span>
          <span class="auto-prune-time">{{ formatTime(item.last_pruned_at) }}</span>
        </div>
      </div>

      <div class="auto-prune-save">
        <el-button type="primary" class="ui-button ui-button--primary" :loading="saving" native-type="submit">
          {{ t("settings.params.save") }}
        </el-button>
      </div>
    </div>
  </el-form>
</template>

<script setup lang="ts">
import { onMounted, onUnmounted, reactive, ref } from "vue";
import { useI18n } from "vue-i18n";
import { ElMessage } from "element-plus";
import { apiErrorMessage } from "@/api/errors";
import { autoPruneApi, type AutoPruneSettings, type HostAutoPruneState } from "@/api/autoPrune";
import { parseApiTimestamp } from "@/utils/dateTime";

const { t } = useI18n();
const loading = ref(true);
const saving = ref(false);
const states = ref<HostAutoPruneState[]>([]);
const form = reactive({
  enabled: false,
  interval_days: 7,
  disk_threshold_percent: 85,
  cooldown_hours: 24,
});

function apply(data: AutoPruneSettings) {
  form.enabled = data.enabled;
  form.interval_days = data.interval_days;
  form.disk_threshold_percent = data.disk_threshold_percent;
  form.cooldown_hours = data.cooldown_hours;
  states.value = data.states || [];
}

function formatTime(value: string | null): string {
  if (!value) return "-";
  const ts = parseApiTimestamp(value);
  return Number.isNaN(ts) ? value : new Date(ts).toLocaleString();
}

const loadController = new AbortController();
onUnmounted(() => loadController.abort());

onMounted(async () => {
  const { signal } = loadController;
  try {
    apply(await autoPruneApi.getSettings(signal));
  } catch (error) {
    if (!signal.aborted) ElMessage.error(apiErrorMessage(error, t("autoPrune.loadError")));
  } finally {
    loading.value = false;
  }
});

async function save() {
  if (saving.value || loading.value) return;
  if (form.disk_threshold_percent > 0 && form.disk_threshold_percent < 50) {
    ElMessage.warning(t("autoPrune.thresholdRangeHint"));
    return;
  }
  saving.value = true;
  try {
    apply(
      await autoPruneApi.saveSettings({
        enabled: form.enabled,
        interval_days: form.interval_days,
        disk_threshold_percent: form.disk_threshold_percent,
        cooldown_hours: form.cooldown_hours,
      }),
    );
    ElMessage.success(t("autoPrune.saved"));
  } catch (error) {
    ElMessage.error(apiErrorMessage(error, t("autoPrune.saveError")));
  } finally {
    saving.value = false;
  }
}
</script>

<style scoped src="./settings/settings-section.css"></style>
<style scoped>
.auto-prune-settings {
  margin-top: 12px;
}
.auto-prune-switch-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}
.auto-prune-save {
  display: flex;
  justify-content: flex-end;
  padding: 0 18px 16px;
}
.auto-prune-states {
  margin: 0 18px 14px;
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px solid var(--border-subtle);
  background: var(--surface-subtle, rgba(15, 23, 42, 0.02));
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.auto-prune-states-title {
  font-size: var(--text-xs, 12px);
  font-weight: 650;
  color: var(--text-secondary);
}
.auto-prune-state-row {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: var(--text-xs, 12px);
  color: var(--text-secondary);
  flex-wrap: wrap;
}
.auto-prune-host {
  font-family: var(--font-mono);
  font-weight: 650;
  color: var(--text-primary);
}
.auto-prune-badge {
  padding: 0 6px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
}
.auto-prune-badge.is-ok {
  background: color-mix(in srgb, var(--accent-emerald, #059669) 12%, transparent);
  color: var(--accent-emerald, #059669);
}
.auto-prune-badge.is-err {
  background: color-mix(in srgb, var(--accent-rose, #e11d48) 12%, transparent);
  color: var(--accent-rose, #e11d48);
}
.auto-prune-detail {
  flex: 1;
  min-width: 160px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.auto-prune-time {
  font-family: var(--font-mono);
  color: var(--text-muted);
  white-space: nowrap;
}
</style>
