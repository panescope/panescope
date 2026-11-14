import { useEffect, useState } from "react";
import { BadgeCheck, LogOut, UserRound } from "lucide-react";
import { canLogout, fetchWhoAmI, identityName, logout, methodText, type WhoAmI } from "../api/whoami";
import { Menu, MenuItem, MenuSep } from "./Menu";

/** Header entry: who is signed in and how (whoami), and Sign out for a built-in Google session. */
export function IdentityMenu({ enabled }: { enabled: boolean }) {
  const [who, setWho] = useState<WhoAmI | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!enabled || who) return;
    let alive = true;
    fetchWhoAmI().then((w) => alive && setWho(w), () => undefined);
    return () => {
      alive = false;
    };
  }, [enabled, who]);
  if (!who) return null;
  const Icon = who.via === "cert" ? BadgeCheck : UserRound;
  return (
    <Menu label={`Signed in as ${identityName(who)}`} button={<Icon size={18} />}>
      {(close) => (
        <>
          <div className="px-3 py-2">
            <div className="max-w-[16rem] truncate font-medium" title={who.email}>
              {identityName(who)}
            </div>
            <div className="text-xs text-slate-500">{methodText(who)}</div>
          </div>
          {canLogout(who) && (
            <>
              <MenuSep />
              <MenuItem
                icon={<LogOut size={14} />}
                onClick={() => {
                  void logout().then((ok) => (ok ? close() : setFailed(true)));
                }}
              >
                {failed ? "Sign out failed, retry" : "Sign out"}
              </MenuItem>
            </>
          )}
        </>
      )}
    </Menu>
  );
}
