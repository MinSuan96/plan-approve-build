import { NextRequest, NextResponse } from "next/server";

// "List my repos" for the new-issue repo picker: GitHub's own endpoint
// (GET /user/repos?affiliation=owner) — every repo the token's account owns,
// private included. The picker joins this with the workspace's local OpenCode
// projects to mark which repos are already cloned.
//
// The token stays server-side (this route) and is never echoed back.

export interface GithubRepo {
  name: string;
  private: boolean;
  default_branch: string;
}

export async function POST(req: NextRequest) {
  let body: { token?: unknown };
  try {
    body = await req.json();
  } catch {
    return NextResponse.json({ error: "invalid body" }, { status: 400 });
  }
  const token = typeof body.token === "string" ? body.token.trim() : "";
  if (!token) {
    return NextResponse.json(
      { error: "token is required" },
      { status: 400 },
    );
  }

  const repos: GithubRepo[] = [];
  try {
    for (let page = 1; page <= 10; page += 1) {
      const res = await fetch(
        `https://api.github.com/user/repos?affiliation=owner&per_page=100&page=${page}`,
        {
          headers: {
            authorization: `Bearer ${token}`,
            accept: "application/vnd.github+json",
          },
          cache: "no-store",
          signal: AbortSignal.timeout(10000),
        },
      );
      if (res.status === 401) {
        return NextResponse.json(
          { error: "rejected (401) — bad or expired token" },
          { status: 502 },
        );
      }
      if (!res.ok) {
        return NextResponse.json(
          { error: `GitHub answered ${res.status}` },
          { status: 502 },
        );
      }
      const pageItems = (await res.json()) as unknown;
      if (!Array.isArray(pageItems) || pageItems.length === 0) break;
      for (const item of pageItems) {
        if (typeof item !== "object" || item === null) continue;
        const r = item as Record<string, unknown>;
        if (typeof r.name !== "string") continue;
        repos.push({
          name: r.name,
          private: r.private === true,
          default_branch:
            typeof r.default_branch === "string" ? r.default_branch : "main",
        });
      }
      if (pageItems.length < 100) break;
    }
    return NextResponse.json({ repos });
  } catch (err) {
    return NextResponse.json(
      { error: `unreachable: ${err instanceof Error ? err.message : String(err)}` },
      { status: 502 },
    );
  }
}
