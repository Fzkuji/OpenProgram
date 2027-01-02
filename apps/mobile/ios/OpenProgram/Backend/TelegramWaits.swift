import CryptoKit
import Foundation
import TelegramApi

extension TelegramWaitItem {
    // Keep callbacks short even when the source supplies long identifiers.
    // Stable across restarts, different for each device, wait, version and step.
    func buttonKey(in chat: TelegramWorld.Chat) -> String {
        let fields = [chat.world.computer.id, chat.id, self.id, self.executionId,
                      String(self.waitGeneration), String(self.expectedVersion), String(self.current)]
        let bytes = fields.map { "\($0.utf8.count):\($0)" }.joined().utf8
        return Data(SHA256.hash(data: Data(bytes)).prefix(16)).base64EncodedString()
    }

    /// The wait as Telegram's message: a page of blocks, with an inline keyboard under it.
    func render(in chat: TelegramWorld.Chat) -> (formatted: TelegramRich.Formatted, digest: String, mark: Int, replyMarkup: Api.ReplyMarkup?) {
        let content = self.content
        let key = self.buttonKey(in: chat)
        let rows = content.rows.map { row -> Api.KeyboardInlineButtonRow in
            .keyboardInlineButtonRow(.init(buttons: row.map { button in
                let payload = "opw2:\(key):" + button.payload.dropFirst("opw:\(self.id):".count)
                return .keyboardInlineButton(.init(
                    flags: 0,
                    style: nil,
                    text: button.title,
                    type: .inlineButtonTypeCallback(.init(flags: 0, data: Buffer(data: Data(payload.utf8))))
                ))
            }))
        }
        let mark = TelegramRich.mark(content.digest + (rows.isEmpty ? "" : key))
        return (TelegramRich.format(content.parts), content.digest, mark, rows.isEmpty ? nil : .replyInlineMarkup(.init(flags: 0, rows: rows)))
    }
}

extension TelegramServer {
    /// Answers the press of a button: `message` is shown over the chat.
    /// `message`: why nothing came of a tap. It is an alert: Telegram's brief
    /// line for a bot's answer has no place above a chat with tabs.
    func pressed(_ message: String? = nil) -> TelegramAnswer {
        return .value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: message == nil ? 0 : bits(0, 1), message: message, url: nil, cacheTime: 0))))
    }

    /// "Show more" under what a tool call was given or gave: `opr:<turn>:<row>:<block>:<part>`.
    private func handleShowMoreCallback(request: TelegramRequest, payload: String, reply: @escaping Reply) {
        let place = payload.split(separator: ":").dropFirst().map(String.init)
        guard place.count == 4, let turn = Int(place[0]), let row = Int(place[1]), let block = Int(place[2]), let part = TelegramToolResult.Part(rawValue: place[3]),
              let chat = self.catalogue.chat(self.catalogue.named(request["peer"]), message: request.int32("msg_id")) else {
            reply(self.pressed(TelegramWaitItem.expired))
            return
        }
        chat.world.showMore(chat, turn: turn, row: row, block: block, part: part) { [weak self] refusal in
            guard let self else {
                return
            }
            if refusal == nil {
                self.sync(chat)
            }
            reply(self.pressed(refusal))
        }
    }

    /// The conversation of a sub-agent under the call that began it: `ops:<agent>`.
    private func handleAgentCallback(request: TelegramRequest, payload: String, reply: @escaping Reply) {
        guard let chat = self.catalogue.chat(self.catalogue.named(request["peer"]), message: request.int32("msg_id")) else {
            reply(self.pressed(TelegramWaitItem.expired))
            return
        }
        chat.world.toggleAgent(String(payload.dropFirst("ops:".count)), in: chat) { [weak self] refusal in
            guard let self else {
                return
            }
            if refusal == nil {
                self.sync(chat)
            }
            reply(self.pressed(refusal))
        }
    }

    func registerWaits() {
        let catalogue = self.catalogue

        self.on("messages.getBotCallbackAnswer") { [weak self] request, reply in
            guard let self else {
                return
            }
            guard let data = request["data"] as? Data, let payload = String(data: data, encoding: .utf8) else {
                reply(self.pressed())
                return
            }
            if payload.hasPrefix("opt:") {
                self.handleThinkingTranslationCallback(request: request, payload: payload, reply: reply)
            } else if payload.hasPrefix("opr:") {
                self.handleShowMoreCallback(request: request, payload: payload, reply: reply)
            } else if payload.hasPrefix("ops:") {
                self.handleAgentCallback(request: request, payload: payload, reply: reply)
            } else if payload == TelegramLoadFailure.again {
                guard let chat = catalogue.chat(catalogue.named(request["peer"]), message: request.int32("msg_id")) else {
                    reply(self.pressed())
                    return
                }
                chat.world.readAgain(chat) {
                    reply(self.pressed(chat.failure?.text))
                }
            } else {
                let wait = payload.hasPrefix("opw:") || payload.hasPrefix("opw2:")
                reply(self.pressed(wait ? self.pressWait(request, payload) : nil))
            }
        }
    }

    /// Only the message that showed this button can answer the request.
    private func pressWait(_ request: TelegramRequest, _ payload: String) -> String? {
        let message = request.int32("msg_id")
        let words = payload.split(separator: ":", maxSplits: 3, omittingEmptySubsequences: false).map(String.init)
        guard words.count >= 3, let peer = self.catalogue.named(request["peer"]),
              let chat = self.catalogue.chat(peer, message: message) else {
            return TelegramWaitItem.expired
        }
        let source = chat.world.counted(chat, peer.side)
        guard let place = self.catalogue.identity.spot(in: source.space, id: message), place.chat == source.chat,
              case let .wait(id) = place.spot, let wait = chat.waits.first(where: { $0.id == id }),
              wait.sessionId == chat.id, !wait.executionId.isEmpty, wait.acceptsAnswer else {
            return TelegramWaitItem.expired
        }
        let key = wait.buttonKey(in: chat)
        let legacy = words[0] == "opw"
        let button = "opw:\(id):" + words.dropFirst(2).joined(separator: ":")
        guard legacy ? (wait.acceptsLegacyButtons && words[1] == id) : words[1] == key,
              wait.content.rows.joined().contains(where: { $0.payload == button }) else {
            return TelegramWaitItem.expired
        }
        let zh = TelegramWaitItem.isChinese
        let argument = words.count > 3 ? words[3] : ""
        var answered: (answer: Any, summary: String)?
        switch words[2] {
        case "more":
            wait.showMore()
        case "approve":
            guard wait.kind == "approval" else {
                return nil
            }
            answered = (["answer": "approve", "scope": argument], TelegramWaitItem.scopeTitle(argument, zh: zh))
        case "tog":
            guard let index = Int(argument), wait.step?.choices.indices.contains(index) == true else {
                return nil
            }
            wait.selectedOptions.formSymmetricDifference([index])
        case "opt":
            guard let step = wait.step, let index = Int(argument), step.choices.indices.contains(index) else {
                return nil
            }
            answered = wait.give([step.choices[index]])
        case "submit":
            guard let step = wait.step, !wait.selectedOptions.isEmpty else {
                return zh ? "请至少选择一项" : "Select at least one option"
            }
            answered = wait.give(wait.selectedOptions.sorted().map { step.choices[$0] })
        case "skip":
            answered = wait.skip()
        case "back":
            wait.back()
        case "form":
            guard let form = wait.secureForm else {
                return nil
            }
            // The words of the form go from the system's alert to the computer, and into no message.
            let queue = self.queue
            let isPlain = chat.world.connection.target.map { ComputerReach.isPlain($0.origin) } ?? false
            DispatchQueue.main.async {
                SecureFormAlert.show(form, isPlainConnection: isPlain) { values in
                    queue.async {
                        guard chat.world.chats[chat.id] === chat, chat.waits.contains(where: { $0 === wait }),
                              wait.buttonKey(in: chat) == key else { return }
                        chat.world.fillWait(wait, in: chat, values: values, summary: zh ? "已填入，未保存" : "Filled in; not saved")
                    }
                }
            }
            return nil
        case "note":
            let queue = self.queue
            DispatchQueue.main.async {
                DeclineNoteAlert.show { note in
                    queue.async {
                        guard chat.world.chats[chat.id] === chat, chat.waits.contains(where: { $0 === wait }),
                              wait.buttonKey(in: chat) == key else { return }
                        chat.world.declineWait(wait, in: chat, note: note, summary: zh ? "已拒绝：\(note)" : "Declined: \(note)")
                        self.sync(chat)
                    }
                }
            }
            return nil
        case "decline":
            chat.world.declineWait(wait, in: chat, summary: zh ? "已拒绝" : "Declined")
        default:
            return nil
        }
        if let answered {
            chat.world.answerWait(wait, in: chat, answer: answered.answer, summary: answered.summary)
        }
        self.sync(chat)
        return wait.resolvedSummary
    }
}
