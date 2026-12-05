// Pure comment parsers for pages/APIs the extension already loads.
//
// Kept free of DOM/chrome APIs so tests can import this file directly with
// Node's built-in TypeScript type stripping. Only erasable TS syntax here.
//
// Instagram (verified live 2026-12-05): a /p/<code>/ page server-renders its
// first comments page inside a <script type="application/json"> Relay blob at
// ...__bbox.result.data.comments_media.comments_connection.edges[].node.
// comments_media.id is "POLARIS_<media_pk>" and comments_media.user.id is the
// owner pk; instagram_posts keys posts as "<media_pk>_<owner_pk>".
//
// TikTok (verified live 2026-12-05): the video page does not fetch comments
// until the panel opens; GET /api/comment/list/?aweme_id=<id> returns
// {status_code: 0, comments: [{cid, text, create_time, digg_count,
// reply_comment_total, reply_id, user: {unique_id, nickname,
// avatar_thumb: {url_list}, custom_verify, enterprise_verify_reason}}]}.

export interface IgCommentRow {
  platform_comment_id: string;
  author_username: string | null;
  author_platform_id: string | null;
  text: string;
  like_count: number | null;
  created_at: number | null;
  is_reply: boolean;
  parent_comment_id: string | null;
}

export interface IgCommentBatch {
  post_id: string;
  comments: IgCommentRow[];
}

export interface TikTokCommentRow {
  platform_comment_id: string;
  author_username: string | null;
  author_nickname: string | null;
  author_avatar_url: string | null;
  text: string;
  like_count: number | null;
  reply_count: number | null;
  parent_comment_id: string | null;
  created_at: number | null;
}

const MAX_WALK_DEPTH = 64;

function numOrNull(value: unknown): number | null {
  const n = typeof value === "string" ? Number(value) : value;
  return typeof n === "number" && Number.isFinite(n) ? n : null;
}

function strOrNull(value: unknown): string | null {
  if (typeof value === "string" && value.trim()) return value;
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return null;
}

function findCommentsMedia(root: unknown): any[] {
  const found: any[] = [];
  const seen = new WeakSet<object>();
  const visit = (node: unknown, depth: number): void => {
    if (!node || typeof node !== "object" || depth > MAX_WALK_DEPTH) return;
    if (seen.has(node as object)) return;
    seen.add(node as object);
    if (Array.isArray(node)) {
      for (const el of node) visit(el, depth + 1);
      return;
    }
    const obj = node as Record<string, unknown>;
    const media = obj.comments_media;
    if (media && typeof media === "object" && (media as any).comments_connection) {
      found.push(media);
    }
    for (const key of Object.keys(obj)) visit(obj[key], depth + 1);
  };
  visit(root, 0);
  return found;
}

/** Extract Instagram comment batches from the page's application/json blobs. */
export function igCommentsFromJsonTexts(jsonTexts: string[]): IgCommentBatch[] {
  const batches = new Map<string, Map<string, IgCommentRow>>();
  for (const text of jsonTexts) {
    if (typeof text !== "string" || !text.includes("comments_connection")) continue;
    let parsed: unknown;
    try {
      parsed = JSON.parse(text);
    } catch {
      continue;
    }
    for (const media of findCommentsMedia(parsed)) {
      const pk = String(media.id || media.pk || "").replace(/^POLARIS_/, "");
      const ownerPk = strOrNull(media.user && (media.user.id || media.user.pk));
      if (!/^\d+$/.test(pk) || !ownerPk || !/^\d+$/.test(ownerPk)) continue;
      const postId = `${pk}_${ownerPk}`;
      const edges = media.comments_connection && Array.isArray(media.comments_connection.edges)
        ? media.comments_connection.edges
        : [];
      const rows = batches.get(postId) || new Map<string, IgCommentRow>();
      for (const edge of edges) {
        const node = edge && edge.node;
        if (!node || typeof node !== "object") continue;
        const cid = strOrNull(node.pk || node.id);
        const body = typeof node.text === "string" ? node.text : "";
        if (!cid || !body.trim()) continue;
        const user = node.user && typeof node.user === "object" ? node.user : {};
        if (user.is_verified === true) continue;
        const parent = strOrNull(node.parent_comment_id);
        rows.set(cid, {
          platform_comment_id: cid,
          author_username: strOrNull(user.username),
          author_platform_id: strOrNull(user.pk || user.id),
          text: body,
          like_count: numOrNull(node.comment_like_count),
          created_at: numOrNull(node.created_at),
          is_reply: Boolean(parent),
          parent_comment_id: parent,
        });
      }
      if (rows.size) batches.set(postId, rows);
    }
  }
  return [...batches].map(([post_id, rows]) => ({ post_id, comments: [...rows.values()] }));
}

function tiktokUserIsVerified(user: any): boolean {
  if (!user || typeof user !== "object") return false;
  if (user.verified === true || user.is_verified === true) return true;
  if (typeof user.custom_verify === "string" && user.custom_verify.trim()) return true;
  if (typeof user.enterprise_verify_reason === "string" && user.enterprise_verify_reason.trim()) return true;
  return Number(user.verification_type || 0) > 0;
}

/** Normalize a TikTok /api/comment/list/ response into bridge comment rows. */
export function tiktokCommentsFromApi(data: unknown): TikTokCommentRow[] {
  const payload = data && typeof data === "object" ? (data as any) : {};
  if (payload.status_code !== undefined && Number(payload.status_code) !== 0) return [];
  const list = Array.isArray(payload.comments) ? payload.comments : [];
  const out: TikTokCommentRow[] = [];
  for (const c of list) {
    if (!c || typeof c !== "object") continue;
    const cid = strOrNull(c.cid || c.comment_id);
    const body = typeof c.text === "string" ? c.text : "";
    if (!cid || !body.trim()) continue;
    const user = c.user && typeof c.user === "object" ? c.user : {};
    if (tiktokUserIsVerified(user)) continue;
    const avatar = user.avatar_thumb;
    const avatarUrl = typeof avatar === "string"
      ? avatar
      : (avatar && Array.isArray(avatar.url_list) && typeof avatar.url_list[0] === "string" ? avatar.url_list[0] : null);
    const replyTo = strOrNull(c.reply_id);
    out.push({
      platform_comment_id: cid,
      author_username: strOrNull(user.unique_id || user.uniqueId),
      author_nickname: strOrNull(user.nickname),
      author_avatar_url: avatarUrl,
      text: body,
      like_count: numOrNull(c.digg_count),
      reply_count: numOrNull(c.reply_comment_total),
      parent_comment_id: replyTo && replyTo !== "0" ? replyTo : null,
      created_at: numOrNull(c.create_time),
    });
  }
  return out;
}
