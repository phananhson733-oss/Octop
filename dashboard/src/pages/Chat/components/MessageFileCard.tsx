import { useCallback, useState } from "react";
import { Download, Eye, Paperclip } from "lucide-react";
import { useTranslation } from "react-i18next";
import { downloadAuthFile } from "../../../components/AuthFileDownloadLink";
import { saveBlobAsFile } from "../../../utils/saveBlobAsFile";
import { isDesktopShell } from "../../../utils/desktopBridge";
import { formatBytes } from "../../../utils/embeddingDownload";
import {
  isDataUrl,
  needsAuthBlobFetch,
  workspacePathFromAccessUrl,
} from "../../../utils/toolMediaBlocks";
import { getDocKind } from "../../Agent/Workspace/utils/docKind";
import { getMediaKind } from "../../Agent/Workspace/utils/mediaKind";
import { getModelKind } from "../../Agent/Workspace/utils/modelKind";
import { isProbablyText } from "../../Agent/Workspace/utils/fileKind";
import { useChatFilePreview } from "../ChatFilePreviewContext";
import styles from "../index.module.less";

import { message as antMessage } from "@/utils/antdMessage";

/** Files the browser can render inline (vs. pure binary blobs). */
function isPreviewable(name: string): boolean {
  return (
    isProbablyText(name) ||
    getMediaKind(name) !== null ||
    getDocKind(name) !== null ||
    getModelKind(name) !== null
  );
}

/** Authenticated download card for chat / tool-result non-image files. */
export function MessageFileCard({
  url,
  filename,
  agentId,
  workspacePath,
}: {
  url: string;
  filename?: string;
  agentId?: string | null;
  workspacePath?: string;
}) {
  const { t } = useTranslation();
  const filePreview = useChatFilePreview();
  const [loading, setLoading] = useState(false);
  const [progress, setProgress] = useState<{
    loaded: number;
    total: number;
  } | null>(null);
  const needsAuth = needsAuthBlobFetch(url) || isDataUrl(url);
  const label = filename || url;

  const resolvedPath = workspacePath || workspacePathFromAccessUrl(url) || "";
  const previewable = Boolean(
    resolvedPath && agentId && isPreviewable(label) && filePreview,
  );

  const handleDownload = useCallback(async () => {
    if (!needsAuth) {
      if (isDesktopShell()) {
        setLoading(true);
        try {
          const res = await fetch(url);
          if (!res.ok) throw new Error("download failed");
          const blob = await res.blob();
          await saveBlobAsFile(blob, filename || "download");
        } catch {
          antMessage.error(t("chat.downloadFailed", "下载失败，请重试"));
        } finally {
          setLoading(false);
        }
        return;
      }
      const a = document.createElement("a");
      a.href = url;
      a.download = filename || "download";
      a.target = "_blank";
      a.rel = "noreferrer";
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      return;
    }
    setLoading(true);
    setProgress(null);
    try {
      await downloadAuthFile(url, {
        filename,
        onProgress: (loaded, total) => setProgress({ loaded, total }),
      });
    } catch {
      antMessage.error(t("chat.downloadFailed", "下载失败，请重试"));
    } finally {
      setLoading(false);
      setProgress(null);
    }
  }, [url, filename, needsAuth, t]);

  // Percent when the size is known, otherwise bytes received so far.
  const progressText =
    loading && progress
      ? progress.total > 0
        ? `${Math.min(
            100,
            Math.floor((progress.loaded / progress.total) * 100),
          )}%`
        : formatBytes(progress.loaded)
      : null;
  const downloadTitle = progressText
    ? t("chat.downloadingProgress", "下载中 {{progress}}", {
        progress: progressText,
      })
    : t("common.download");

  const openPreview = useCallback(() => {
    if (previewable && resolvedPath && filePreview) {
      filePreview.openFilePreview(resolvedPath, agentId);
    }
  }, [previewable, resolvedPath, filePreview, agentId]);

  return (
    <div className={styles.messageFileCard}>
      <div className={styles.messageFileMeta}>
        <Paperclip
          size={16}
          strokeWidth={2}
          className={styles.messageFileIcon}
          aria-hidden
        />
        <span className={styles.messageFileName} title={label}>
          {label}
        </span>
      </div>
      {previewable && (
        <button
          type="button"
          className={styles.messageFileActionBtn}
          onClick={openPreview}
          title={t("common.preview")}
          aria-label={t("common.preview")}
        >
          <Eye size={15} strokeWidth={2} />
        </button>
      )}
      <button
        type="button"
        className={
          progressText
            ? `${styles.messageFileActionBtn} ${styles.messageFileActionBtnProgress}`
            : styles.messageFileActionBtn
        }
        onClick={(e) => {
          e.stopPropagation();
          void handleDownload();
        }}
        disabled={loading}
        title={downloadTitle}
        aria-label={downloadTitle}
      >
        {progressText ?? <Download size={15} strokeWidth={2} />}
      </button>
    </div>
  );
}
