import AccountContext
import Display
import Foundation
import SwiftSignalKit

/// What the Devices screen asks the app about the computers it lists, each by
/// the number of its session. Their state, the way they are reached and a note
/// come with the session itself (Backend/TelegramComputers.swift): `region`,
/// `country` and `ip`.
public enum OpenProgramDeviceHooks {
    /// What the list says of a computer may be another now.
    public static let changed = ValuePipe<Void>()
    public static var isDemoMode: (() -> Bool)?
    public static var exitDemoMode: (() -> Void)?
    /// What is asked before a computer is removed; nil: before all of them are.
    public static var removalText: ((Int64?) -> String?)?
    /// Asks before a device is removed from all of the person's devices, then removes it; nil: it is only the phone's.
    public static var removal: ((AccountContext, Int64, @escaping () -> Void) -> ViewController?)?
    /// Whether the phone opens the device: another phone has no settings here.
    public static var hasSettings: ((Int64) -> Bool)?
    /// Opens a computer's OpenProgram settings.
    public static var openSettings: ((AccountContext, NavigationController, Int64) -> Void)?
}
