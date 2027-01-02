/**
 * The share page takes text only. The browser opens a file that is dropped on a page, and a
 * pasted one does nothing at all; the page answers both, so neither seems to be sent.
 * Nothing of the file is read but its name, to tell it from text.
 */

const decoded = (line: string) => {
  try {
    return decodeURIComponent(line);
  } catch {
    return line;
  }
};

/** Whether a paste is files. Office programs put a picture of the copied text beside the
 *  text, and that is text; a file manager puts the name or the path of the file there. */
export function pastedFiles(data: DataTransfer | null): boolean {
  const names = Array.from(data?.files ?? [], (file) => file.name);
  if (!data || !names.length) return false;
  const lines = data.getData("text/plain").split(/[\r\n]+/).filter((line) => line.trim());
  return lines.every((line) => names.some((name) => decoded(line).endsWith(name)));
}

/** While files are dragged only their presence is known, not what they are. */
const draggedFiles = (data: DataTransfer | null): boolean => Array.from(data?.types ?? []).includes("Files");

/** Keep files that are dropped or pasted anywhere on the page from the browser, and call
 *  `onFile` for them; one that is only dragged across is no reason to say anything. Returns
 *  how to stop. */
export function watchFiles(page: Window, onFile: () => void): () => void {
  const onDrag = (e: DragEvent) => {
    if (!draggedFiles(e.dataTransfer)) return;
    e.preventDefault(); // on dragover too: without it the browser takes the drop itself
    if (e.type === "drop") onFile();
  };
  const onPaste = (e: ClipboardEvent) => {
    if (!pastedFiles(e.clipboardData)) return;
    e.preventDefault();
    onFile();
  };
  page.addEventListener("dragover", onDrag);
  page.addEventListener("drop", onDrag);
  page.addEventListener("paste", onPaste);
  return () => {
    page.removeEventListener("dragover", onDrag);
    page.removeEventListener("drop", onDrag);
    page.removeEventListener("paste", onPaste);
  };
}
