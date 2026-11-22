// saxen ships no types; only what the sheet reader uses.
declare module "saxen" {
  type Attrs = () => Record<string, string>;
  type Decode = (s: string) => string;
  export class Parser {
    constructor(options?: { proxy?: boolean });
    on(name: "openTag", cb: (name: string, attrs: Attrs, decode: Decode, selfClosing: boolean) => void): this;
    on(name: "closeTag", cb: (name: string, decode: Decode, selfClosing: boolean) => void): this;
    on(name: "text", cb: (text: string, decode: Decode) => void): this;
    on(name: "cdata", cb: (text: string) => void): this;
    on(name: "error" | "warn", cb: (err: Error) => void): this;
    parse(xml: string): Error | undefined;
    stop(): void;
  }
}
