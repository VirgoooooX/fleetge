import { apiClient } from "./client";

export interface HostAutoPruneState {
  host_id: string;
  last_pruned_at: string | null;
  last_trigger: string;
  last_status: string;
  last_detail: string;
}

export interface AutoPruneSettings {
  enabled: boolean;
  interval_days: number;
  disk_threshold_percent: number;
  cooldown_hours: number;
  states: HostAutoPruneState[];
}

export type AutoPruneSettingsUpdate = Omit<AutoPruneSettings, "states">;

const autoPrunePath = "/api/admin/auto-prune";

export const autoPruneApi = {
  async getSettings(signal?: AbortSignal): Promise<AutoPruneSettings> {
    const { data } = await apiClient.get<AutoPruneSettings>(autoPrunePath, { signal });
    return data;
  },
  async saveSettings(payload: AutoPruneSettingsUpdate): Promise<AutoPruneSettings> {
    const { data } = await apiClient.put<AutoPruneSettings>(autoPrunePath, payload);
    return data;
  },
};
