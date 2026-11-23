// The sheet worker: the Excel reader and the table engine, off the page's thread (book.ts). Each
// answer goes back as UTF-8 JSON in a transferred buffer, so the page can check its size before
// reading it (guard.ts serve); an error as a short text.
import { encodeAnswer, serve } from "./guard";
import { sheetHandler } from "./book";

serve(sheetHandler(), encodeAnswer);
