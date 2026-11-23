// The Word worker: the whole .docx is read here, off the page's thread (read.ts); the bounded
// document goes back as UTF-8 JSON in a transferred buffer, so the page checks its size before
// reading it (sheet/guard.ts).
import { serve } from "../sheet/guard";
import { readDocx } from "./read";

serve<ArrayBuffer>(readDocx);
