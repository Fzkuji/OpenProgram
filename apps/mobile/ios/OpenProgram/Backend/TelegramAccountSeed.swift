import BuildConfig
import Foundation
import Postbox
import SwiftSignalKit
import TelegramCore
import TelegramNotices
import TelegramPermissions
import TelegramUIPreferences

/// Telegram's app opens signed out and asks for a phone number. This app has
/// no sign-in: the phone itself is the account, and pairing a computer is what
/// fills it. So before Telegram's app delegate starts, its account list is
/// given one account, written the way Telegram itself restores an account it
/// has a backup of (`AccountBackupData`): the delegate then finds it signed in
/// and opens the chat list. One that was signed out gets another account the
/// next time the app starts: there is no way back in from Telegram's screens.
///
/// Signing in is also where Telegram asks whether to sync the phone's
/// contacts, and its Calls tab is on until the settings turn it off. Neither
/// exists here (agents are not the address book, and nothing calls), so the
/// seed writes the answers Telegram's own screens would have stored: contacts
/// not synced and not asked for, the Calls tab off.
///
/// A phone read in Chinese starts in Telegram's Simplified Chinese, stored as
/// Settings > Language stores a language it downloaded
/// (`_internal_downloadAndApplyLocalization`).
enum TelegramAccountSeed {
    static func ensure(rootPath: String) {
        let basePath = rootPath + "/accounts-metadata"
        if let stored = AccountManager<TelegramAccountManagerTypes>.getCurrentRecords(basePath: basePath), let current = stored.records.first(where: { $0.id == stored.currentId }), !current.attributes.contains(where: { attribute in
            if case .loggedOut = attribute {
                return true
            }
            return false
        }) {
            return
        }
        try? FileManager.default.createDirectory(atPath: basePath, withIntermediateDirectories: true)
        initializeAccountManagement()
        let manager = AccountManager<TelegramAccountManagerTypes>(basePath: basePath, isTemporary: false, isReadOnly: false, useCaches: false, removeDatabaseOnError: true, accessChallenge: AccountManagerAccessChallenge(prepare: { _ in }, resolve: { _, _ in nil }, finishInitialization: {}))
        // The key no datacenter will ever check: the engine answers in-process.
        var key = Data(count: 256)
        key.withUnsafeMutableBytes { bytes in
            arc4random_buf(bytes.baseAddress!, 256)
        }
        let peerId = PeerId(namespace: Namespaces.Peer.CloudUser, id: PeerId.Id._internalFromInt64Value(TelegramIdentity.selfId))
        let backup = AccountBackupData(masterDatacenterId: 2, peerId: peerId.toInt64(), masterDatacenterKey: key, masterDatacenterKeyId: 1, notificationEncryptionKeyId: nil, notificationEncryptionKey: nil, additionalDatacenterKeys: [:])
        let done = DispatchSemaphore(value: 0)
        var account: AccountRecordId?
        let _ = manager.transaction({ transaction -> AccountRecordId in
            let id = transaction.createRecord([
                .environment(AccountEnvironmentAttribute(environment: .production)),
                .sortOrder(AccountSortOrderAttribute(order: 0)),
                .backupData(AccountBackupDataAttribute(data: backup))
            ])
            transaction.setCurrentId(id)
            // A phone number is asked for as long as a sign-in is under way.
            transaction.removeAuth()
            return id
        }).start(next: { id in
            account = id
        }, completed: {
            done.signal()
        })
        done.wait()

        // What the permission screen stores once contacts were answered.
        ApplicationSpecificNotice.setPermissionWarning(accountManager: manager, permission: .contacts, value: 0)
        let chinese = TelegramLanguages.chineseStrings
        if AppLanguage.phoneReadsChinese && !chinese.isEmpty {
            let _ = manager.transaction({ transaction -> Void in
                transaction.updateSharedData(SharedDataKeys.localizationSettings, { _ in
                    let localization = Localization(version: TelegramLanguages.chineseVersion, entries: chinese.map { .string(key: $0.key, value: $0.value) })
                    return PreferencesEntry(LocalizationSettings(primaryComponent: LocalizationComponent(languageCode: TelegramLanguages.chinese, localizedName: TelegramLanguages.chineseName, localization: localization, customPluralizationCode: TelegramLanguages.chinesePlurals), secondaryComponent: nil))
                })
            }).start(completed: {
                done.signal()
            })
            done.wait()
        }
        // What Settings > Recent Calls > Show Calls Tab stores when off.
        let _ = updateCallListSettingsInteractively(accountManager: manager, { $0.withUpdatedShowTab(false) }).start(completed: {
            done.signal()
        })
        done.wait()

        // What signing in stores for "sync contacts" (initializedAppSettingsAfterLogin),
        // in the account's own database, opened with the key the delegate will use.
        guard let account else {
            return
        }
        let parameters = BuildConfig.deviceSpecificEncryptionParameters(rootPath, baseAppBundleId: Bundle.main.bundleIdentifier!)
        let encryption = ValueBoxEncryptionParameters(forceEncryptionIfNoSet: false, key: ValueBoxEncryptionParameters.Key(data: parameters.key)!, salt: ValueBoxEncryptionParameters.Salt(data: parameters.salt)!)
        let _ = accountTransaction(rootPath: rootPath, id: account, encryptionParameters: encryption, isReadOnly: false, transaction: { _, transaction -> Void in
            transaction.updatePreferencesEntry(key: PreferencesKeys.contactsSettings, { _ in
                PreferencesEntry(ContactsSettings(synchronizeContacts: false))
            })
        }).start(error: { _ in
            done.signal()
        }, completed: {
            done.signal()
        })
        done.wait()
    }
}
