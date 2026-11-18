import { useEffect, useRef, type ReactNode } from "react";
import { X } from "lucide-react";

/** Native modal keeps focus in the editor and makes the unchanged list inert. */
export default function AccessDialog({ title, busy, close, children }: {
  title: string; busy: boolean; close: () => void; children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = ref.current!;
    const previous = document.activeElement;
    const overflow = document.body.style.overflow;
    dialog.showModal();
    document.body.style.overflow = "hidden";
    return () => {
      dialog.close();
      document.body.style.overflow = overflow;
      if (previous instanceof HTMLElement && previous.isConnected) previous.focus();
    };
  }, []);
  return <dialog ref={ref} className="access-dialog" aria-labelledby="access-dialog-title"
    onCancel={e => { e.preventDefault(); if (!busy) close(); }}>
    <div className="dialog-heading"><h2 id="access-dialog-title">{title}</h2>
      <button type="button" className="icon-button" disabled={busy} aria-label="关闭弹窗" onClick={close}><X size={18} /></button>
    </div>
    {children}
  </dialog>;
}
