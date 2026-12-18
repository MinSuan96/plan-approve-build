import { redirect } from "next/navigation";

/** Compatibility redirect: queue management now lives on the consolidated
 * Issues page. Keep the old URL working for bookmarks and external links. */
export default function QueueRedirectPage() {
  redirect("/issues#waiting");
}
