// Shared by the projects list and the project page: override PUT (D57),
// "New tmux session here" dialog (D61), toasts.
import { useCallback, useState } from "react";
import { errorText } from "../../api/client";
import { projectsApi, type OverrideKind, type ProjectEntry } from "../../api/projects";
import { qget, useSearch } from "../../router";
import { NewSessionHere, Toasts, useSessionsLink, useToasts } from "../files/ui";
import { rootParam } from "../../lib/roots";
import { projectHref } from "./projectsModel";

export function useEntryActions(after: (fresh: Awaited<ReturnType<typeof projectsApi.override>>) => void) {
  const { toasts, push, drop } = useToasts();
  const [sessionFor, setSessionFor] = useState<{ rel: string; root: string } | null>(null);
  const sessionsLink = useSessionsLink();
  const search = useSearch();
  const onOverride = useCallback(
    async (e: ProjectEntry, kind: OverrideKind | "auto") => {
      try {
        const fresh = await projectsApi.override(e.path, kind, rootParam(e.root));
        after(fresh);
        if (kind === "hidden") push(`${e.path} is hidden`, "info", qget(search, "hidden") ? undefined : { label: "Show hidden", href: projectHref(search, null, true) });
        else push(kind === "auto" ? `${e.path}: back to automatic` : `${e.path}: shown as ${kind}`, "info");
      } catch (err) {
        push(`${e.path}: ${errorText(err)}`);
      }
    },
    [after, push, search],
  );
  const dialogs = (
    <>
      {sessionFor !== null && (
        <NewSessionHere rel={sessionFor.rel} root={sessionFor.root} onClose={() => setSessionFor(null)} onCreated={(name, made) => push(`Session ${name} started`, "info", sessionsLink(made))} />
      )}
      <Toasts toasts={toasts} drop={drop} />
    </>
  );
  const onNewSession = useCallback((rel: string, root: string) => setSessionFor({ rel, root }), []);
  return { onOverride, onNewSession, dialogs, push };
}

