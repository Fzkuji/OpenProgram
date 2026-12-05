import AVFoundation
import AccountContext
import Display
import Foundation
import ItemListUI
import Photos
import PresentationDataUtils
import Speech
import SwiftSignalKit
import TelegramPresentationData
import UIKit
import UserNotifications

private struct SettingRow: Equatable {
    let key: String
    let group: String
    let label: String
    let widget: String
    let valueString: String
    let boolValue: Bool
    let choices: [String]
    let isSecret: Bool
    let isSet: Bool
}

private enum DevicePermissionKind: String, CaseIterable {
    case camera
    case microphone
    case photos
    case speech
    case notifications
}

private enum DevicePermissionStatus: Equatable {
    case granted
    case notDetermined
    case denied
}

private struct DevicePermissionRow: Equatable {
    let kind: DevicePermissionKind
    let title: String
    let status: DevicePermissionStatus
    let statusText: String
}

private struct ServerSettingsState: Equatable {
    var loading: Bool = true
    var rows: [SettingRow] = []
    var devicePermissions: [DevicePermissionRow] = []
    var error: String?
}

private final class ServerSettingsArguments {
    let toggleBool: (SettingRow, Bool) -> Void
    let editRow: (SettingRow) -> Void
    let handleDevicePermission: (DevicePermissionRow) -> Void
    var lifecycleObserver: NSObjectProtocol?

    init(
        toggleBool: @escaping (SettingRow, Bool) -> Void,
        editRow: @escaping (SettingRow) -> Void,
        handleDevicePermission: @escaping (DevicePermissionRow) -> Void
    ) {
        self.toggleBool = toggleBool
        self.editRow = editRow
        self.handleDevicePermission = handleDevicePermission
    }

    deinit {
        if let observer = self.lifecycleObserver {
            NotificationCenter.default.removeObserver(observer)
        }
    }
}

private enum ServerSettingsEntry: ItemListNodeEntry {
    case deviceHeader(title: String)
    case devicePermission(index: Int, row: DevicePermissionRow)
    case loading(String)
    case error(String)
    case header(sectionId: Int32, title: String)
    case toggle(sectionId: Int32, index: Int, row: SettingRow)
    case disclosure(sectionId: Int32, index: Int, row: SettingRow)

    var section: ItemListSectionId {
        switch self {
        case .deviceHeader, .devicePermission:
            return 0
        case .loading, .error:
            return 1
        case let .header(sectionId, _), let .toggle(sectionId, _, _), let .disclosure(sectionId, _, _):
            return sectionId
        }
    }

    var stableId: String {
        switch self {
        case .deviceHeader: return "device_header"
        case let .devicePermission(_, row): return "device_\(row.kind.rawValue)"
        case .loading: return "loading"
        case .error: return "error"
        case let .header(sectionId, _): return "header_\(sectionId)"
        case let .toggle(_, _, row): return "toggle_\(row.key)"
        case let .disclosure(_, _, row): return "row_\(row.key)"
        }
    }

    static func <(lhs: ServerSettingsEntry, rhs: ServerSettingsEntry) -> Bool {
        if lhs.section != rhs.section {
            return lhs.section < rhs.section
        }
        return lhs.sortRank < rhs.sortRank
    }

    private var sortRank: Int {
        switch self {
        case .deviceHeader: return 0
        case let .devicePermission(index, _): return 1 + index
        case .loading: return 0
        case .error: return 1
        case .header: return 0
        case let .toggle(_, index, _): return 10 + index
        case let .disclosure(_, index, _): return 10 + index
        }
    }

    func item(presentationData: ItemListPresentationData, arguments: Any) -> ListViewItem {
        let args = arguments as! ServerSettingsArguments
        switch self {
        case let .deviceHeader(title):
            return ItemListSectionHeaderItem(presentationData: presentationData, text: title, sectionId: self.section)
        case let .devicePermission(_, row):
            return ItemListDisclosureItem(
                presentationData: presentationData,
                systemStyle: .glass,
                title: row.title,
                label: row.statusText,
                sectionId: self.section,
                style: .blocks,
                action: {
                    args.handleDevicePermission(row)
                }
            )
        case let .loading(text):
            return ItemListActivityTextItem(displayActivity: true, presentationData: presentationData, text: text, color: .generic, sectionId: self.section)
        case let .error(text):
            return ItemListTextItem(presentationData: presentationData, text: .plain(text), sectionId: self.section)
        case let .header(_, title):
            return ItemListSectionHeaderItem(presentationData: presentationData, text: title, sectionId: self.section)
        case let .toggle(_, _, row):
            return ItemListSwitchItem(
                presentationData: presentationData,
                systemStyle: .glass,
                title: row.label,
                value: row.boolValue,
                sectionId: self.section,
                style: .blocks,
                updated: { val in
                    args.toggleBool(row, val)
                }
            )
        case let .disclosure(_, _, row):
            let displayValue: String
            if row.isSecret {
                displayValue = row.isSet ? "••••••" : ""
            } else {
                displayValue = row.valueString
            }
            return ItemListDisclosureItem(
                presentationData: presentationData,
                systemStyle: .glass,
                title: row.label,
                label: displayValue,
                sectionId: self.section,
                style: .blocks,
                action: {
                    args.editRow(row)
                }
            )
        }
    }
}

func makeServerSettingsController(context: AccountContext) -> ViewController {
    let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
    let stateRef = Atomic<ServerSettingsState>(value: ServerSettingsState())
    let stateValue = ValuePromise<ServerSettingsState>(ServerSettingsState(), ignoreRepeated: true)
    var pushImpl: ((ViewController) -> Void)?
    var popImpl: (() -> Void)?
    var presentAlertImpl: ((UIAlertController) -> Void)?

    func statusLabel(_ status: DevicePermissionStatus) -> String {
        switch status {
        case .granted:
            return zh ? "已允许" : "On"
        case .notDetermined:
            return zh ? "去开启" : "Turn on"
        case .denied:
            return zh ? "去设置" : "Settings"
        }
    }

    func refreshDevicePermissions() {
        let cameraStatus: DevicePermissionStatus = {
            switch AVCaptureDevice.authorizationStatus(for: .video) {
            case .authorized: return .granted
            case .notDetermined: return .notDetermined
            default: return .denied
            }
        }()
        let micStatus: DevicePermissionStatus = {
            switch AVCaptureDevice.authorizationStatus(for: .audio) {
            case .authorized: return .granted
            case .notDetermined: return .notDetermined
            default: return .denied
            }
        }()
        let photosStatus: DevicePermissionStatus = {
            switch PHPhotoLibrary.authorizationStatus(for: .readWrite) {
            case .authorized, .limited: return .granted
            case .notDetermined: return .notDetermined
            default: return .denied
            }
        }()
        let speechStatus: DevicePermissionStatus = {
            switch SFSpeechRecognizer.authorizationStatus() {
            case .authorized: return .granted
            case .notDetermined: return .notDetermined
            default: return .denied
            }
        }()

        UNUserNotificationCenter.current().getNotificationSettings { settings in
            let notifStatus: DevicePermissionStatus
            switch settings.authorizationStatus {
            case .authorized, .provisional, .ephemeral:
                notifStatus = .granted
            case .notDetermined:
                notifStatus = .notDetermined
            default:
                notifStatus = .denied
            }
            let items = [
                DevicePermissionRow(kind: .camera, title: zh ? "相机" : "Camera", status: cameraStatus, statusText: statusLabel(cameraStatus)),
                DevicePermissionRow(kind: .microphone, title: zh ? "麦克风" : "Microphone", status: micStatus, statusText: statusLabel(micStatus)),
                DevicePermissionRow(kind: .photos, title: zh ? "相册" : "Photos", status: photosStatus, statusText: statusLabel(photosStatus)),
                DevicePermissionRow(kind: .speech, title: zh ? "语音识别" : "Speech Recognition", status: speechStatus, statusText: statusLabel(speechStatus)),
                DevicePermissionRow(kind: .notifications, title: zh ? "通知" : "Notifications", status: notifStatus, statusText: statusLabel(notifStatus)),
            ]
            DispatchQueue.main.async {
                let updated = stateRef.modify { cur in
                    var copy = cur
                    copy.devicePermissions = items
                    return copy
                }
                stateValue.set(updated)
            }
        }
    }

    func openAppSettings() {
        if let url = URL(string: UIApplication.openSettingsURLString) {
            UIApplication.shared.open(url)
        }
    }

    func parseRows(_ rawList: [[String: Any]]) -> [SettingRow] {
        return rawList.compactMap { item -> SettingRow? in
            guard let key = item["key"] as? String else { return nil }
            let group = (item["group"] as? String) ?? (zh ? "常规" : "General")
            let label = zh ? ((item["label_zh"] as? String) ?? (item["label"] as? String) ?? key) : ((item["label"] as? String) ?? key)
            let widget = (item["widget"] as? String) ?? "text"
            let rawVal = item["value"]
            let boolVal = (rawVal as? Bool) ?? false
            let strVal: String
            if let s = rawVal as? String {
                strVal = s
            } else if let n = rawVal as? NSNumber {
                strVal = n.stringValue
            } else {
                strVal = ""
            }
            let rawChoices = (item["choices"] as? [Any]) ?? []
            let choices: [String] = rawChoices.compactMap { c in
                if let s = c as? String { return s }
                if let d = c as? [String: Any] { return (d["value"] as? String) ?? (d["label"] as? String) }
                return nil
            }
            let isSecret = item["set"] != nil
            let isSet = (item["set"] as? Bool) ?? false
            return SettingRow(key: key, group: group, label: label, widget: widget, valueString: strVal, boolValue: boolVal, choices: choices, isSecret: isSecret, isSet: isSet)
        }
    }

    func load() {
        let next = stateRef.modify { cur in
            var copy = cur
            copy.loading = true
            copy.error = nil
            return copy
        }
        stateValue.set(next)

        TelegramServer.shared.queue.async {
            let world = TelegramServer.shared.world
            if world.isDemo {
                let rows = parseRows(world.demoSettingsRows())
                DispatchQueue.main.async {
                    let updated = stateRef.modify { cur in
                        var copy = cur
                        copy.loading = false
                        copy.rows = rows
                        return copy
                    }
                    stateValue.set(updated)
                }
                return
            }
            world.requestByType(["action": "get_settings"], expecting: "settings") { raw in
                let list = (raw as? [[String: Any]]) ?? []
                let rows = parseRows(list)
                DispatchQueue.main.async {
                    let updated = stateRef.modify { cur in
                        var copy = cur
                        copy.loading = false
                        copy.rows = rows
                        if raw == nil {
                            copy.error = zh ? "无法连接到电脑" : "Computer did not answer"
                        }
                        return copy
                    }
                    stateValue.set(updated)
                }
            }
        }
    }

    func saveSetting(key: String, value: Any) {
        let next = stateRef.modify { cur in
            var copy = cur
            copy.rows = cur.rows.map { row in
                guard row.key == key else { return row }
                if let b = value as? Bool {
                    return SettingRow(key: row.key, group: row.group, label: row.label, widget: row.widget, valueString: row.valueString, boolValue: b, choices: row.choices, isSecret: row.isSecret, isSet: row.isSet)
                }
                let s = String(describing: value)
                return SettingRow(key: row.key, group: row.group, label: row.label, widget: row.widget, valueString: s, boolValue: row.boolValue, choices: row.choices, isSecret: row.isSecret, isSet: !s.isEmpty)
            }
            return copy
        }
        stateValue.set(next)

        TelegramServer.shared.queue.async {
            let world = TelegramServer.shared.world
            guard !world.isDemo else { return }
            world.requestByType(["action": "set_setting", "key": key, "value": value], expecting: "setting_result") { raw in
                guard let dict = raw as? [String: Any] else { return }
                if (dict["ok"] as? Bool) == false {
                    let err = (dict["error"] as? String) ?? (dict["message"] as? String) ?? (zh ? "保存失败" : "Failed to save setting")
                    DispatchQueue.main.async {
                        let alert = UIAlertController(title: zh ? "设置未保存" : "Setting Not Saved", message: err, preferredStyle: .alert)
                        alert.addAction(UIAlertAction(title: zh ? "好" : "OK", style: .default))
                        presentAlertImpl?(alert)
                        load()
                    }
                }
            }
        }
    }

    let arguments = ServerSettingsArguments(
        toggleBool: { row, val in
            saveSetting(key: row.key, value: val)
        },
        editRow: { row in
            if !row.choices.isEmpty {
                let options = row.choices.map { ($0, $0, nil as String?) }
                let picker = makeOptionPickerController(context: context, title: row.label, options: options, selected: row.valueString) { picked, _ in
                    saveSetting(key: row.key, value: picked)
                    popImpl?()
                }
                pushImpl?(picker)
                return
            }
            let alert = UIAlertController(title: row.label, message: row.key, preferredStyle: .alert)
            alert.addTextField { field in
                field.text = row.isSecret ? "" : row.valueString
                field.isSecureTextEntry = row.isSecret
                if row.widget == "number" {
                    field.keyboardType = .decimalPad
                }
            }
            alert.addAction(UIAlertAction(title: zh ? "取消" : "Cancel", style: .cancel))
            alert.addAction(UIAlertAction(title: zh ? "保存" : "Save", style: .default) { _ in
                let text = alert.textFields?.first?.text ?? ""
                if row.widget == "number", let num = Double(text) {
                    saveSetting(key: row.key, value: num == floor(num) ? Int(num) : num)
                } else {
                    saveSetting(key: row.key, value: text)
                }
            })
            presentAlertImpl?(alert)
        },
        handleDevicePermission: { row in
            switch row.status {
            case .granted:
                openAppSettings()
            case .denied:
                openAppSettings()
            case .notDetermined:
                switch row.kind {
                case .camera:
                    AVCaptureDevice.requestAccess(for: .video) { _ in
                        refreshDevicePermissions()
                    }
                case .microphone:
                    AVCaptureDevice.requestAccess(for: .audio) { _ in
                        refreshDevicePermissions()
                    }
                case .photos:
                    PHPhotoLibrary.requestAuthorization(for: .readWrite) { _ in
                        refreshDevicePermissions()
                    }
                case .speech:
                    SFSpeechRecognizer.requestAuthorization { _ in
                        refreshDevicePermissions()
                    }
                case .notifications:
                    UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound, .badge]) { _, _ in
                        refreshDevicePermissions()
                    }
                }
            }
        }
    )

    arguments.lifecycleObserver = NotificationCenter.default.addObserver(
        forName: UIApplication.didBecomeActiveNotification,
        object: nil,
        queue: .main
    ) { _ in
        refreshDevicePermissions()
    }

    let signal = combineLatest(queue: .mainQueue(), context.sharedContext.presentationData, stateValue.get())
    |> map { presentationData, state -> (ItemListControllerState, (ItemListNodeState, Any)) in
        var entries: [ServerSettingsEntry] = []
        if !state.devicePermissions.isEmpty {
            entries.append(.deviceHeader(title: (zh ? "本机权限" : "IPHONE PERMISSIONS")))
            for (idx, row) in state.devicePermissions.enumerated() {
                entries.append(.devicePermission(index: idx, row: row))
            }
        }
        if state.loading {
            entries.append(.loading(zh ? "正在读取设置…" : "Loading settings…"))
        } else if let err = state.error, !err.isEmpty {
            entries.append(.error(err))
        } else {
            var groups: [String] = []
            var grouped: [String: [SettingRow]] = [:]
            for row in state.rows {
                if grouped[row.group] == nil {
                    groups.append(row.group)
                    grouped[row.group] = []
                }
                grouped[row.group]?.append(row)
            }
            for (gIdx, groupName) in groups.enumerated() {
                let sectionId = Int32(gIdx + 1)
                entries.append(.header(sectionId: sectionId, title: groupName.uppercased()))
                for (rIdx, row) in (grouped[groupName] ?? []).enumerated() {
                    if row.widget == "bool" || row.widget == "toggle" || row.widget == "checkbox" {
                        entries.append(.toggle(sectionId: sectionId, index: rIdx, row: row))
                    } else {
                        entries.append(.disclosure(sectionId: sectionId, index: rIdx, row: row))
                    }
                }
            }
        }

        let controllerState = ItemListControllerState(
            presentationData: ItemListPresentationData(presentationData),
            title: .text(zh ? "OpenProgram 设置" : "OpenProgram Settings"),
            leftNavigationButton: nil,
            rightNavigationButton: nil,
            backNavigationButton: ItemListBackButton(title: presentationData.strings.Common_Back)
        )
        let listState = ItemListNodeState(
            presentationData: ItemListPresentationData(presentationData),
            entries: entries,
            style: .blocks,
            animateChanges: true
        )
        return (controllerState, (listState, arguments))
    }

    let controller = ItemListController(context: context, state: signal)
    pushImpl = { [weak controller] next in
        controller?.push(next)
    }
    popImpl = { [weak controller] in
        controller?.navigationController?.popViewController(animated: true)
    }
    presentAlertImpl = { [weak controller] alert in
        controller?.present(alert, animated: true)
    }
    refreshDevicePermissions()
    load()
    return controller
}
