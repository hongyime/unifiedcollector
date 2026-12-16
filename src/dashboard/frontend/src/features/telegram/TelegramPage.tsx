import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { MessageCircleMore, Radio, ShieldCheck, Users } from "lucide-react";
import { Header } from "../../components/layout/Header";
import { Button } from "../../components/ui/Button";
import { EmptyState } from "../../components/ui/EmptyState";
import { ErrorState } from "../../components/ui/ErrorState";
import { LoadingSpinner } from "../../components/ui/LoadingSpinner";
import { MetricCard } from "../../components/ui/MetricCard";
import { StatusBadge } from "../../components/ui/StatusBadge";
import { api } from "../../services/api";
import { relativeTime } from "../../utils/formatters";

function accountStatus(status: string | null) {
  return status === "active" ? "online" : status === "disabled" ? "idle" : "warning" as const;
}

function deliveryStatus(status: string) {
  return status === "delivered" ? "online" : status === "failed" || status === "too_large" ? "error" : "warning" as const;
}

export function TelegramPage() {
  const queryClient = useQueryClient();
  const [chatId, setChatId] = useState<string | null>(null);
  const accounts = useQuery({ queryKey: ["telegram-accounts"], queryFn: api.telegramAccounts });
  const stats = useQuery({ queryKey: ["telegram-stats"], queryFn: api.telegramStats });
  const chats = useQuery({ queryKey: ["telegram-chats"], queryFn: () => api.telegramChats(undefined, 30) });
  const deliveries = useQuery({ queryKey: ["telegram-deliveries"], queryFn: () => api.realtimeFeedDeliveries() });
  const detail = useQuery({
    queryKey: ["telegram-chat", chatId],
    queryFn: () => api.telegramChat(chatId!),
    enabled: Boolean(chatId),
  });
  const accountAction = useMutation({
    mutationFn: ({ name, enabled }: { name: string; enabled: boolean }) =>
      enabled ? api.telegramAccountEnable(name) : api.telegramAccountDisable(name),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["telegram-accounts"] }),
  });

  const refetch = () => {
    void accounts.refetch();
    void stats.refetch();
    void chats.refetch();
    void deliveries.refetch();
  };
  const firstError = accounts.error || stats.error || chats.error || deliveries.error;
  if (firstError) return <ErrorState message={String(firstError)} onRetry={refetch} />;
  if (accounts.isLoading || stats.isLoading || chats.isLoading || deliveries.isLoading) {
    return <LoadingSpinner label="Loading Telegram operations…" />;
  }

  const accountRows = accounts.data ?? [];
  const chatRows = chats.data ?? [];
  const deliveryRows = deliveries.data?.items ?? [];
  const totals = stats.data?.totals ?? {};

  return (
    <div>
      <Header title="Telegram Operations" subtitle="Accounts, captured chats, and realtime delivery outcomes" onRefresh={refetch} />
      <div className="mb-6 grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <MetricCard label="Active accounts" value={accountRows.filter((row) => row.status === "active").length} icon={<Users className="h-5 w-5" />} />
        <MetricCard label="Messages · 24h" value={Number(totals.messages_24h ?? 0).toLocaleString()} icon={<MessageCircleMore className="h-5 w-5" />} />
        <MetricCard label="Media · 24h" value={Number(totals.media_24h ?? 0).toLocaleString()} icon={<Radio className="h-5 w-5" />} />
        <MetricCard label="Delivered shown" value={deliveryRows.filter((row) => row.status === "delivered").length} icon={<ShieldCheck className="h-5 w-5" />} />
      </div>

      <section className="mb-6 rounded-lg border border-border bg-surface p-4">
        <h2 className="mb-1 text-sm font-semibold">Collector accounts</h2>
        <p className="mb-3 text-xs text-text-muted">Enable or disable collection accounts; phone numbers remain masked.</p>
        {!accountRows.length ? <EmptyState title="No collector accounts" description="Use the onboarding bot to add an account." /> : (
          <div className="overflow-x-auto"><table className="w-full text-sm"><thead><tr className="border-b border-border text-left text-xs text-text-muted"><th className="pb-2">Account</th><th className="pb-2">Status</th><th className="pb-2">Last connected</th><th className="pb-2" /></tr></thead><tbody>{accountRows.map((row) => (
            <tr key={row.name} className="border-b border-border/50"><td className="py-2"><div className="font-medium">{row.name}</div><div className="text-xs text-text-muted">{row.phone ?? "Phone hidden"}</div></td><td className="py-2"><StatusBadge status={accountStatus(row.status)} label={row.status ?? "unknown"} /></td><td className="py-2 text-text-muted">{relativeTime(row.last_connected_at)}</td><td className="py-2 text-right"><Button size="sm" variant="ghost" loading={accountAction.isPending} onClick={() => accountAction.mutate({ name: row.name, enabled: row.status !== "active" })}>{row.status === "active" ? "Disable" : "Enable"}</Button></td></tr>
          ))}</tbody></table></div>
        )}
      </section>

      <div className="grid grid-cols-1 gap-6 xl:grid-cols-2">
        <section className="rounded-lg border border-border bg-surface p-4">
          <h2 className="mb-1 text-sm font-semibold">Captured chats</h2>
          <p className="mb-3 text-xs text-text-muted">Select a chat to inspect its latest stored messages.</p>
          {!chatRows.length ? <EmptyState title="No captured chats" description="Chats appear after the Telegram collector stores them." /> : <div className="space-y-1">{chatRows.map((chat) => <button key={chat.platform_chat_id} type="button" onClick={() => setChatId(chat.platform_chat_id)} className="flex w-full items-center justify-between rounded-md px-2 py-2 text-left hover:bg-hover focus-visible:outline-focus"><span><span className="block text-sm font-medium">{chat.title ?? chat.platform_chat_id}</span><span className="text-xs text-text-muted">{chat.username ? `@${chat.username}` : chat.type ?? "Telegram"}</span></span><span className="text-xs text-text-muted">{relativeTime(chat.updated_at ?? chat.collected_at)}</span></button>)}</div>}
          {chatId && <div className="mt-4 border-t border-border pt-3">{detail.isLoading ? <LoadingSpinner label="Loading messages…" /> : detail.error ? <ErrorState message={String(detail.error)} onRetry={() => detail.refetch()} /> : !detail.data?.messages.length ? <EmptyState title="No stored messages" description="The chat metadata exists, but no messages are available." /> : <div className="space-y-2">{detail.data.messages.slice(0, 8).map((message) => <article key={message.platform_message_id} className="border-l-2 border-accent px-3 py-1"><p className="text-sm">{message.text || message.caption || "Media message"}</p><p className="text-xs text-text-muted">{message.sender_username || message.sender_first_name || "Unknown sender"} · {relativeTime(message.platform_created_at)}</p></article>)}</div>}</div>}
        </section>

        <section className="rounded-lg border border-border bg-surface p-4">
          <h2 className="mb-1 text-sm font-semibold">Realtime delivery audit</h2>
          <p className="mb-3 text-xs text-text-muted">Latest routed feed outcomes; media content is not exposed here.</p>
          {!deliveries.data?.available ? <EmptyState title="Delivery ledger unavailable" description="The ledger appears after its database migration is available." /> : !deliveryRows.length ? <EmptyState title="No delivery outcomes" description="New realtime media will appear here after routing." /> : <div className="space-y-2">{deliveryRows.map((row) => <article key={row.id} className="flex items-start justify-between gap-3 border-b border-border/50 py-2"><div><p className="text-sm font-medium">{row.source} · {row.content_type ?? "media"}</p><p className="text-xs text-text-muted">{row.reason ?? row.target_name ?? "No delivery note"}</p></div><div className="text-right"><StatusBadge status={deliveryStatus(row.status)} label={row.status.replaceAll("_", " ")} /><p className="mt-1 text-xs text-text-muted">{relativeTime(row.updated_at)}</p></div></article>)}</div>}
        </section>
      </div>
    </div>
  );
}
