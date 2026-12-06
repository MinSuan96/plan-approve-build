// Minimal SSE client over fetch (POST + streaming body — EventSource can't
// POST, and our proxy is same-origin cookie-authed).
//
// Aegra run-stream frames look like:
//   event: updates
//   data: {"plan": {...}}
//
// On network failure the caller should fall back to a get_state poll —
// gates can pause for days, so disconnects are normal, not errors.

export interface SseEvent {
  event: string;
  data: unknown;
}

export async function* streamRun(
  threadId: string,
  body: Record<string, unknown>,
  signal?: AbortSignal,
): AsyncGenerator<SseEvent> {
  const res = await fetch(`/api/aegra/threads/${threadId}/runs/stream`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      assistant_id: "pipeline",
      stream_mode: ["updates"],
      // Aegra defaults to cancelling the run on client disconnect. Our runs
      // must survive disconnects (gates wait for days; tabs close) — with
      // "continue" the run keeps executing and the thread stays resumable.
      on_disconnect: "continue",
      ...body,
    }),
    signal,
  });

  if (!res.ok || !res.body) {
    throw new Error(`run stream failed: ${res.status} ${await res.text()}`);
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    let sep: number;
    while ((sep = buffer.indexOf("\n\n")) !== -1) {
      const frame = buffer.slice(0, sep);
      buffer = buffer.slice(sep + 2);

      let event = "message";
      const dataLines: string[] = [];
      for (const line of frame.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
      }
      if (dataLines.length > 0) {
        try {
          yield { event, data: JSON.parse(dataLines.join("\n")) };
        } catch {
          // non-JSON frame (heartbeat etc.) — skip
        }
      }
    }
  }
}