export async function apiFetch<T>(url: string, options?: RequestInit): Promise<T> {
  const resp = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...(options?.headers || {}) },
    ...options,
  });
  if (!resp.ok) {
    const text = await resp.text();
    let msg = text;
    try {
      const parsed = JSON.parse(text) as { detail?: string; message?: string };
      msg = parsed.detail || parsed.message || text;
    } catch {
      // keep raw text
    }
    throw new Error(msg || `请求失败 (${resp.status})`);
  }
  return resp.json() as Promise<T>;
}
