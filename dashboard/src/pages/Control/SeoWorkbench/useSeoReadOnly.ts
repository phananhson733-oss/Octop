import { useCurrentUser } from "../../../hooks/useCurrentUser";

/** The account's role lets it view the SEO workbench but not buy data or edit it. */
export function useSeoReadOnly(): boolean {
  return useCurrentUser()?.seo_read_only === true;
}
