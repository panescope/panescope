// CodeMirror languages, loaded per file type on first use (D62): each lands in
// its own chunk, never in the editor core.
import { StreamLanguage } from "@codemirror/language";
import type { Extension } from "@codemirror/state";
import type { Lang } from "./filesModel";

export async function loadLanguage(lang: Lang): Promise<Extension> {
  switch (lang) {
    case "python":
      return (await import("@codemirror/lang-python")).python();
    case "javascript":
    case "jsx":
    case "typescript":
    case "tsx": {
      const { javascript } = await import("@codemirror/lang-javascript");
      return javascript({ jsx: lang === "jsx" || lang === "tsx", typescript: lang === "typescript" || lang === "tsx" });
    }
    case "json":
      return (await import("@codemirror/lang-json")).json();
    case "markdown":
      return (await import("@codemirror/lang-markdown")).markdown();
    case "css":
      return (await import("@codemirror/lang-css")).css();
    case "html":
      return (await import("@codemirror/lang-html")).html();
    case "yaml":
      return (await import("@codemirror/lang-yaml")).yaml();
    case "shell":
      return StreamLanguage.define((await import("@codemirror/legacy-modes/mode/shell")).shell);
    case "toml":
      return StreamLanguage.define((await import("@codemirror/legacy-modes/mode/toml")).toml);
  }
}
