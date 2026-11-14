import { Component, type ReactNode } from "react";

type Props = { children: ReactNode; label: string; resetKey?: unknown };
type State = { error: Error | null };

/** Catches render errors in one view so a bug shows a message and a way out
 * instead of unmounting the whole page (a blank screen). The shell (header,
 * tabs, alarms) stays usable; switching views resets it via ``resetKey``. */
export class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error): void {
    console.error(`[panescope] ${this.props.label} view crashed:`, error);
  }

  componentDidUpdate(prev: Props): void {
    if (this.state.error && prev.resetKey !== this.props.resetKey) this.setState({ error: null });
  }

  render(): ReactNode {
    const { error } = this.state;
    if (!error) return this.props.children;
    return (
      <div className="mx-auto max-w-xl px-4 py-16 text-center">
        <p className="text-sm font-semibold">The {this.props.label} view hit an error.</p>
        <p className="mt-1 break-words font-mono text-xs text-slate-500">{error.message}</p>
        <div className="mt-4 flex justify-center gap-2">
          <button
            type="button"
            className="rounded-md border border-slate-300 px-3 py-1.5 text-sm hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
            onClick={() => this.setState({ error: null })}
          >
            Try again
          </button>
          <button
            type="button"
            className="rounded-md bg-sky-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-sky-700"
            onClick={() => window.location.reload()}
          >
            Reload page
          </button>
        </div>
      </div>
    );
  }
}
