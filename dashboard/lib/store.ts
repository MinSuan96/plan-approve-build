// Aegra store helpers (via the same-origin proxy).
//
// Note: Aegra scopes store items under the requesting user's namespace
// (users/<id>/…) automatically — we write plain ("pipeline", …) namespaces and
// the server handles isolation. Search requires namespace_prefix.

export interface StoreItem {
  key: string;
  value: unknown;
  namespace: string[];
}

export async function storeSearch(namespace: string[], limit = 100): Promise<StoreItem[]> {
  const res = await fetch("/api/aegra/store/items/search", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ namespace_prefix: namespace, limit }),
  });
  if (!res.ok) throw new Error(`store search failed: ${res.status}`);
  const data = await res.json();
  return (data.items ?? []) as StoreItem[];
}

// Targeted single-item GET (Aegra: namespace is a dot-separated string, or
// repeated params — the dot form keeps this a one-liner). 404 means "no item
// here" and resolves to null; anything else non-OK throws. Use this instead
// of a broad namespace search when the namespace+key are known: searches are
// CAPPED, and an unbounded sibling namespace (pipeline/outputs accumulates
// per-run items) can push the wanted item outside the returned page.
export async function storeGet(namespace: string[], key: string): Promise<unknown | null> {
  const params = new URLSearchParams({ namespace: namespace.join("."), key });
  const res = await fetch(`/api/aegra/store/items?${params.toString()}`, { cache: "no-store" });
  if (res.status === 404) return null;
  if (!res.ok) throw new Error(`store get failed: ${res.status}`);
  const data = (await res.json()) as { value?: unknown };
  return data.value ?? null;
}

export async function storePut(namespace: string[], key: string, value: unknown): Promise<void> {
  const res = await fetch("/api/aegra/store/items", {
    method: "PUT",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ namespace, key, value }),
  });
  if (!res.ok) throw new Error(`store put failed: ${res.status} ${(await res.text()).slice(0, 200)}`);
}

export async function storeDelete(namespace: string[], key: string): Promise<void> {
  const res = await fetch("/api/aegra/store/items", {
    method: "DELETE",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ namespace, key }),
  });
  if (!res.ok)
    throw new Error(`store delete failed: ${res.status} ${(await res.text()).slice(0, 200)}`);
}