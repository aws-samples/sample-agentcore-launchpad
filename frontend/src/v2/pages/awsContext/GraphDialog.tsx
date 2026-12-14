import { X } from "lucide-react";
import { useEffect, useRef, type ReactNode } from "react";
import { useTranslation } from "react-i18next";

export function GraphDialog({ title, close, children }: {
  title: string; close: () => void; children: ReactNode;
}) {
  const { t } = useTranslation();
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  return (
    <dialog ref={ref} className="ac-dialog" aria-label={title} onCancel={close}>
      <header>
        <strong>{title}</strong>
        <button className="v2-btn sm" onClick={close} aria-label={t("v2.common.close")}><X size={18} /></button>
      </header>
      {children}
    </dialog>
  );
}
