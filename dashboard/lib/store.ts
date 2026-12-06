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