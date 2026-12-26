// Words of an agent or of another machine inside a sentence of this page. They must not change how the rest of
// the sentence reads: <bdi> keeps their direction to themselves, and the invisible characters that set a
// direction are left out, as one of them (U+2069) would end that isolation early.
const DIRECTION = /[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]/g;

export function Said({ children }: { children: string }) {
  return <bdi>{children.replace(DIRECTION, "")}</bdi>;
}
