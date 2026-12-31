// The part of Telegram's API the files under test build and read, so they build without
// Telegram's source (apps/mobile/ios/TelegramKit is not in the repository). The names and
// their order are the schema's; what the app always leaves out is a `Left`.

import Foundation

typealias Left = Never?

struct Buffer { let data: Data }

enum Api {
    enum Bool { case boolTrue, boolFalse }
    enum UserStatus { case userStatusEmpty }
    enum MessageMedia { case messageMediaEmpty }
    enum MessageEntity {
        struct Part { let offset, length: Int32 }
        struct Pre { let offset, length: Int32, language: String }
        struct TextUrl { let offset, length: Int32, url: String }
        struct Blockquote { let flags, offset, length: Int32 }
        case messageEntityBold(Part)
        case messageEntityItalic(Part)
        case messageEntityStrike(Part)
        case messageEntityCode(Part)
        case messageEntityPre(Pre)
        case messageEntityTextUrl(TextUrl)
        case messageEntityBlockquote(Blockquote)
        case messageEntityUrl(Part)
        case messageEntityEmail(Part)
        case messageEntityBotCommand(Part)
    }

    enum RichMessage {}

    enum InlineButtonType {
        struct Callback { let flags: Int32, data: Buffer }
        case inlineButtonTypeCallback(Callback)
    }

    enum KeyboardButtonStyle {
        struct Data { let flags: Int32, icon: Left }
        case keyboardButtonStyle(Data)
    }

    enum KeyboardInlineButton {
        struct Data { let flags: Int32, style: KeyboardButtonStyle?, text: String, type: InlineButtonType }
        case keyboardInlineButton(Data)
    }

    enum KeyboardInlineButtonRow {
        struct Data { let buttons: [KeyboardInlineButton] }
        case keyboardInlineButtonRow(Data)
    }

    enum ReplyMarkup {
        struct Data { let flags: Int32, rows: [KeyboardInlineButtonRow] }
        case replyInlineMarkup(Data)
    }

    enum ChatPhoto { case chatPhotoEmpty }

    enum Peer {
        struct Channel { let channelId: Int64 }
        struct User { let userId: Int64 }
        case peerChannel(Channel)
        case peerUser(User)
    }

    enum InputPeer {
        struct Channel {
            let channelId: Int64
            init(channelId: Int64, accessHash: Int64 = 0) { self.channelId = channelId }
        }
        struct User { let userId: Int64 }
        case inputPeerEmpty
        case inputPeerChannel(Channel)
        case inputPeerUser(User)
    }

    enum InputChannel {
        struct Channel { let channelId: Int64 }
        case inputChannelEmpty
        case inputChannel(Channel)
    }

    enum InputDialogPeer {
        struct Data { let peer: InputPeer }
        case inputDialogPeer(Data)
        case inputDialogPeerFolder
    }

    enum InputNotifyPeer {
        struct Peer { let peer: InputPeer }
        struct Topic { let peer: InputPeer, topMsgId: Int32 }
        case inputNotifyPeer(Peer)
        case inputNotifyForumTopic(Topic)
        case inputNotifyUsers
    }

    enum InputPeerNotifySettings {
        struct Data { let flags: Int32, showPreviews: Bool?, muteUntil: Int32?, sound: NotificationSound? }
        case inputPeerNotifySettings(Data)
    }

    enum NotificationSound {
        struct Local { let title, data: String }
        struct Ringtone { let id: Int64 }
        case notificationSoundDefault, notificationSoundNone
        case notificationSoundLocal(Local)
        case notificationSoundRingtone(Ringtone)
    }

    enum MessagesFilter { case inputMessagesFilterEmpty, inputMessagesFilterPhotos }

    enum InputReplyTo {
        struct Message { let replyToMsgId: Int32, topMsgId: Int32?, replyToPeerId: InputPeer?, quoteText: String? }
        case inputReplyToMessage(Message)
        case inputReplyToStory
    }

    enum PeerNotifySettings {
        struct Data { let flags: Int32, showPreviews: Bool?, silent: Left, muteUntil: Int32?, iosSound: NotificationSound?, androidSound, otherSound, storiesMuted, storiesHideSender, storiesIosSound, storiesAndroidSound, storiesOtherSound: Left }
        case peerNotifySettings(Data)
    }

    enum UserProfilePhoto {
        struct Data { let flags: Int32, photoId: Int64, strippedThumb: Left, dcId: Int32 }
        case userProfilePhoto(Data)
    }

    enum PeerColor {
        struct Data { let flags: Int32, color: Int32?, backgroundEmojiId: Left }
        case peerColor(Data)
    }

    enum User {
        struct Data { let flags, flags2: Int32, id, accessHash: Int64, firstName: String, lastName, username, phone: Left, photo: UserProfilePhoto?, status: UserStatus?, botInfoVersion: Int32?, restrictionReason, botInlinePlaceholder, langCode, emojiStatus, usernames, storiesMaxId: Left, color: PeerColor?, profileColor, botActiveUsers, botVerificationIcon, sendPaidMessagesStars, linkedCommunityId: Left }
        case user(Data)
    }

    enum ChatAdminRights {
        struct Data { let flags: Int32 }
        case chatAdminRights(Data)
    }

    enum ChatBannedRights {
        struct Data { let flags, untilDate: Int32 }
        case chatBannedRights(Data)
    }

    enum Chat {
        struct Channel { let flags, flags2: Int32, id, accessHash: Int64, title: String, username: Left, photo: ChatPhoto, date: Int32, restrictionReason: Left, adminRights: ChatAdminRights, bannedRights: Left, defaultBannedRights: ChatBannedRights, participantsCount: Int32?, usernames, storiesMaxId, color, profileColor, emojiStatus, level, subscriptionUntilDate, botVerificationIcon, sendPaidMessagesStars, linkedMonoforumId, linkedCommunityId, pinnedMsgId: Left }
        struct Forbidden { let flags: Int32, id, accessHash: Int64, title: String, untilDate: Left }
        case channel(Channel)
        case channelForbidden(Forbidden)
    }

    enum MessageReplyHeader {
        struct Data { let flags, replyToMsgId: Int32, replyToPeerId, replyFrom, replyMedia, replyToTopId, quoteText, quoteEntities, quoteOffset, todoItemId, pollOption, quoteRich: Left }
        case messageReplyHeader(Data)
    }

    enum MessageAction {
        struct TopicCreate { let flags: Int32, title: String, iconColor: Int32, iconEmojiId: Left }
        case messageActionTopicCreate(TopicCreate)
    }

    enum Message {
        struct Data { let flags, flags2, id: Int32, fromId: Peer, fromBoostsApplied, fromRank: Left, peerId: Peer, savedPeerId, fwdFrom, viaBotId, viaBusinessBotId, guestchatViaFrom: Left, replyTo: MessageReplyHeader, date: Int32, message: String, media: MessageMedia?, replyMarkup: ReplyMarkup?, entities: [MessageEntity]?, views, forwards, replies: Left, editDate: Int32?, postAuthor: Left, groupedId: Int64?, reactions, restrictionReason, ttlPeriod, quickReplyShortcutId, effect, factcheck, reportDeliveryUntilDate, paidMessageStars, suggestedPost, scheduleRepeatPeriod, summaryFromLanguage: Left, richMessage: RichMessage? }
        struct Service { let flags, id: Int32, fromId, peerId: Peer, savedPeerId, replyTo: Left, date: Int32, action: MessageAction, reactions, ttlPeriod: Left }
        case message(Data)
        case messageService(Service)
    }

    enum ForumTopic {
        struct Data { let flags, id, date: Int32, peer: Peer, title: String, iconColor: Int32, iconEmojiId: Left, topMessage, readInboxMaxId, readOutboxMaxId, unreadCount, unreadMentionsCount, unreadReactionsCount, unreadPollVotesCount: Int32, fromId: Peer, notifySettings: PeerNotifySettings, draft: Left }
        case forumTopic(Data)
    }

    enum Dialog {
        struct Data { let flags: Int32, peer: Peer, topMessage, readInboxMaxId, readOutboxMaxId, unreadCount, unreadMentionsCount, unreadReactionsCount, unreadPollVotesCount: Int32, notifySettings: PeerNotifySettings, pts: Int32?, draft: Left, folderId: Int32?, ttlPeriod: Left }
        case dialog(Data)
    }

    enum TextWithEntities {
        struct Data { let text: String, entities: [MessageEntity] }
        case textWithEntities(Data)
    }

    enum DialogFilter {
        struct Data { let flags, id: Int32, title: TextWithEntities, emoticon, color: Left, pinnedPeers, includePeers, excludePeers: [InputPeer] }
        case dialogFilterDefault
        case dialogFilter(Data)
    }

    enum SendMessageAction {
        struct Draft { let flags: Int32, randomId: Int64, text: TextWithEntities }
        struct RichDraft { let flags: Int32, randomId: Int64, richMessage: RichMessage }
        struct Stop { let randomId: Int64 }
        case sendMessageTypingAction
        case sendMessageCancelAction
        case sendMessageTextDraftAction(Draft)
        case sendMessageRichMessageDraftAction(RichDraft)
        case sendMessageStopDraftAction(Stop)
    }

    enum Update {
        struct Status { let userId: Int64, status: UserStatus }
        struct Notice { let flags: Int32, inboxDate: Int32?, type, message: String, media: MessageMedia, entities: [MessageEntity] }
        struct New { let message: Message, pts, ptsCount: Int32 }
        struct MessageID { let id: Int32, randomId: Int64 }
        struct Channel { let channelId: Int64 }
        struct EditTopic { let flags: Int32, peer: Peer, topicId: Int32, title: String?, iconEmojiId, closed, hidden: Left }
        struct PinTopic { let flags: Int32, peer: Peer, topicId: Int32 }
        struct ChannelInbox { let flags: Int32, folderId: Left, channelId: Int64, maxId, stillUnreadCount, pts: Int32 }
        struct Inbox { let flags: Int32, folderId: Left, peer: Peer, topMsgId: Int32?, maxId, stillUnreadCount, pts, ptsCount: Int32 }
        struct Outbox { let peer: Peer, maxId, pts, ptsCount: Int32 }
        struct TopicInbox { let flags: Int32, channelId: Int64, topMsgId, readMaxId: Int32, broadcastId, broadcastPost: Left }
        struct TopicOutbox { let channelId: Int64, topMsgId, readMaxId: Int32 }
        struct ChannelDeleted { let channelId: Int64, messages: [Int32], pts, ptsCount: Int32 }
        struct Deleted { let messages: [Int32], pts, ptsCount: Int32 }
        struct ChannelTyping { let flags: Int32, channelId: Int64, topMsgId: Int32?, fromId: Peer, action: SendMessageAction }
        struct Typing { let flags: Int32, userId: Int64, topMsgId: Int32?, action: SendMessageAction }
        struct TranscribedAudio { let flags: Int32, peer: Peer, msgId: Int32, transcriptionId: Int64, text: String }
        struct NewScheduled { let message: Message }
        struct ScheduledDeleted { let flags: Int32, peer: Peer, messages: [Int32], sentMessages: [Int32]? }
        case updateNewScheduledMessage(NewScheduled)
        case updateDeleteScheduledMessages(ScheduledDeleted)
        case updateUserStatus(Status)
        case updateServiceNotification(Notice)
        case updateNewChannelMessage(New)
        case updateNewMessage(New)
        case updateEditChannelMessage(New)
        case updateEditMessage(New)
        case updateMessageID(MessageID)
        case updateChannel(Channel)
        case updateEditForumTopic(EditTopic)
        case updatePinnedForumTopic(PinTopic)
        case updateReadChannelInbox(ChannelInbox)
        case updateReadHistoryInbox(Inbox)
        case updateReadHistoryOutbox(Outbox)
        case updateReadChannelDiscussionInbox(TopicInbox)
        case updateReadChannelDiscussionOutbox(TopicOutbox)
        case updateDeleteChannelMessages(ChannelDeleted)
        case updateDeleteMessages(Deleted)
        case updateChannelUserTyping(ChannelTyping)
        case updateUserTyping(Typing)
        case updateTranscribedAudio(TranscribedAudio)
        case updateDialogFilters
    }

    enum Updates {
        struct Batch { let updates: [Update], users: [User], chats: [Chat], date, seq: Int32 }
        struct Short { let update: Update, date: Int32 }
        case updates(Batch)
        case updateShort(Short)
    }

    enum messages {
        enum BotCallbackAnswer {
            struct Data { let flags: Int32, message: String?, url: Left, cacheTime: Int32 }
            case botCallbackAnswer(Data)
        }

        enum Messages {
            struct Channel { let flags, pts, count: Int32, offsetIdOffset: Left, messages: [Message], topics: [ForumTopic], chats: [Chat], users: [User] }
            struct Slice { let flags, count: Int32, nextRate, offsetIdOffset, searchFlood: Left, messages: [Message], topics: [ForumTopic], chats: [Chat], users: [User] }
            struct All { let messages: [Message], topics: [ForumTopic], chats: [Chat], users: [User] }
            case messages(All)
            case channelMessages(Channel)
            case messagesSlice(Slice)
        }

        enum AffectedHistory {
            struct Data { let pts, ptsCount, offset: Int32 }
            case affectedHistory(Data)
        }

        enum AffectedMessages {
            struct Data { let pts, ptsCount: Int32 }
            case affectedMessages(Data)
        }

        enum TranscribedAudio {
            struct Data { let flags: Int32, transcriptionId: Int64, text: String, trialRemainsNum: Int32?, trialRemainsUntilDate: Int32? }
            case transcribedAudio(Data)
        }
    }

    enum updates {
        enum State {
            struct Data { let pts, qts, date, seq, unreadCount: Int32 }
            case state(Data)
        }
    }
}

typealias TLObjectBacked = Any
