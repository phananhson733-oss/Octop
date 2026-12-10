import { useCallback, useEffect } from "react";
import { useTranslation } from "react-i18next";
import cx from "classnames";
import { Plus } from "lucide-react";
import type { OctopAgent } from "../../../context/AgentContext";
import { useCurrentUser } from "../../../hooks/useCurrentUser";
import { usePathVisible } from "../../../hooks/usePathVisible";
import { expertTabHidden } from "../../../utils/permissions";
import {
  CHAT_NAV_SCOPES,
  matchesChatNavScope,
  type ChatNavScope,
} from "../utils/chatNavScope";
import styles from "../index.module.less";

const NAV_SCOPE_LABELS: Record<
  ChatNavScope,
  {
    key: string;
    fallback: string;
    emptyKey: string;
    emptyFallback: string;
    hintKey: string;
    hintFallback: string;
  }
> = {
  experts: {
    key: "chat.navScopeExperts",
    fallback: "专家",
    emptyKey: "chat.navScopeEmptyExperts",
    emptyFallback: "还没有专家",
    hintKey: "chat.noAgentsHint",
    hintFallback: "从专家列表选择模板，快速创建你的第一个 AI 专家。",
  },
  teams: {
    key: "chat.navScopeTeams",
    fallback: "团队",
    emptyKey: "chat.navScopeEmptyTeams",
    emptyFallback: "还没有团队",
    hintKey: "chat.navScopeEmptyTeamsHint",
    hintFallback: "把几个专家组成团队，一起处理同一件事。",
  },
  cloud: {
    key: "chat.navScopeCloud",
    fallback: "云端",
    emptyKey: "chat.navScopeEmptyCloud",
    emptyFallback: "还没有云端协同",
    hintKey: "chat.navScopeEmptyCloudHint",
    hintFallback: "连上一台云端 Octop，这里会列出那边的专家和团队。",
  },
};

const NAV_SCOPE_CREATE: Record<
  ChatNavScope,
  { key: string; fallback: string }
> = {
  experts: { key: "chat.createExpert", fallback: "去创建专家" },
  teams: {
    key: "chat.navScopeCreateTeam",
    fallback: "创建第一个团队",
  },
  cloud: {
    key: "chat.navScopeCreateCloud",
    fallback: "添加云端协同",
  },
};

const NAV_CREATE_BUTTON: Record<
  ChatNavScope,
  { key: string; fallback: string }
> = {
  experts: { key: "chat.navCreateExpert", fallback: "创建专家" },
  teams: { key: "chat.navCreateTeam", fallback: "创建团队" },
  cloud: { key: "chat.navCreateCloud", fallback: "添加云端" },
};

/** Page a role must be able to open to create agents of a scope. */
const NAV_SCOPE_CREATE_PAGE: Record<ChatNavScope, string> = {
  experts: "/experts",
  teams: "/experts",
  cloud: "/bridge",
};

/**
 * Whether the role may create agents of ``scope`` from the chat nav: it must
 * be able to open the page that owns them (and, for teams, keep the
 * Experts-page team tab).
 */
export function useChatNavCanCreate(): (scope: ChatNavScope) => boolean {
  const user = useCurrentUser();
  const pathVisible = usePathVisible();
  return useCallback(
    (scope: ChatNavScope) =>
      pathVisible(NAV_SCOPE_CREATE_PAGE[scope]) &&
      !(scope === "teams" && expertTabHidden(user, "teams")),
    [pathVisible, user],
  );
}

/** Create action under the scope tabs. Opens a right-hand drawer. */
export function ChatNavCreateButton({
  scope,
  onCreate,
}: {
  scope: ChatNavScope;
  onCreate: () => void;
}) {
  const { t } = useTranslation();
  const action = NAV_CREATE_BUTTON[scope];
  return (
    <button
      type="button"
      className={styles.sessionScopeCreate}
      onClick={onCreate}
    >
      <Plus size={14} strokeWidth={2} aria-hidden />
      {t(action.key, action.fallback)}
    </button>
  );
}

/**
 * Empty expert / team / cloud list. The action opens a drawer; without
 * ``onCreate`` (the role cannot create here) there is no action, and an empty
 * expert list points to an administrator instead.
 */
export function ChatNavScopeEmpty({
  scope,
  onCreate,
}: {
  scope: ChatNavScope;
  onCreate?: () => void;
}) {
  const { t } = useTranslation();
  const meta = NAV_SCOPE_LABELS[scope];
  const action = NAV_SCOPE_CREATE[scope];
  return (
    <div className={styles.sessionEmptyAgents}>
      <p className={styles.sessionEmptyAgentsTitle}>
        {t(meta.emptyKey, meta.emptyFallback)}
      </p>
      <p className={styles.sessionEmptyAgentsText}>
        {scope === "experts"
          ? t(onCreate ? meta.hintKey : "chat.askAdminForExpert")
          : t(meta.hintKey, meta.hintFallback)}
      </p>
      {onCreate ? (
        <button
          type="button"
          className={styles.sessionEmptyAgentsLink}
          onClick={onCreate}
        >
          {scope === "experts" ? t(action.key) : t(action.key, action.fallback)}
        </button>
      ) : null}
    </div>
  );
}

/**
 * Expert / team / cloud switch under the chat nav search box.
 * Team and cloud show only when the role can create them or
 * already has such an agent (a chat-and-workbench role sees just experts;
 * a role that hides the Experts-page team tab sees no team tab here either).
 */
export default function ChatNavScopeTabs({
  agents,
  value,
  onChange,
}: {
  agents: readonly OctopAgent[];
  value: ChatNavScope;
  onChange: (scope: ChatNavScope) => void;
}) {
  const { t } = useTranslation();
  const canCreate = useChatNavCanCreate();
  const scopes = CHAT_NAV_SCOPES.filter(
    (scope) =>
      scope === "experts" ||
      canCreate(scope) ||
      agents.some((agent) => matchesChatNavScope(agent, scope)),
  );
  // The last team or cloud agent went away while its tab was open.
  const valueHidden = !scopes.includes(value);
  useEffect(() => {
    if (valueHidden) onChange("experts");
  }, [valueHidden, onChange]);
  return (
    <div className={styles.sessionScopeTabs} role="tablist">
      {scopes.map((scope) => {
        const meta = NAV_SCOPE_LABELS[scope];
        const selected = value === scope;
        return (
          <button
            key={scope}
            type="button"
            role="tab"
            aria-selected={selected}
            className={cx(
              styles.sessionScopeTab,
              selected && styles.sessionScopeTabActive,
            )}
            onClick={() => onChange(scope)}
          >
            {t(meta.key, meta.fallback)}
          </button>
        );
      })}
    </div>
  );
}
