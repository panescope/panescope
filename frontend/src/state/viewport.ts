// One shared IntersectionObserver for all cards (D25: only cards near the viewport
// keep an xterm and are subscribed).
type Cb = (visible: boolean) => void;

export class ViewportWatcher {
  private io: IntersectionObserver | null = null;
  private cbs = new Map<Element, Cb>();

  constructor(private rootMargin = "300px 0px") {}

  private ensure(): IntersectionObserver | null {
    if (this.io || typeof IntersectionObserver === "undefined") return this.io;
    this.io = new IntersectionObserver(
      (entries) => {
        for (const e of entries) this.cbs.get(e.target)?.(e.isIntersecting);
      },
      { rootMargin: this.rootMargin },
    );
    return this.io;
  }

  observe(el: Element, cb: Cb): () => void {
    const io = this.ensure();
    this.cbs.set(el, cb);
    if (io) io.observe(el);
    else cb(true); // no IO support: everything counts as visible
    return () => {
      this.cbs.delete(el);
      io?.unobserve(el);
    };
  }
}

/** Set of currently visible pane ids with a change listener. */
export class VisibleSet {
  private ids = new Set<string>();
  onChange: ((ids: Set<string>) => void) | null = null;

  set(id: string, visible: boolean): void {
    const had = this.ids.has(id);
    if (visible === had) return;
    if (visible) this.ids.add(id);
    else this.ids.delete(id);
    this.onChange?.(this.ids);
  }

  /** Remove ids that are no longer rendered at all. */
  retain(rendered: Set<string>): void {
    let changed = false;
    for (const id of this.ids)
      if (!rendered.has(id)) {
        this.ids.delete(id);
        changed = true;
      }
    if (changed) this.onChange?.(this.ids);
  }

  get current(): Set<string> {
    return this.ids;
  }
}
