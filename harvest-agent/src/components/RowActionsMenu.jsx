import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { MoreHorizontal } from "lucide-react";

const MENU_WIDTH = 224;

/**
 * A single "⋯" button that opens a menu of row actions (My Workspace). The menu is
 * portalled to <body> with fixed positioning, so the table's scroll box never clips
 * it; it flips above the button near the viewport bottom and closes on an outside
 * click, Esc, scroll or resize.
 * @param {object} props
 * @param {string} props.label Accessible name for the button (e.g. "Actions for <job>").
 * @param {{key: string, label: string, icon: any, onClick?: () => void, href?: string,
 *   newTab?: boolean, danger?: boolean, divider?: boolean}[]} props.items
 */
export default function RowActionsMenu({ label, items }) {
  const [pos, setPos] = useState(null); // { left, top } | null (closed)
  const btnRef = useRef(null);
  const menuRef = useRef(null);
  const open = !!pos;

  const close = useCallback((refocus = false) => {
    setPos(null);
    if (refocus) btnRef.current?.focus();
  }, []);

  const toggle = () => {
    if (open) { close(); return; }
    const r = btnRef.current.getBoundingClientRect();
    const left = Math.max(8, Math.min(r.left, window.innerWidth - MENU_WIDTH - 8));
    setPos({ left, top: r.bottom + 6, anchorTop: r.top });
  };

  // Flip above the button when the menu would run past the viewport bottom.
  useLayoutEffect(() => {
    if (!pos || !menuRef.current || pos.flipped) return;
    const h = menuRef.current.offsetHeight;
    if (pos.top + h > window.innerHeight - 8 && pos.anchorTop - h - 6 > 8) {
      setPos({ ...pos, top: pos.anchorTop - h - 6, flipped: true });
    }
  }, [pos]);

  useEffect(() => {
    if (!open) return undefined;
    menuRef.current?.querySelector("[role=menuitem]")?.focus();
    const onDown = (e) => {
      if (menuRef.current?.contains(e.target) || btnRef.current?.contains(e.target)) return;
      close();
    };
    const onKey = (e) => {
      if (e.key === "Escape") { e.preventDefault(); close(true); return; }
      if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
      const els = [...(menuRef.current?.querySelectorAll("[role=menuitem]") || [])];
      if (!els.length) return;
      e.preventDefault();
      const i = els.indexOf(document.activeElement);
      const next = e.key === "ArrowDown" ? (i + 1) % els.length : (i - 1 + els.length) % els.length;
      els[next].focus();
    };
    const onMove = () => close();
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    window.addEventListener("scroll", onMove, true);
    window.addEventListener("resize", onMove);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
      window.removeEventListener("scroll", onMove, true);
      window.removeEventListener("resize", onMove);
    };
  }, [open, close]);

  const visible = items.filter(Boolean);
  if (!visible.length) return null;

  return (
    <>
      <button ref={btnRef} type="button" className={"ha-rowmenu-btn" + (open ? " is-open" : "")}
        aria-label={label} title="Row actions" aria-haspopup="menu" aria-expanded={open} onClick={toggle}>
        <MoreHorizontal size={16} />
      </button>
      {open && createPortal(
        <div ref={menuRef} role="menu" aria-label={label} className="ha-rowmenu"
          style={{ left: pos.left, top: pos.top, width: MENU_WIDTH }}>
          {visible.map((it) => {
            const Icon = it.icon;
            const cls = "ha-rowmenu-item" + (it.danger ? " is-danger" : "");
            const body = (<>{Icon && <Icon size={15} aria-hidden="true" />}<span>{it.label}</span></>);
            return (
              <div key={it.key}>
                {it.divider && <div className="ha-rowmenu-sep" role="separator" />}
                {it.href ? (
                  <a role="menuitem" className={cls} href={it.href}
                    {...(it.newTab ? { target: "_blank", rel: "noopener noreferrer" } : null)}
                    onClick={() => close()}>{body}</a>
                ) : (
                  <button type="button" role="menuitem" className={cls}
                    onClick={() => { close(); it.onClick?.(); }}>{body}</button>
                )}
              </div>
            );
          })}
        </div>,
        document.body,
      )}
    </>
  );
}
