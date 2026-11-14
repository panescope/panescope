// The one System route the shell needs (alarms badge on every view, D33). Kept
// apart from api/system.ts so the shell chunk does not carry the whole client.
import { getJson } from "./client";
import type { Alarms } from "./system";

export const fetchAlarms = () => getJson<Alarms>("/api/system/alarms");
