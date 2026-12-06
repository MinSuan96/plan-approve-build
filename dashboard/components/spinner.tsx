import "./spinner.css";

/**
 * Indeterminate loading spinner — a native <progress> element styled as a
 * ring (semantic foundation: assistive tech announces it as busy state).
 */
export function Spinner({
  label = "Loading",
  size,
  className,
}: {
  label?: string;
  /** CSS size, e.g. "1rem" or "2.5rem". Defaults to 1.25rem. */
  size?: string;
  className?: string;
}) {
  return (
    <progress
      aria-label={label}
      className={`loading-spinner${className ? ` ${className}` : ""}`}
      style={size ? ({ "--size": size } as React.CSSProperties) : undefined}
    />
  );
}