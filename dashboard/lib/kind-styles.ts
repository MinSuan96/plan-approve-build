// Kind badge styling shared by the pipeline topology (and anything else that
// renders stage kinds).

export const KIND_STYLES: Record<string, string> = {
  plan: "bg-accent/15 text-accent",
  implement: "bg-accent/15 text-accent",
  verify: "bg-success/15 text-success",
  review: "bg-accent/15 text-accent",
  test: "bg-accent/15 text-accent",
  pr: "bg-accent/15 text-accent",
  deploy: "bg-success/15 text-success",
  gate: "bg-warning/15 text-warning",
  escalated: "bg-danger/15 text-danger",
};
