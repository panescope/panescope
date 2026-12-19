// The System routes the shell needs (alarms badge on every view, D33, and the mutes of its list).
// Kept apart from api/system.ts so the shell chunk does not carry the whole client.
import { getJson, postJson } from "./client";
import type { AlarmMute, Alarms } from "./system";
import { addr } from "./address";

export const fetchAlarms = () => getJson<Alarms>(addr("/api/system/alarms"));

/** Mute for the whole instance; duration null = until unmuted. */
export const muteAlarm = (name: string, chart: string, duration: "1h" | "8h" | "1d" | null) =>
  postJson<{ mutes: AlarmMute[] }>(addr("/api/system/alarms/mute"), duration ? { name, chart, duration } : { name, chart });

export const unmuteAlarm = (name: string, chart: string) => postJson<{ mutes: AlarmMute[] }>(addr("/api/system/alarms/unmute"), { name, chart });
