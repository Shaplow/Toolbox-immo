"use client";

import { useEffect, useRef, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useAnchoredPosition, POPOVER_Z_INDEX } from "@/components/ui/useAnchoredPosition";

/**
 * Popover — panneau ancré à un déclencheur, au contenu libre (cases à cocher,
 * petit formulaire…). Là où `DropdownMenu` ne prend qu'une liste d'actions.
 *
 * Contrôlé (`open` + `onOpenChange`) : l'appelant sait quand il s'ouvre, pour
 * charger son contenu à ce moment-là. Clic hors du panneau et Échap ferment.
 * Portalé vers `document.body` (cf. `useAnchoredPosition`) : sinon coupé par le
 * premier ancêtre en overflow-hidden.
 */

interface PopoverProps {
  trigger: ReactNode;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  children: ReactNode;
  align?: "start" | "end";
  side?: "bottom" | "top";
  /** Nom accessible du panneau (role="dialog"). */
  label?: string;
  /** Largeur et extras du panneau. Défaut : w-72. */
  className?: string;
}

export function Popover({
  trigger,
  open,
  onOpenChange,
  children,
  align = "start",
  side = "bottom",
  label,
  className = "w-72",
}: PopoverProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const { position, ready } = useAnchoredPosition(open, containerRef, {
    maxHeight: 360,
    preferTop: side === "top",
    align,
    popoverRef: panelRef,
  });

  useEffect(() => {
    if (!open) return;
    function handleClickOutside(e: MouseEvent) {
      const target = e.target as Node;
      if (panelRef.current?.contains(target)) return;
      if (!containerRef.current?.contains(target)) onOpenChange(false);
    }
    function handleEscape(e: KeyboardEvent) {
      if (e.key === "Escape") onOpenChange(false);
    }
    document.addEventListener("mousedown", handleClickOutside);
    document.addEventListener("keydown", handleEscape);
    return () => {
      document.removeEventListener("mousedown", handleClickOutside);
      document.removeEventListener("keydown", handleEscape);
    };
  }, [open, onOpenChange]);

  return (
    <div ref={containerRef} className="relative inline-flex">
      <span onClick={() => onOpenChange(!open)}>{trigger}</span>
      {ready && position &&
        createPortal(
          <div
            ref={panelRef}
            role="dialog"
            aria-label={label}
            style={{
              position: "absolute",
              top: position.top,
              left: position.left,
              zIndex: POPOVER_Z_INDEX,
            }}
            className={`rounded-md bg-popover text-popover-foreground border border-border shadow-lg p-3 ${className}`}
          >
            {children}
          </div>,
          document.body,
        )}
    </div>
  );
}
