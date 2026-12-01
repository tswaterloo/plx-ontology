"use client";

import { Component, type ErrorInfo, type ReactNode } from "react";

interface SafeBoundaryProps {
  label: string;
  children: ReactNode;
  resetKey?: string | number | null;
  className?: string;
}

interface SafeBoundaryState {
  failed: boolean;
}

/**
 * Isolates rendering errors to a single tile, card, panel, or drawer body so one malformed
 * payload never white-screens the rest of the page. Returns `children` directly when healthy
 * (no extra wrapper DOM node to disturb CSS Grid or flex layouts).
 */
export class SafeBoundary extends Component<SafeBoundaryProps, SafeBoundaryState> {
  state: SafeBoundaryState = { failed: false };

  static getDerivedStateFromError(): SafeBoundaryState {
    return { failed: true };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    if (typeof console !== "undefined" && typeof console.error === "function") {
      console.error(`[SafeBoundary:${this.props.label}]`, error, info.componentStack);
    }
  }

  componentDidUpdate(prevProps: SafeBoundaryProps) {
    if (this.state.failed && prevProps.resetKey !== this.props.resetKey) {
      this.setState({ failed: false });
    }
  }

  private retry = () => {
    this.setState({ failed: false });
  };

  render() {
    if (this.state.failed) {
      return (
        <div
          role="alert"
          data-testid="safe-boundary-fallback"
          className={
            this.props.className ??
            "flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border bg-surface/70 px-3.5 py-2.5 text-[13px] text-muted"
          }
        >
          <span>{this.props.label} couldn&apos;t be displayed right now.</span>
          <button
            type="button"
            onClick={this.retry}
            className="inline-flex h-7 items-center rounded-md border border-border bg-bg px-2.5 text-[12px] font-medium text-fg hover:border-border-strong hover:bg-hover cursor-pointer"
          >
            Try again
          </button>
        </div>
      );
    }
    return this.props.children;
  }
}
