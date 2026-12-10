import { describe, expect, it } from "vitest";
import {
  SIDEBAR_GROUPED_NAV_KEYS,
  SIDEBAR_NAV_KEYS,
  buildNavSections,
  isGroupedNavKey,
} from "./sidebarNav";
import type { OctopUser } from "../api/modules/auth";

const adminUser = {
  id: 1,
  username: "admin",
  role: "admin",
  permissions: ["*"],
} as OctopUser;

describe("sidebarNav", () => {
  it("marks catalog keys as grouped", () => {
    for (const key of SIDEBAR_GROUPED_NAV_KEYS) {
      expect(isGroupedNavKey(key)).toBe(true);
    }
    expect(isGroupedNavKey("chat")).toBe(false);
    expect(isGroupedNavKey("experts")).toBe(false);
  });

  it("places grouped keys only under sections with groupKey", () => {
    const sections = buildNavSections(adminUser, { mobileEnabled: true });
    const flatKeys = new Set(
      sections
        .filter((s) => !s.groupKey)
        .flatMap((s) => s.items.map((i) => i.key)),
    );
    const groupedKeys = new Set(
      sections
        .filter((s) => s.groupKey)
        .flatMap((s) => s.items.map((i) => i.key)),
    );
    for (const key of groupedKeys) {
      expect(isGroupedNavKey(key)).toBe(true);
      expect(flatKeys.has(key)).toBe(false);
    }
    for (const key of flatKeys) {
      expect(isGroupedNavKey(key)).toBe(false);
    }
  });

  it("shows the workbench to an account without terminal or browser once a plugin adds a page", () => {
    const member = {
      id: 2,
      username: "member",
      role: "user",
      permissions: [],
    } as unknown as OctopUser;
    const keysOf = (user: OctopUser, workbenchPluginPages: boolean) =>
      buildNavSections(user, { workbenchPluginPages }).flatMap((section) =>
        section.items.map((item) => item.key),
      );
    expect(keysOf(member, false)).not.toContain("workbench");
    expect(keysOf(member, true)).toContain("workbench");
    const chatOnly = { ...member, visible_nav: ["chat"] } as OctopUser;
    expect(keysOf(chatOnly, true)).not.toContain("workbench");
    const withWorkbench = {
      ...member,
      visible_nav: ["chat", "workbench"],
    } as OctopUser;
    expect(keysOf(withWorkbench, true)).toContain("workbench");
  });

  it("covers every catalog key from the admin nav", () => {
    const keys = buildNavSections(adminUser, { mobileEnabled: true }).flatMap(
      (section) => section.items.map((item) => item.key),
    );
    expect(new Set(keys)).toEqual(new Set(SIDEBAR_NAV_KEYS));
    const grouped = buildNavSections(adminUser, { mobileEnabled: true }).filter(
      (section) => section.id,
    );
    expect(grouped.map((section) => section.id)).toEqual([
      "settings",
      "control",
      "admin",
    ]);
  });

  it("keeps only the pages a role's nav limit lists", () => {
    const limited = {
      id: 2,
      username: "dora",
      role: "01ROLE",
      permissions: ["channels", "knowledge_bases"],
      visible_nav: ["chat", "knowledge-bases"],
    } as OctopUser;
    const sections = buildNavSections(limited, { mobileEnabled: true });
    expect(
      sections.map((section) => section.items.map((item) => item.key)),
    ).toEqual([["chat"], ["knowledge-bases"]]);
  });

  it("opens Memory through Personalization for users with memory access", () => {
    const user = {
      ...adminUser,
      role: "user" as const,
      permissions: ["memory"],
    };
    const items = buildNavSections(user).flatMap((section) => section.items);

    expect(items.map(({ key, path }) => [key, path])).toEqual([
      ["chat", "/chat"],
      ["personalization", "/personalization/memory"],
    ]);
  });
});
