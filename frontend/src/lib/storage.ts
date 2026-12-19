/** localStorage wrappers that never throw (private mode, blocked storage, quota). Keys are kept per
 * machine (api/address.ts scopedKey): the instance that served the page keeps each key as it is, a
 * machine shown through its hub gets its own. Only the shared* pair reads and writes across machines. */
import { scopedKey } from "../api/address";

export function sharedGet(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function sharedSet(key: string, value: string): boolean {
  try {
    window.localStorage.setItem(key, value);
    return true;
  } catch {
    return false;
  }
}

export const storageGet = (key: string): string | null => sharedGet(scopedKey(key));
export const storageSet = (key: string, value: string): boolean => sharedSet(scopedKey(key), value);
