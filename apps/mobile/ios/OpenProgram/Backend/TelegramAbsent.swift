import Foundation
import TelegramApi

private func value(_ object: TLObjectBacked) -> TelegramAnswer {
    return .value(TelegramResponse.data(object))
}

/// The answers for what OpenProgram does not have: stickers, reactions,
/// stories, gifts, a password, other devices. Telegram asks for each as it
/// starts and asks again until a datacenter answers, so each gets the answer
/// of an account that has none of it.
extension TelegramServer {
    func registerAbsent() {
        let now = { Int32(Date().timeIntervalSince1970) }
        let year: Int32 = 365 * 86400

        // Stickers, emoji and GIFs.
        self.on("messages.getStickers") { _ in
            value(Api.messages.Stickers.stickers(.init(hash: 0, stickers: [])))
        }
        self.on("messages.getStickerSet") { _ in
            value(Api.messages.StickerSet.stickerSet(.init(set: .stickerSet(.init(flags: 0, installedDate: nil, id: 0, accessHash: 0, title: "", shortName: "", thumbs: nil, thumbDcId: nil, thumbVersion: nil, thumbDocumentId: nil, count: 0, hash: 0)), packs: [], keywords: [], documents: [])))
        }
        for name in ["messages.getAllStickers", "messages.getMaskStickers", "messages.getEmojiStickers"] {
            self.on(name) { _ in
                value(Api.messages.AllStickers.allStickers(.init(hash: 0, sets: [])))
            }
        }
        self.on("messages.getFeaturedStickers") { _ in
            value(Api.messages.FeaturedStickers.featuredStickers(.init(flags: 0, hash: 0, count: 0, sets: [], unread: [])))
        }
        self.on("messages.getArchivedStickers") { _ in
            value(Api.messages.ArchivedStickers.archivedStickers(.init(count: 0, sets: [])))
        }
        self.on("messages.getRecentStickers") { _ in
            value(Api.messages.RecentStickers.recentStickers(.init(hash: 0, packs: [], stickers: [], dates: [])))
        }
        self.on("messages.getFavedStickers") { _ in
            value(Api.messages.FavedStickers.favedStickers(.init(hash: 0, packs: [], stickers: [])))
        }
        self.on("messages.getSavedGifs") { _ in
            value(Api.messages.SavedGifs.savedGifs(.init(hash: 0, gifs: [])))
        }
        for name in ["messages.getEmojiGroups", "messages.getEmojiStickerGroups", "messages.getEmojiStatusGroups", "messages.getEmojiProfilePhotoGroups"] {
            self.on(name) { _ in
                value(Api.messages.EmojiGroups.emojiGroups(.init(hash: 0, groups: [])))
            }
        }
        for name in ["account.getDefaultProfilePhotoEmojis", "account.getDefaultGroupPhotoEmojis", "account.getDefaultBackgroundEmojis", "account.getChannelRestrictedStatusEmojis"] {
            self.on(name) { _ in
                value(Api.EmojiList.emojiList(.init(hash: 0, documentId: [])))
            }
        }
        for name in ["account.getRecentEmojiStatuses", "account.getDefaultEmojiStatuses", "account.getCollectibleEmojiStatuses", "account.getChannelDefaultEmojiStatuses"] {
            self.on(name) { _ in
                value(Api.account.EmojiStatuses.emojiStatuses(.init(hash: 0, statuses: [])))
            }
        }
        self.on("messages.getEmojiGameInfo") { _ in
            value(Api.messages.EmojiGameInfo.emojiGameUnavailable)
        }

        // Reactions and effects.
        for name in ["messages.getTopReactions", "messages.getRecentReactions", "messages.getDefaultTagReactions"] {
            self.on(name) { _ in
                value(Api.messages.Reactions.reactions(.init(hash: 0, reactions: [])))
            }
        }
        self.on("messages.getAvailableReactions") { _ in
            value(Api.messages.AvailableReactions.availableReactions(.init(hash: 0, reactions: [])))
        }
        self.on("messages.getAvailableEffects") { _ in
            value(Api.messages.AvailableEffects.availableEffects(.init(hash: 0, effects: [], documents: [])))
        }
        self.on("messages.getAttachMenuBots") { _ in
            value(Api.AttachMenuBots.attachMenuBots(.init(hash: 0, bots: [], users: [])))
        }

        // Stories.
        self.on("stories.getAllStories") { _ in
            value(Api.stories.AllStories.allStories(.init(flags: 0, count: 0, state: "", peerStories: [], chats: [], users: [], stealthMode: .storiesStealthMode(.init(flags: 0, activeUntilDate: nil, cooldownUntilDate: nil)))))
        }
        self.on("stories.getPinnedStories") { _ in
            value(Api.stories.Stories.stories(.init(flags: 0, count: 0, stories: [], pinnedToTop: nil, chats: [], users: [])))
        }
        self.on("stories.getAlbums") { _ in
            value(Api.stories.Albums.albums(.init(hash: 0, albums: [])))
        }
        self.on("stories.getPeerStories") { request in
            var peer = Api.Peer.peerUser(.init(userId: TelegramIdentity.selfId))
            if let input = request["peer"] as? Api.InputPeer {
                switch input {
                case let .inputPeerUser(data):
                    peer = .peerUser(.init(userId: data.userId))
                case let .inputPeerChannel(data):
                    peer = .peerChannel(.init(channelId: data.channelId))
                default:
                    break
                }
            }
            return value(Api.stories.PeerStories.peerStories(.init(stories: .peerStories(.init(flags: 0, peer: peer, maxReadId: nil, stories: [])), chats: [], users: [])))
        }
        // No one has a story: each peer asked about has none.
        self.on("stories.getPeerMaxIDs") { request in
            let peers = (request["id"] as? [Any])?.count ?? 0
            return .value(TelegramResponse.data((0 ..< peers).map { _ in Api.RecentStory.recentStory(.init(flags: 0, maxId: nil)) as TLObjectBacked }))
        }
        self.on("messages.getFeaturedEmojiStickers") { _ in
            value(Api.messages.FeaturedStickers.featuredStickers(.init(flags: 0, hash: 0, count: 0, sets: [], unread: [])))
        }
        self.on("payments.getPremiumGiftCodeOptions") { _ in
            .value(TelegramResponse.data([TLObjectBacked]()))
        }
        for name in ["stories.getAllReadPeerStories", "account.getNotifyExceptions", "messages.getAllDrafts", "messages.getMessagesReactions"] {
            self.on(name) { _ in
                value(Api.Updates.updates(.init(updates: [], users: [], chats: [], date: now(), seq: 0)))
            }
        }

        // Stars, gifts and the wallet's connections.
        self.on("payments.getStarsStatus") { _ in
            value(Api.payments.StarsStatus.starsStatus(.init(flags: 0, balance: .starsAmount(.init(amount: 0, nanos: 0)), subscriptions: nil, subscriptionsNextOffset: nil, subscriptionsMissingBalance: nil, history: nil, nextOffset: nil, chats: [], users: [])))
        }
        self.on("payments.getStarGifts") { _ in
            value(Api.payments.StarGifts.starGifts(.init(hash: 0, gifts: [], chats: [], users: [])))
        }
        self.on("payments.getSavedStarGifts") { _ in
            value(Api.payments.SavedStarGifts.savedStarGifts(.init(flags: 0, count: 0, chatNotificationsEnabled: nil, gifts: [], nextOffset: nil, chats: [], users: [])))
        }
        self.on("payments.getStarGiftActiveAuctions") { _ in
            value(Api.payments.StarGiftActiveAuctions.starGiftActiveAuctions(.init(auctions: [], users: [], chats: [])))
        }
        self.on("payments.getCurrencyRates") { _ in
            value(Api.payments.CurrencyRates.currencyRates(.init(rates: [])))
        }
        self.on("wallet.tonConnectGetSessions") { _ in
            value(Api.wallet.TonConnectSessions.tonConnectSessions(.init(sessions: [])))
        }
        self.on("payments.getStarsTopupOptions") { _ in
            .value(TelegramResponse.data([TLObjectBacked]()))
        }
        self.on("messages.getSponsoredMessages") { _ in
            value(Api.messages.SponsoredMessages.sponsoredMessagesEmpty)
        }
        self.on("help.getPremiumPromo") { _ in
            value(Api.help.PremiumPromo.premiumPromo(.init(statusText: "", statusEntities: [], videoSections: [], videos: [], periodOptions: [], users: [])))
        }
        self.on("help.getPromoData") { _ in
            value(Api.help.PromoData.promoDataEmpty(.init(expires: now() + year)))
        }

        // The account: no password, no other device, nobody's birthday.
        self.on("account.getPassword") { _ in
            value(Api.account.Password.password(.init(flags: 0, currentAlgo: nil, srpB: nil, srpId: nil, hint: nil, emailUnconfirmedPattern: nil, newAlgo: .passwordKdfAlgoUnknown, newSecureAlgo: .securePasswordKdfAlgoUnknown, secureRandom: Buffer(), pendingResetDate: nil, loginEmailPattern: nil)))
        }
        self.on("account.getWebAuthorizations") { _ in
            value(Api.account.WebAuthorizations.webAuthorizations(.init(authorizations: [], users: [])))
        }
        self.on("account.getPrivacy") { _ in
            value(Api.account.PrivacyRules.privacyRules(.init(rules: [], chats: [], users: [])))
        }
        for name in ["account.getChatThemes", "account.getThemes"] {
            self.on(name) { _ in
                value(Api.account.Themes.themes(.init(hash: 0, themes: [])))
            }
        }
        self.on("account.getWallPapers") { _ in
            value(Api.account.WallPapers.wallPapers(.init(hash: 0, wallpapers: [])))
        }
        self.on("account.getContactSignUpNotification") { _ in
            value(Api.Bool.boolFalse)
        }
        self.on("contacts.getBirthdays") { _ in
            value(Api.contacts.ContactBirthdays.contactBirthdays(.init(contacts: [], users: [])))
        }
        self.on("contacts.getStatuses") { _ in
            .value(TelegramResponse.data([TLObjectBacked]()))
        }
        self.on("contacts.getBlocked") { _ in
            value(Api.contacts.Blocked.blocked(.init(blocked: [], chats: [], users: [])))
        }
        self.on("communities.getJoinedCommunities") { _ in
            value(Api.messages.Chats.chats(.init(chats: [])))
        }
        // No project has a public link.
        self.on("channels.getAdminedPublicChannels") { _ in
            value(Api.messages.Chats.chats(.init(chats: [])))
        }
        self.on("aicompose.getTones") { _ in
            value(Api.aicompose.Tones.tones(.init(hash: 0, tones: [], users: [])))
        }
        self.on("account.getSavedRingtones") { _ in
            value(Api.account.SavedRingtones.savedRingtones(.init(hash: 0, ringtones: [])))
        }
        self.on("account.getSavedMusicIds") { _ in
            value(Api.account.SavedMusicIds.savedMusicIds(.init(ids: [])))
        }
        self.on("account.getGlobalPrivacySettings") { _ in
            value(Api.GlobalPrivacySettings.globalPrivacySettings(.init(flags: 0, noncontactPeersPaidStars: nil, disallowedGifts: nil)))
        }
        self.on("account.getConnectedBots") { _ in
            value(Api.account.ConnectedBots.connectedBots(.init(connectedBots: [], users: [])))
        }
        self.on("account.getBusinessChatLinks") { _ in
            value(Api.account.BusinessChatLinks.businessChatLinks(.init(links: [], chats: [], users: [])))
        }
        self.on("account.getAccountTTL") { _ in
            value(Api.AccountDaysTTL.accountDaysTTL(.init(days: 365)))
        }
        self.on("account.getContentSettings") { _ in
            value(Api.account.ContentSettings.contentSettings(.init(flags: 0)))
        }
        // The colours Telegram ships are the ones names are drawn in.
        for name in ["help.getPeerColors", "help.getPeerProfileColors"] {
            self.on(name) { _ in
                value(Api.help.PeerColors.peerColorsNotModified)
            }
        }
        self.on("messages.getSavedReactionTags") { _ in
            value(Api.messages.SavedReactionTags.savedReactionTags(.init(tags: [], hash: 0)))
        }
        self.on("messages.getQuickReplies") { _ in
            value(Api.messages.QuickReplies.quickReplies(.init(quickReplies: [], messages: [], chats: [], users: [])))
        }
        for name in ["messages.getSavedDialogs", "messages.getPinnedSavedDialogs"] {
            self.on(name) { _ in
                value(Api.messages.SavedDialogs.savedDialogs(.init(dialogs: [], messages: [], chats: [], users: [])))
            }
        }
        // Nobody is mentioned and nothing is reacted to.
        for name in ["messages.getUnreadMentions", "messages.getUnreadReactions"] {
            self.on(name) { _ in
                value(Api.messages.Messages.messages(.init(messages: [], topics: [], chats: [], users: [])))
            }
        }
        // The files sent before, which the file picker offers again: none is kept apart.
        self.on("messages.searchSentMedia") { _ in
            value(Api.messages.Messages.messages(.init(messages: [], topics: [], chats: [], users: [])))
        }
        // The days a chat's media fall on, for the calendar of a profile's media: none is counted apart.
        self.on("messages.getSearchResultsCalendar") { _ in
            value(Api.messages.SearchResultsCalendar.searchResultsCalendar(.init(flags: 0, count: 0, minDate: 0, minMsgId: 0, offsetIdOffset: nil, periods: [], messages: [], chats: [], users: [])))
        }
        self.on("messages.getSearchResultsPositions") { _ in
            value(Api.messages.SearchResultsPositions.searchResultsPositions(.init(count: 0, positions: [])))
        }
        self.on("messages.getSearchCounters") { request in
            let filters = request["filters"] as? [Api.MessagesFilter] ?? []
            return .value(TelegramResponse.data(filters.map { Api.messages.SearchCounter.searchCounter(.init(flags: 0, filter: $0, count: 0)) as TLObjectBacked }))
        }
        // An agent shows no preview pictures in its profile, and nobody shares a live location.
        self.on("bots.getPreviewMedias") { _ in
            .value(TelegramResponse.data([TLObjectBacked]()))
        }
        self.on("messages.getRecentLocations") { _ in
            value(Api.messages.Messages.messages(.init(messages: [], topics: [], chats: [], users: [])))
        }
        self.on("messages.getPeerSettings") { _ in
            value(Api.messages.PeerSettings.peerSettings(.init(settings: .peerSettings(.init(flags: 0, geoDistance: nil, requestChatTitle: nil, requestChatDate: nil, businessBotId: nil, businessBotManageUrl: nil, chargePaidMessageStars: nil, registrationMonth: nil, phoneCountry: nil, nameChangeDate: nil, photoChangeDate: nil, botInviterId: nil, botOwnerId: nil)), chats: [], users: [])))
        }
        self.on("contacts.getTopPeers") { _ in
            value(Api.contacts.TopPeers.topPeers(.init(categories: [], chats: [], users: [])))
        }
        self.on("messages.getSuggestedDialogFilters") { _ in
            .value(TelegramResponse.data([TLObjectBacked]()))
        }
        self.on("messages.getTranscriptionModels") { _ in
            .value(TelegramResponse.data([TLObjectBacked]()))
        }
        self.on("messages.getDefaultHistoryTTL") { _ in
            value(Api.DefaultHistoryTTL.defaultHistoryTTL(.init(period: 0)))
        }

        // Notifications follow the phone's own settings, and media is loaded
        // within the sizes Telegram starts with.
        self.on("account.getNotifySettings") { _ in
            value(Api.PeerNotifySettings.peerNotifySettings(.init(flags: 0, showPreviews: nil, silent: nil, muteUntil: nil, iosSound: nil, androidSound: nil, otherSound: nil, storiesMuted: nil, storiesHideSender: nil, storiesIosSound: nil, storiesAndroidSound: nil, storiesOtherSound: nil)))
        }
        self.on("account.getReactionsNotifySettings") { _ in
            value(Api.ReactionsNotifySettings.reactionsNotifySettings(.init(flags: 0, messagesNotifyFrom: nil, storiesNotifyFrom: nil, pollVotesNotifyFrom: nil, sound: .notificationSoundDefault, showPreviews: .boolTrue)))
        }
        self.on("account.getAutoDownloadSettings") { _ in
            let megabyte: Int64 = 1024 * 1024
            func settings(video: Int64, file: Int64) -> Api.AutoDownloadSettings {
                return .autoDownloadSettings(.init(flags: 0, photoSizeMax: Int32(megabyte), videoSizeMax: video, fileSizeMax: file, videoUploadMaxbitrate: 100, smallQueueActiveOperationsMax: 0, largeQueueActiveOperationsMax: 0))
            }
            return value(Api.account.AutoDownloadSettings.autoDownloadSettings(.init(low: settings(video: 0, file: 0), medium: settings(video: 10 * megabyte, file: megabyte), high: settings(video: 15 * megabyte, file: 3 * megabyte))))
        }

        // The app is updated by the App Store and has no terms of its own to
        // show; the countries Telegram ships are the ones it lists.
        self.on("help.getAppUpdate") { _ in
            value(Api.help.AppUpdate.noAppUpdate)
        }
        self.on("help.getTermsOfServiceUpdate") { _ in
            value(Api.help.TermsOfServiceUpdate.termsOfServiceUpdateEmpty(.init(expires: now() + year)))
        }
        self.on("help.getCountriesList") { _ in
            value(Api.help.CountriesList.countriesListNotModified)
        }
    }
}
