/** `sendChatMessage` as the send queue calls it, for tests of what one message
 *  does from its write to its answer. `args` say what matters to the test. */
export const sendWith = (sendChatMessage, selectedSendBranch) => (args) => sendChatMessage({
  branchId: selectedSendBranch(args.sessionId), thinking: "medium", webSearchEnabled: false,
  requestId: crypto.randomUUID(), repeated: false, onAck: () => {}, onReject: () => {}, ...args,
});

export async function directSender() {
  const { sendChatMessage } = await import("../../components/chat/composer/submit/send-chat-message.ts");
  const { selectedSendBranch } = await import("../../lib/chat/send/send-queue.ts");
  return sendWith(sendChatMessage, selectedSendBranch);
}
