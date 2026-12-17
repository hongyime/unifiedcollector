import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { api } from "../../../services/api";
import { TelegramPage } from "../TelegramPage";

vi.mock("../../../services/api", () => ({
  api: {
    telegramAccounts: vi.fn(),
    telegramStats: vi.fn(),
    telegramChats: vi.fn(),
    realtimeFeedDeliveries: vi.fn(),
    telegramChat: vi.fn(),
    telegramAccountEnable: vi.fn(),
    telegramAccountDisable: vi.fn(),
  },
}));

const account = {
  name: "primary",
  phone: "+65 0000 0000",
  status: "active",
  owner_bot: null,
  created_at: null,
  last_connected_at: null,
  last_error: null,
};
const chat = {
  platform_chat_id: "-1001",
  title: "Ops group",
  username: "ops",
  type: "group",
  description: null,
  members_count: 2,
  updated_at: null,
  collected_at: null,
};
const message = {
  platform_message_id: "1",
  text: "hello from the group",
  caption: null,
  media_type: null,
  media_file_id: null,
  is_edited: false,
  edit_date: null,
  reply_to_message_id: null,
  platform_created_at: null,
  collected_at: new Date().toISOString(),
  is_deleted: false,
  deleted_at: null,
  sender_platform_id: null,
  sender_username: "operator",
  sender_first_name: null,
  sender_last_name: null,
  media_item_id: null,
};

function renderPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={queryClient}><TelegramPage /></QueryClientProvider>);
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(api.telegramAccounts).mockResolvedValue([]);
  vi.mocked(api.telegramStats).mockResolvedValue({ totals: { messages_24h: 4, media_24h: 2 }, recent: {}, top_chats: [] });
  vi.mocked(api.telegramChats).mockResolvedValue([]);
  vi.mocked(api.realtimeFeedDeliveries).mockResolvedValue({ available: true, items: [] });
  vi.mocked(api.telegramChat).mockResolvedValue({ chat: null, messages: [] });
});

it("renders empty Telegram operations states after loading", async () => {
  renderPage();

  await waitFor(() => expect(screen.getByText("No collector accounts")).toBeInTheDocument());
  expect(screen.getByText("No captured chats")).toBeInTheDocument();
  expect(screen.getByText("No delivery outcomes")).toBeInTheDocument();
});

it("shows the loading state while a query is pending", () => {
  vi.mocked(api.telegramAccounts).mockReturnValue(new Promise(() => {}));
  renderPage();

  expect(screen.getByText("Loading Telegram operations…")).toBeInTheDocument();
});

it("shows the error state and refetches on retry", async () => {
  vi.mocked(api.telegramChats).mockRejectedValueOnce(new Error("chats unavailable"));
  renderPage();

  expect(await screen.findByText(/chats unavailable/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));

  await waitFor(() => expect(vi.mocked(api.telegramChats)).toHaveBeenCalledTimes(2));
});

it("disables an active collector account", async () => {
  vi.mocked(api.telegramAccounts).mockResolvedValue([account]);
  vi.mocked(api.telegramAccountDisable).mockResolvedValue({ status: "ok" });
  renderPage();

  fireEvent.click(await screen.findByRole("button", { name: "Disable" }));

  await waitFor(() => expect(vi.mocked(api.telegramAccountDisable)).toHaveBeenCalledWith("primary"));
});

it("loads stored messages when a chat is selected", async () => {
  vi.mocked(api.telegramChats).mockResolvedValue([chat]);
  vi.mocked(api.telegramChat).mockResolvedValue({ chat, messages: [message] });
  renderPage();

  fireEvent.click(await screen.findByRole("button", { name: /Ops group/ }));

  expect(await screen.findByText("hello from the group")).toBeInTheDocument();
  expect(vi.mocked(api.telegramChat)).toHaveBeenCalledWith("-1001");
});
